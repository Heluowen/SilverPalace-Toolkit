"""httpx 破幕记录分页采集器（用户主动触发，具备 HTTPS 白名单、重定向重检、限流与早停）。"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Final, Literal, cast
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from silver_palace.config_loader import ApiProfileConfig, ItemsConfig
from silver_palace.gacha.collectors.base import BaseCollector, CollectorProgress, ProgressCallback
from silver_palace.gacha.collectors.cache_extractor import (
    CollectorDisabledError,
    UrlSecurityError,
    validate_authorized_url,
)
from silver_palace.gacha.collectors.dedup import merge_paginated_records
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    DEFAULT_SERVER_TIMEZONE,
    HASH_VERSION_V1,
    GachaRecordInput,
    ItemType,
    PoolType,
    RarityType,
    RecordSourceType,
    compute_record_hash,
    local_time_to_utc_iso8601,
    normalize_utc_iso8601,
    redact_sensitive_mapping,
    redact_sensitive_text,
)

logger = logging.getLogger(__name__)

REDIRECT_STATUS_CODES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})
MAX_REDIRECT_HOPS: Final[int] = 5
AUTH_EXPIRED_RETCODES: Final[frozenset[int]] = frozenset({-100, -101, 401, 403, 10001})
AUTH_EXPIRED_KEYWORDS: Final[tuple[str, ...]] = (
    "authkey",
    "expired",
    "invalid token",
    "token invalid",
    "过期",
    "失效",
    "凭据",
)
_REDIRECT_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r'window\.GACHA_ACCESS_TOKEN\s*=\s*"([^"]+)"'
)
_REDIRECT_LIST_URL_RE: Final[re.Pattern[str]] = re.compile(
    r'window\.GACHA_LIST_URL\s*=\s*"([^"]+)"'
)
_ONE_TIME_TICKET_GUIDANCE: Final[str] = (
    "《白银之城》缓存/链接中的抽卡入口为一次性 ticket，游戏打开后即失效，无法二次复用；"
    "请点击上方「开启代理自动捕获（推荐）」后再进游戏重新点开「破幕历史」。"
)


class HttpCollectorError(RuntimeError):
    """HTTP 采集通用错误基类（异常消息自动脱敏）。"""


class HttpSecurityError(HttpCollectorError):
    """拦截非 HTTPS、非白名单域名或恶意重定向时抛出。"""


class AuthExpiredError(HttpCollectorError):
    """授权凭据过期或失效时抛出（绝不泄露完整凭据）。"""


class HttpResponseTooLargeError(HttpCollectorError):
    """单次响应体字节数超出硬上限时抛出。"""


class PaginationLimitError(HttpCollectorError):
    """触发最大分页数、最大记录数或分页死循环保护时抛出。"""


class _ApiEnvelope(BaseModel):
    """接口顶层响应基础结构校验（同时兼容 retcode 与 code，以及 dict/list 两种 data 形态）。"""

    model_config = ConfigDict(extra="allow")

    retcode: int | None = None
    code: int | None = None
    message: str = ""
    data: Any = None

    @property
    def effective_code(self) -> int:
        if self.retcode is not None:
            return self.retcode
        if self.code is not None:
            return self.code
        return 0


def _extract_nested(obj: dict[str, Any], dotted_path: str) -> Any:
    current: Any = obj
    for part in dotted_path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _extract_url_params(url: str) -> dict[str, str]:
    """同时解析标准查询串（?k=v）与前端 SPA Hash 查询串（#/record?k=v）中的参数。"""
    parsed = urlparse(url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if parsed.fragment and "?" in parsed.fragment:
        _, frag_query = parsed.fragment.split("?", 1)
        for key, value in parse_qsl(frag_query, keep_blank_values=True):
            params.setdefault(key, value)
    return params


def _strip_query_and_fragment(url: str) -> str:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(query="", fragment=""))


def _with_query_params(
    url: str,
    updates: dict[str, str],
    *,
    remove_keys: Iterable[str] = (),
) -> str:
    parsed = urlparse(url)
    params = _extract_url_params(url)
    for k in remove_keys:
        params.pop(k, None)
    params.update(updates)
    new_query = urlencode(params)
    return urlunparse(parsed._replace(query=new_query, fragment=""))


class HttpGachaCollector(BaseCollector):
    """受严格网络硬边界保护的破幕 HTTP 分页采集器（默认关闭，支持 MockTransport 测试）。"""

    def __init__(
        self,
        *,
        api_profile: ApiProfileConfig,
        auth_url: str,
        pool_types: Sequence[PoolType] = ALL_POOL_TYPES,
        items_config: ItemsConfig | None = None,
        server_timezone: str = DEFAULT_SERVER_TIMEZONE,
        uid: str = "",
        region: str = "cn",
        source: RecordSourceType = "http_manual_url",
        response_order: Literal["desc", "asc"] = "desc",
        existing_remote_ids: Iterable[str] = (),
        existing_hashes: Iterable[str] = (),
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._profile = api_profile
        self._auth_url = auth_url
        self._pool_types = tuple(pool_types)
        self._items_config = items_config
        self._server_timezone = server_timezone
        self._uid = uid
        self._region = region
        self._source = source
        self._response_order = response_order
        self._existing_remotes = frozenset(
            rid.strip() for rid in existing_remote_ids if rid and rid.strip()
        )
        self._existing_hashes = frozenset(existing_hashes)
        self._transport = transport
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn

    @property
    def collector_name(self) -> str:
        return "http_gacha_collector"

    def _redact(self, text: str) -> str:
        return redact_sensitive_text(
            text, extra_keys=self._profile.url_extraction.redact_query_keys
        )

    def _check_total_timeout(self, started_at: float) -> None:
        elapsed = self._monotonic() - started_at
        if elapsed > self._profile.pagination.total_timeout_s:
            raise HttpCollectorError(
                f"单次采集任务总耗时超出上限（>{self._profile.pagination.total_timeout_s:.0f}s），已中止。"
            )

    def _request_json_with_guards(
        self,
        client: httpx.Client,
        url: str,
        *,
        started_at: float,
        method: Literal["GET", "POST"] = "GET",
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """发送受保护 GET/POST：关闭自动跳转并逐跳重检 HTTPS+白名单，流式限体并有限重试。"""
        pagination = self._profile.pagination
        max_attempts = pagination.max_retries + 1
        last_error: Exception | None = None

        for attempt in range(max_attempts):
            self._check_total_timeout(started_at)
            try:
                current_url = validate_authorized_url(url, self._profile)
            except UrlSecurityError as exc:
                raise HttpSecurityError(self._redact(str(exc))) from exc

            current_method: Literal["GET", "POST"] = method
            current_body: dict[str, Any] | None = json_body

            try:
                hops = 0
                while True:
                    self._check_total_timeout(started_at)
                    req_kwargs: dict[str, Any] = {}
                    if headers:
                        req_kwargs["headers"] = headers
                    if current_method == "POST" and current_body is not None:
                        req_kwargs["json"] = current_body

                    with client.stream(current_method, current_url, **req_kwargs) as resp:
                        status = resp.status_code

                        # 1. 手工处理重定向，每次跳转必须重新严格校验 scheme / host / port
                        if status in REDIRECT_STATUS_CODES:
                            hops += 1
                            if hops > MAX_REDIRECT_HOPS:
                                raise HttpSecurityError(
                                    f"重定向次数超出安全上限（>{MAX_REDIRECT_HOPS} 跳），已拦截。"
                                )
                            location = resp.headers.get("location")
                            if not location:
                                raise HttpSecurityError("收到重定向响应但缺少 Location 头。")
                            next_url = urljoin(current_url, location)
                            try:
                                current_url = validate_authorized_url(next_url, self._profile)
                            except UrlSecurityError as exc:
                                raise HttpSecurityError(
                                    f"已拦截恶意重定向：{self._redact(str(exc))}"
                                ) from exc
                            # 303 See Other 按 HTTP 规范切换为无体 GET；307/308 保留原方法与 JSON 体
                            if status == 303:
                                current_method = "GET"
                                current_body = None
                            continue

                        # 2. 鉴权失败直接报告凭据过期，绝不重试
                        if status in (401, 403):
                            raise AuthExpiredError("授权凭据已过期或被服务端拒绝，请重新获取链接。")

                        # 3. 可安全重试状态（429 / 5xx）
                        if status in RETRYABLE_STATUS_CODES:
                            if attempt < max_attempts - 1:
                                backoff = min(8.0, 0.25 * (2**attempt))
                                self._sleep(backoff)
                                break
                            raise HttpCollectorError(
                                f"服务端持续返回 HTTP {status}，已达最大重试次数。"
                            )

                        if status >= 400:
                            raise HttpCollectorError(f"服务端返回非预期 HTTP 状态码：{status}。")

                        # 4. 流式读取并严格限制单次响应体字节数（防 OOM）
                        buf = bytearray()
                        max_bytes = pagination.max_response_bytes
                        for chunk in resp.iter_bytes(65_536):
                            buf.extend(chunk)
                            if len(buf) > max_bytes:
                                raise HttpResponseTooLargeError(
                                    f"单次响应体积超出安全上限（>{max_bytes} 字节），已中止连接。"
                                )

                        stripped_buf = bytes(buf).strip()
                        if not stripped_buf or stripped_buf.startswith(b"<"):
                            raise AuthExpiredError(
                                f"服务端返回空响应或网页而非数据接口（{_ONE_TIME_TICKET_GUIDANCE}）"
                            )
                        try:
                            parsed_json = json.loads(stripped_buf.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                            raise HttpCollectorError(
                                f"服务端响应不是合法 UTF-8 JSON：{exc}"
                            ) from exc

                        if not isinstance(parsed_json, dict):
                            raise HttpCollectorError("服务端响应根节点必须为 JSON 对象。")
                        return parsed_json
                # 若内层因 429/5xx break，继续下一轮重试
                continue
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < max_attempts - 1:
                    backoff = min(8.0, 0.25 * (2**attempt))
                    self._sleep(backoff)
                    continue
                raise HttpCollectorError(
                    f"网络请求超时或传输失败（已重试 {pagination.max_retries} 次）："
                    f"{self._redact(str(exc))}"
                ) from exc
            except httpx.HTTPError as exc:
                raise HttpCollectorError(f"HTTP 客户端请求异常：{self._redact(str(exc))}") from exc

        raise HttpCollectorError(
            f"网络请求失败：{self._redact(str(last_error) if last_error else '未知错误')}"
        )

    def _parse_page_records(
        self,
        raw_payload: dict[str, Any],
        *,
        pool_type: PoolType,
        batch_id: str,
    ) -> list[GachaRecordInput]:
        """对单页 JSON 执行 Pydantic 结构校验与字段映射（校验失败不落盘）。"""
        try:
            envelope = _ApiEnvelope.model_validate(raw_payload)
        except ValidationError as exc:
            raise HttpCollectorError(f"接口响应结构不符合预期：{exc}") from exc

        msg_lower = envelope.message.lower()
        code = envelope.effective_code
        if code in AUTH_EXPIRED_RETCODES or (
            code != 0 and any(kw in msg_lower for kw in AUTH_EXPIRED_KEYWORDS)
        ):
            raise AuthExpiredError(f"授权凭据已过期或失效（retcode={code}），请重新获取最新链接。")
        if code != 0:
            raise HttpCollectorError(
                f"接口返回业务错误（retcode={code}）：{self._redact(envelope.message)}"
            )

        mapping = self._profile.response_mapping
        raw_list = _extract_nested(raw_payload, mapping.list_path)
        if raw_list is None:
            return []
        if not isinstance(raw_list, list):
            raise HttpCollectorError(f"响应字段 '{mapping.list_path}' 必须为列表。")

        parsed_records: list[GachaRecordInput] = []
        for idx, entry in enumerate(raw_list):
            if not isinstance(entry, dict):
                raise HttpCollectorError(f"响应列表第 {idx} 项必须为 JSON 对象。")

            raw_remote = entry.get(mapping.remote_id)
            remote_id = None if raw_remote is None else str(raw_remote).strip() or None

            raw_name = entry.get(mapping.item_name)
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise HttpCollectorError(f"响应列表第 {idx} 项缺少合法物品名称。")
            item_name = raw_name.strip()

            raw_rarity = entry.get(mapping.rarity)
            try:
                rarity_int = int(raw_rarity)  # type: ignore[arg-type]
            except (TypeError, ValueError) as exc:
                raise HttpCollectorError(f"响应列表第 {idx} 项稀有度非法：{raw_rarity}") from exc
            if rarity_int not in (3, 4, 5):
                raise HttpCollectorError(f"响应列表第 {idx} 项稀有度超出范围：{rarity_int}")
            rarity = cast(RarityType, rarity_int)

            raw_time = entry.get(mapping.pulled_at)
            if not isinstance(raw_time, str) or not raw_time.strip():
                raise HttpCollectorError(f"响应列表第 {idx} 项缺少合法时间字段。")
            try:
                pulled_utc = normalize_utc_iso8601(raw_time)
            except ValueError:
                try:
                    pulled_utc = local_time_to_utc_iso8601(raw_time, self._server_timezone)
                except ValueError as exc:
                    raise HttpCollectorError(
                        f"响应列表第 {idx} 项时间格式非法：{raw_time}"
                    ) from exc

            raw_order = entry.get(mapping.source_order)
            source_order: int | None = None
            if raw_order is not None and str(raw_order).strip() != "":
                try:
                    source_order = int(raw_order)
                except (TypeError, ValueError) as exc:
                    raise HttpCollectorError(f"响应列表第 {idx} 项顺序号非法：{raw_order}") from exc

            raw_pool = str(entry.get(mapping.pool_type) or pool_type).strip()
            effective_pool: PoolType = raw_pool if raw_pool in ALL_POOL_TYPES else pool_type

            raw_item_id_val = entry.get(mapping.raw_item_id)
            raw_item_id = None if raw_item_id_val is None else str(raw_item_id_val).strip() or None

            raw_item_type_val = str(entry.get(mapping.item_type) or "unknown").strip().lower()
            item_type: ItemType = (
                cast(ItemType, raw_item_type_val)
                if raw_item_type_val in ("character", "motive", "unknown")
                else "unknown"
            )

            mapped_id: str | None = None
            mapping_ver = "1.0"
            if self._items_config is not None:
                matched = self._items_config.resolve_item(item_name=item_name)
                if matched is not None:
                    mapped_id = matched.item_id
                    item_type = matched.item_type
                mapping_ver = self._items_config.content_hash

            # 精简单条脱敏负载（严禁包含授权参数）
            clean_entry = redact_sensitive_mapping(
                entry, extra_keys=self._profile.url_extraction.redact_query_keys
            )

            try:
                parsed_records.append(
                    GachaRecordInput(
                        remote_id=remote_id,
                        pool_type=effective_pool,
                        item_id=mapped_id,
                        raw_item_id=raw_item_id,
                        item_name=item_name,
                        item_type=item_type,
                        rarity=rarity,
                        pulled_at=pulled_utc,
                        source_order=source_order,
                        seq_in_batch=idx,
                        source_batch_id=batch_id,
                        source_row_index=idx,
                        mapping_version=mapping_ver,
                        source=self._source,
                        raw_payload=clean_entry if isinstance(clean_entry, dict) else None,
                    )
                )
            except Exception as exc:
                raise HttpCollectorError(
                    f"解析第 {idx + 1} 条记录字段失败：{self._redact(str(exc))}"
                ) from exc
        return parsed_records

    def _is_known_record(self, rec: GachaRecordInput) -> bool:
        if rec.remote_id is not None and rec.remote_id in self._existing_remotes:
            return True
        if self._existing_hashes and self._uid:
            rec_hash = compute_record_hash(
                uid=self._uid,
                region=self._region,
                pool_type=rec.pool_type,
                pulled_at=rec.pulled_at,
                seq_in_batch=rec.seq_in_batch,
                item_name=rec.item_name,
                rarity=rec.rarity,
                hash_version=HASH_VERSION_V1,
            )
            if rec_hash in self._existing_hashes:
                return True
        return False

    def _build_page_request(
        self,
        *,
        base_url: str,
        extracted_params: dict[str, str],
        pool_type: PoolType,
        page_num: int,
        end_id: str,
    ) -> tuple[Literal["GET", "POST"], str, dict[str, Any] | None]:
        """按 api_profile.request 构造单页 GET 或 POST+JSON 请求参数。"""
        req_cfg = self._profile.request
        pagination = self._profile.pagination
        pool_val = req_cfg.pool_type_map.get(pool_type, pool_type)

        if req_cfg.method == "POST":
            target_url = (
                req_cfg.endpoint_url
                if req_cfg.endpoint_url
                else _strip_query_and_fragment(base_url)
            )
            body: dict[str, Any] = dict(req_cfg.static_body)
            if req_cfg.body_param_map:
                for src_key, dst_key in req_cfg.body_param_map.items():
                    if src_key in extracted_params:
                        body[dst_key] = extracted_params[src_key]
            else:
                body.update(extracted_params)

            body[req_cfg.pool_param] = pool_val
            if pagination.mode == "end_id":
                body[req_cfg.size_param] = pagination.page_size
                body[req_cfg.cursor_param] = end_id
            elif pagination.mode == "page":
                body[req_cfg.size_param] = pagination.page_size
                body[req_cfg.page_param] = page_num
            return "POST", target_url, body

        target_base = req_cfg.endpoint_url if req_cfg.endpoint_url else base_url
        query_updates: dict[str, str] = {
            req_cfg.pool_param: pool_val,
        }
        remove_keys: tuple[str, ...] = ()
        if pagination.mode == "end_id":
            query_updates[req_cfg.size_param] = str(pagination.page_size)
            query_updates[req_cfg.cursor_param] = end_id
            remove_keys = (req_cfg.page_param,)
        elif pagination.mode == "page":
            query_updates[req_cfg.size_param] = str(pagination.page_size)
            query_updates[req_cfg.page_param] = str(page_num)
            remove_keys = (req_cfg.cursor_param,)

        if req_cfg.endpoint_url:
            merged_params = dict(extracted_params)
            merged_params.update(query_updates)
            page_url = _with_query_params(target_base, merged_params, remove_keys=remove_keys)
        else:
            page_url = _with_query_params(target_base, query_updates, remove_keys=remove_keys)
        return "GET", page_url, None

    def _collect_via_redirect_page(
        self,
        client: httpx.Client,
        base_url: str,
        *,
        started_at: float,
        batch_id: str,
        on_progress: ProgressCallback | None = None,
    ) -> list[GachaRecordInput]:
        """处理 /gacha/redirect 一次性入口页：含有效 Bearer Token 则自动拉全页，否则提示失效。"""
        from silver_palace.gacha.collectors.proxy_collector import (
            ProxyCollectorError,
            fetch_all_pages_with_bearer_token,
            parse_silver_palace_gacha_rows,
            timeoffset_seconds_to_iana_tz,
        )

        pagination = self._profile.pagination
        req_headers = dict(self._profile.request.headers)
        try:
            current_url = validate_authorized_url(base_url, self._profile)
        except UrlSecurityError as exc:
            raise HttpSecurityError(self._redact(str(exc))) from exc

        hops = 0
        raw_html = ""
        try:
            while True:
                self._check_total_timeout(started_at)
                req_kwargs: dict[str, Any] = {}
                if req_headers:
                    req_kwargs["headers"] = req_headers
                with client.stream("GET", current_url, **req_kwargs) as resp:
                    status = resp.status_code
                    if status in REDIRECT_STATUS_CODES:
                        hops += 1
                        if hops > MAX_REDIRECT_HOPS:
                            raise HttpSecurityError(
                                f"重定向次数超出安全上限（>{MAX_REDIRECT_HOPS} 跳），已拦截。"
                            )
                        location = resp.headers.get("location")
                        if not location:
                            raise HttpSecurityError("收到重定向响应但缺少 Location 头。")
                        next_url = urljoin(current_url, location)
                        try:
                            current_url = validate_authorized_url(next_url, self._profile)
                        except UrlSecurityError as exc:
                            raise HttpSecurityError(
                                f"已拦截恶意重定向：{self._redact(str(exc))}"
                            ) from exc
                        continue
                    if status in (401, 403):
                        raise AuthExpiredError(_ONE_TIME_TICKET_GUIDANCE)
                    if status >= 400:
                        raise HttpCollectorError(f"服务端返回非预期 HTTP 状态码：{status}。")
                    buf = bytearray()
                    for chunk in resp.iter_bytes(65_536):
                        buf.extend(chunk)
                        if len(buf) > pagination.max_response_bytes:
                            max_b = pagination.max_response_bytes
                            raise HttpResponseTooLargeError(
                                f"单次响应体积超出安全上限（>{max_b} 字节），已中止连接。"
                            )
                    raw_html = buf.decode("utf-8", errors="replace")
                    break
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise HttpCollectorError(f"请求入口页超时或传输失败：{self._redact(str(exc))}") from exc
        except httpx.HTTPError as exc:
            raise HttpCollectorError(f"HTTP 客户端请求异常：{self._redact(str(exc))}") from exc

        token_m = _REDIRECT_TOKEN_RE.search(raw_html)
        if not token_m or not token_m.group(1).strip():
            raise AuthExpiredError(_ONE_TIME_TICKET_GUIDANCE)

        access_token = token_m.group(1).strip()
        list_m = _REDIRECT_LIST_URL_RE.search(raw_html)
        list_path = list_m.group(1).strip() if list_m else "/server/index.php/gacha/get_list"

        parsed_final = urlparse(current_url)
        host = (parsed_final.hostname or "").lower()
        params = _extract_url_params(current_url)
        pool_id = params.get("pool_id", "").strip()
        try:
            offset_sec = int(params.get("timeoffset", "28800") or "28800")
            server_tz = timeoffset_seconds_to_iana_tz(offset_sec)
        except ValueError:
            server_tz = self._server_timezone

        def _forward_progress(msg: str) -> None:
            if on_progress is not None:
                on_progress(
                    CollectorProgress.create(
                        stage="fetching",
                        message=msg,
                        fetched_count=0,
                    )
                )

        try:
            raw_rows, _total_pages = fetch_all_pages_with_bearer_token(
                host=host,
                list_path=list_path,
                access_token=access_token,
                api_profile=self._profile,
                transport=self._transport,
                trust_env=True,
                sleep_fn=self._sleep,
                on_progress=_forward_progress,
            )
        except ProxyCollectorError as exc:
            raise HttpCollectorError(self._redact(str(exc))) from exc

        _pool_type, _display_name, parsed_records = parse_silver_palace_gacha_rows(
            raw_rows,
            pool_id=pool_id,
            server_timezone=server_tz,
            items_config=self._items_config,
            source_batch_id=batch_id,
        )
        return [rec.model_copy(update={"source": self._source}) for rec in parsed_records]

    def collect(
        self,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> list[GachaRecordInput]:
        """执行多卡池受限分页采集（支持 GET 与 POST+JSON），全量校验通过后返回定序记录。"""
        if not self._profile.enabled:
            raise CollectorDisabledError(
                "HTTP 自动采集通道默认处于关闭状态（api_profile.enabled=false），"
                "待 2026-12-14 公测实机核验后再通过配置激活。"
            )

        try:
            base_url = validate_authorized_url(self._auth_url, self._profile)
            if self._profile.request.endpoint_url:
                validate_authorized_url(self._profile.request.endpoint_url, self._profile)
        except UrlSecurityError as exc:
            raise HttpSecurityError(self._redact(str(exc))) from exc

        extracted_params = _extract_url_params(base_url)
        pagination = self._profile.pagination
        req_headers = dict(self._profile.request.headers)
        timeout = httpx.Timeout(
            connect=pagination.connect_timeout_s,
            read=pagination.read_timeout_s,
            write=pagination.read_timeout_s,
            pool=pagination.connect_timeout_s,
        )
        started_at = self._monotonic()
        batch_id = f"http_{uuid.uuid4().hex[:12]}"
        all_collected: list[GachaRecordInput] = []
        total_record_count = 0
        interval_s = pagination.request_interval_ms / 1000.0
        request_made = False

        with httpx.Client(
            follow_redirects=False,
            timeout=timeout,
            transport=self._transport,
        ) as client:
            if (
                "/gacha/redirect" in urlparse(base_url).path.lower()
                and not self._profile.request.endpoint_url
            ):
                return self._collect_via_redirect_page(
                    client,
                    base_url,
                    started_at=started_at,
                    batch_id=batch_id,
                    on_progress=on_progress,
                )
            for pool_type in self._pool_types:
                pool_pages: list[list[GachaRecordInput]] = []
                seen_page_cursors: set[str] = set()
                seen_remote_ids_in_pool: set[str] = set()
                seen_page_signatures: set[tuple[tuple[str, str, int], ...]] = set()
                end_id = "0"

                for page_num in range(1, pagination.max_pages + 2):
                    if page_num > pagination.max_pages:
                        raise PaginationLimitError(
                            f"卡池 '{pool_type}' 分页次数超过上限"
                            f"（>{pagination.max_pages} 页），已中止。"
                        )
                    self._check_total_timeout(started_at)
                    if request_made and interval_s > 0:
                        self._sleep(interval_s)

                    req_method, page_url, req_body = self._build_page_request(
                        base_url=base_url,
                        extracted_params=extracted_params,
                        pool_type=pool_type,
                        page_num=page_num,
                        end_id=end_id,
                    )
                    request_made = True
                    payload = self._request_json_with_guards(
                        client,
                        page_url,
                        started_at=started_at,
                        method=req_method,
                        json_body=req_body,
                        headers=req_headers or None,
                    )
                    page_records = self._parse_page_records(
                        payload, pool_type=pool_type, batch_id=batch_id
                    )

                    if not page_records:
                        break

                    # 防分页死循环：既检测 remote_id 重复页，也检测无 remote_id 时的整页内容签名重复
                    page_remotes = [r.remote_id for r in page_records if r.remote_id is not None]
                    page_sig = tuple(
                        (r.pulled_at, r.item_name, int(r.rarity)) for r in page_records
                    )
                    if (
                        page_remotes and all(rid in seen_remote_ids_in_pool for rid in page_remotes)
                    ) or (not page_remotes and page_sig in seen_page_signatures):
                        raise PaginationLimitError(
                            f"卡池 '{pool_type}' 检测到分页游标死循环（重复历史页），已安全中止。"
                        )
                    seen_remote_ids_in_pool.update(page_remotes)
                    seen_page_signatures.add(page_sig)

                    # 增量早停检测：按页内正序同秒编号计算候选哈希（消除倒序索引算哈希不命中问题）
                    chrono_seq_map: dict[int, int] = {}
                    if self._existing_hashes and self._uid:
                        chrono_indices = (
                            list(reversed(range(len(page_records))))
                            if self._response_order == "desc"
                            else list(range(len(page_records)))
                        )
                        sec_counter: dict[tuple[str, str], int] = {}
                        for orig_idx in chrono_indices:
                            r = page_records[orig_idx]
                            sk = (r.pool_type, r.pulled_at)
                            s = sec_counter.get(sk, 0)
                            sec_counter[sk] = s + 1
                            chrono_seq_map[orig_idx] = s

                    hit_existing = False
                    fresh_in_page: list[GachaRecordInput] = []
                    for orig_idx, rec in enumerate(page_records):
                        check_rec = (
                            rec.model_copy(update={"seq_in_batch": chrono_seq_map[orig_idx]})
                            if orig_idx in chrono_seq_map
                            else rec
                        )
                        if self._is_known_record(check_rec):
                            hit_existing = True
                            continue
                        fresh_in_page.append(rec)

                    if fresh_in_page:
                        pool_pages.append(fresh_in_page)
                        total_record_count += len(fresh_in_page)
                        if total_record_count > pagination.max_records:
                            raise PaginationLimitError(
                                f"单次拉取记录总数超过硬上限"
                                f"（>{pagination.max_records} 条），已中止。"
                            )

                    if on_progress is not None:
                        on_progress(
                            CollectorProgress.create(
                                stage="fetching",
                                message=f"正在拉取 {pool_type} 第 {page_num} 页",
                                pool_type=pool_type,
                                fetched_count=total_record_count,
                                page_index=page_num,
                            )
                        )

                    if pagination.mode == "single":
                        break
                    # 仅倒序分页（最新在前）命中已知记录时可安全早停；正序分页新记录在后续页
                    if hit_existing and self._response_order == "desc":
                        break
                    if len(page_records) < pagination.page_size:
                        break

                    if pagination.mode == "end_id":
                        next_end_id = page_records[-1].remote_id
                        if not next_end_id or next_end_id in seen_page_cursors:
                            raise PaginationLimitError(
                                f"卡池 '{pool_type}' 分页 end_id 停滞或缺失，已防止死循环并中止。"
                            )
                        seen_page_cursors.add(next_end_id)
                        end_id = next_end_id

                if pool_pages:
                    merged = merge_paginated_records(
                        pool_pages,
                        response_order=self._response_order,
                        source_batch_id=batch_id,
                    )
                    all_collected.extend(merged)

        return all_collected
