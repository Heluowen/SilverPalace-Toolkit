"""《白银之城》本机定向 HTTPS 代理破幕记录采集器（仅旁路官方抽卡域名，零改游戏/零读内存）。

协议背景（2026-12-14 公测实机核验）：
- 游戏内 CEF3 打开 /gacha/redirect?...&ticket=...&sign=... 时，ticket 为一次性票据；
- 服务端直接返回 HTML 并在内存注入 window.GACHA_ACCESS_TOKEN（43 位 Bearer Token）；
- 前端随后凭 Authorization: Bearer <token> 分页请求 /server/index.php/gacha/get_list。
本模块仅在 127.0.0.1 启动受控代理，仅对 api_profile.allowed_hosts 白名单内的官方抽卡域名解密旁路，
其余所有流量原样 TCP 透传；退出或异常崩溃时均保证恢复用户原始 Windows 系统代理设置。
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import datetime
import gzip
import hashlib
import json
import logging
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from silver_palace.config_loader import ApiProfileConfig, ItemsConfig
from silver_palace.models.schema import (
    GachaRecordInput,
    ItemType,
    PoolType,
    RarityType,
    RegionType,
    local_time_to_utc_iso8601,
    redact_sensitive_text,
)
from silver_palace.paths import reject_unsafe_path

logger = logging.getLogger(__name__)

CA_COMMON_NAME: Final[str] = "SilverPalace-Toolkit Local Proxy CA"
PROXY_BACKUP_FILENAME: Final[str] = "proxy_backup.json"
INET_REG_PATH: Final[str] = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
INTERNET_OPTION_SETTINGS_CHANGED: Final[int] = 39
INTERNET_OPTION_REFRESH: Final[int] = 37

_TOKEN_HTML_RE = re.compile(r'window\.GACHA_ACCESS_TOKEN\s*=\s*"([^"]+)"')
_LIST_URL_HTML_RE = re.compile(r'window\.GACHA_LIST_URL\s*=\s*"([^"]+)"')

# 官方 2026-12-14 公测实机 level -> (星级, 是否当期 UP)
_LEVEL_MAP: Final[dict[int, tuple[RarityType, bool | None]]] = {
    0: (3, None),
    1: (4, False),
    2: (4, True),
    3: (5, False),
    4: (5, True),
}

# 2026-12-14 公测实机五个卡池官方 pool_id 核验表（优先以每条记录自带的 pool_type_name 为准）
_POOL_ID_FALLBACK: Final[dict[str, PoolType]] = {
    "1001": "standard_drama",  # 固定剧目
    "1002": "standard_monologue",  # 固定独白
    "2001": "limited_drama",  # 限时剧目
    "3001": "limited_monologue",  # 限时独白
    "4001": "debut_drama",  # 首演剧目
}
_POOL_DISPLAY_NAME: Final[dict[PoolType, str]] = {
    "limited_drama": "限时剧目",
    "limited_monologue": "限时独白",
    "debut_drama": "首演剧目",
    "standard_drama": "固定剧目",
    "standard_monologue": "固定独白",
}


class ProxyCollectorError(RuntimeError):
    """本机定向代理初始化、证书安装或数据抓取失败时抛出。"""


@dataclass(frozen=True, slots=True)
class CapturedPoolBatch:
    """单个卡池通过本机代理自动全分页拉取到的规范记录批次。"""

    role_id: str
    region: RegionType
    server_timezone: str
    pool_id: str
    pool_type: PoolType
    pool_display_name: str
    records: tuple[GachaRecordInput, ...]
    total_pages: int
    server_tag: str = "CN"


@dataclass(frozen=True, slots=True)
class ProxyCaptureSnapshot:
    """代理会话实时进度快照（严禁包含任何 Token / Ticket / 完整明文 UID）。"""

    listening_port: int
    role_id_masked: str
    captured_pools: dict[str, int] = field(default_factory=dict)
    total_records: int = 0
    status_message: str = ""


def mask_role_id(role_id: str) -> str:
    """脱敏显示角色 UID（仅保留首尾少量字符）。"""
    cleaned = role_id.strip()
    if len(cleaned) <= 4:
        return "****" if cleaned else ""
    return f"{cleaned[:2]}***{cleaned[-2:]}"


def timeoffset_seconds_to_iana_tz(offset_seconds: int) -> str:
    """将接口 timeoffset（如 28800）转换为标准 POSIX Etc/GMT±N 时区标识。"""
    hours = round(offset_seconds / 3600)
    hours = max(-12, min(14, hours))
    if hours == 0:
        return "UTC"
    # POSIX Etc/GMT 符号与常规 UTC 偏移相反：UTC+8 == Etc/GMT-8
    sign = "-" if hours > 0 else "+"
    return f"Etc/GMT{sign}{abs(hours)}"


def resolve_region_and_server_tag(
    raw_region: str | None,
    host: str = "",
) -> tuple[RegionType, str]:
    """根据回调参数 region 与官方域名识别国服/国际服归属及大区标签（CN/ASIA/NA/EU/HMT）。"""
    reg = (raw_region or "").strip().lower()
    host_low = host.strip().lower()
    if reg in {"cn", "zh", "c_zh"} or ".happyelement.com.cn" in host_low:
        return "cn", "CN"
    if reg in {"asia", "ap"} or "-asia-gacha." in host_low:
        return "global", "ASIA"
    if reg in {"na", "us", "usa", "america"} or "-na-gacha." in host_low:
        return "global", "NA"
    if reg in {"eu", "europe"} or "-eu-gacha." in host_low:
        return "global", "EU"
    if reg in {"hmt", "tw", "hk", "mo"} or "-hmt-gacha." in host_low:
        return "global", "HMT"
    if reg == "":
        return "cn", "CN"
    return "global", reg.upper()[:12]


def resolve_pool_type(pool_type_name: str | None, pool_id: str | None) -> PoolType:
    """结合多语言 pool_type_name 与官方实机核验 pool_id（1001/1002/2001/3001/4001）精准归类卡池。"""
    name = (pool_type_name or "").strip()
    lower = name.casefold()
    if name:
        if any(
            k in lower
            for k in (
                "首演",
                "新手",
                "初演",
                "debut",
                "novice",
                "beginner",
                "starter",
                "premiere",
                "초연",
                "신규",
            )
        ):
            return "debut_drama"
        if any(
            k in lower
            for k in (
                "限时剧目",
                "限時劇目",
                "限定剧目",
                "限定角色",
                "限定劇目",
                "limited drama",
                "featured drama",
                "event drama",
                "limited character",
            )
        ):
            return "limited_drama"
        if any(
            k in lower
            for k in (
                "限时独白",
                "限時獨白",
                "限定独白",
                "限定武器",
                "限定动机",
                "限定獨白",
                "limited monologue",
                "featured monologue",
                "event monologue",
                "limited motive",
                "limited weapon",
            )
        ):
            return "limited_monologue"
        if any(
            k in lower
            for k in (
                "固定剧目",
                "基础剧目",
                "常驻剧目",
                "固定劇目",
                "基礎劇目",
                "常駐劇目",
                "常設劇目",
                "standard drama",
                "permanent drama",
                "regular drama",
            )
        ):
            return "standard_drama"
        if any(
            k in lower
            for k in (
                "固定独白",
                "基础独白",
                "常驻独白",
                "固定獨白",
                "基礎獨白",
                "常駐獨白",
                "常設獨白",
                "standard monologue",
                "permanent monologue",
                "regular monologue",
            )
        ):
            return "standard_monologue"
        if any(k in lower for k in ("独白", "獨白", "monologue", "weapon", "motive", "モチーフ")):
            if any(k in lower for k in ("限", "limited", "event", "featured", "pickup", "ピック")):
                return "limited_monologue"
            return "standard_monologue"
        if any(k in lower for k in ("剧目", "劇目", "drama", "character", "キャラ")):
            if any(k in lower for k in ("限", "limited", "event", "featured", "pickup", "ピック")):
                return "limited_drama"
            return "standard_drama"

    pid = (pool_id or "").strip()
    if pid in _POOL_ID_FALLBACK:
        return _POOL_ID_FALLBACK[pid]
    return "standard_drama"


def _resolve_item_type(
    item_type_name: str | None,
    *,
    mapped_type: ItemType | None,
    pool_type: PoolType,
) -> ItemType:
    if mapped_type is not None:
        return mapped_type
    raw = (item_type_name or "").strip().casefold()
    if any(
        k in raw
        for k in (
            "角色",
            "character",
            "operative",
            "キャラ",
            "캐릭터",
            "personnage",
            "personaje",
            "personagem",
            "персонаж",
            "ตัวละคร",
            "karakter",
        )
    ):
        return "character"
    if any(
        k in raw
        for k in (
            "动机",
            "動機",
            "武器",
            "motive",
            "motif",
            "weapon",
            "モチーフ",
            "モーティヴ",
            "모티브",
            "무기",
            "мотив",
        )
    ):
        return "motive"
    return "motive" if "monologue" in pool_type else "character"


def parse_silver_palace_gacha_rows(
    raw_rows_newest_first: list[dict[str, Any]],
    *,
    pool_id: str,
    server_timezone: str,
    items_config: ItemsConfig | None = None,
    source_batch_id: str = "",
) -> tuple[PoolType, str, list[GachaRecordInput]]:
    """将 /server/index.php/gacha/get_list 返回的倒序记录列表规范化为 GachaRecordInput 列表。"""
    if not raw_rows_newest_first:
        fallback_pt = resolve_pool_type(None, pool_id)
        return fallback_pt, _POOL_DISPLAY_NAME[fallback_pt], []

    # 翻转为按真实抽卡时间从旧到新排列，确保同一秒十连内的 seq_in_batch 严格稳定递增
    chronological = list(reversed(raw_rows_newest_first))
    first_pool_name = str(chronological[0].get("pool_type_name") or "").strip()
    batch_pool_type = resolve_pool_type(first_pool_name, pool_id)

    same_sec_counter: dict[tuple[PoolType, str], int] = {}
    parsed: list[GachaRecordInput] = []

    for idx, row in enumerate(chronological):
        row_pool_name = str(row.get("pool_type_name") or first_pool_name).strip()
        pool_type = resolve_pool_type(row_pool_name, pool_id)
        raw_name = str(row.get("item_name") or "").strip()
        if not raw_name:
            continue

        raw_level = row.get("level", 0)
        try:
            level_int = int(raw_level)
        except (TypeError, ValueError):
            level_int = 0
        rarity, is_rate_up = _LEVEL_MAP.get(level_int, (3, None))

        mapped_id: str | None = None
        mapped_type: ItemType | None = None
        mapping_version = "unmapped"
        if items_config is not None:
            matched = items_config.resolve_item(item_name=raw_name)
            if matched is not None:
                mapped_id = matched.item_id
                mapped_type = matched.item_type
                mapping_version = items_config.content_hash

        item_type = _resolve_item_type(
            str(row.get("item_type_name") or ""),
            mapped_type=mapped_type,
            pool_type=pool_type,
        )

        raw_date = str(row.get("date") or "").strip()
        pulled_at = local_time_to_utc_iso8601(raw_date, server_timezone)

        sec_key = (pool_type, pulled_at)
        seq = same_sec_counter.get(sec_key, 0)
        same_sec_counter[sec_key] = seq + 1

        parsed.append(
            GachaRecordInput(
                remote_id=None,
                pool_type=pool_type,
                banner_id=f"pool_{pool_id}" if pool_id else None,
                item_id=mapped_id,
                raw_item_id=None,
                item_name=raw_name,
                item_type=item_type,
                rarity=rarity,
                is_rate_up=is_rate_up,
                is_manual_override=False,
                pulled_at=pulled_at,
                source_order=idx,
                seq_in_batch=seq,
                source_batch_id=source_batch_id,
                source_row_index=idx,
                mapping_version=mapping_version,
                source="http_cache",
                raw_payload={
                    "pool_id": pool_id,
                    "pool_type_name": row_pool_name,
                    "item_type_name": str(row.get("item_type_name") or ""),
                    "level": level_int,
                },
            )
        )

    display = first_pool_name or _POOL_DISPLAY_NAME[batch_pool_type]
    return batch_pool_type, display, parsed


_RETRYABLE_HTTP_STATUS: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})
_RATE_LIMIT_BACKOFF_SCHEDULE: Final[tuple[float, ...]] = (1.8, 3.5, 6.0, 9.5, 14.0)


def _parse_retry_after_seconds(raw_value: str | None) -> float | None:
    if not raw_value:
        return None
    cleaned = raw_value.strip()
    try:
        secs = float(cleaned)
    except ValueError:
        return None
    if secs <= 0:
        return None
    return min(15.0, max(1.0, secs))


def _interruptible_sleep(
    seconds: float,
    *,
    sleep_fn: Callable[[float], None],
    cancel_event: threading.Event | None,
) -> bool:
    """支持取消中断的平滑等待；若等待期间被取消返回 False。"""
    if seconds <= 0:
        return True
    if cancel_event is None:
        sleep_fn(seconds)
        return True
    if sleep_fn is time.sleep:
        return not cancel_event.wait(timeout=seconds)
    # 单元测试注入自定义 sleep_fn（如 lambda _s: None）时直接单次调用，保持零真实延迟
    if cancel_event.is_set():
        return False
    sleep_fn(seconds)
    return not cancel_event.is_set()


def fetch_all_pages_with_bearer_token(
    *,
    host: str,
    list_path: str,
    access_token: str,
    api_profile: ApiProfileConfig,
    transport: httpx.BaseTransport | None = None,
    upstream_proxy_url: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    initial_delay_s: float = 0.0,
    max_rate_limit_retries: int = 5,
) -> tuple[list[dict[str, Any]], int]:
    """持实时捕获的 Bearer Token 直连官方接口拉取该池全部历史页（防回环 + 429 自动退避重试）。"""
    allowed = {h.lower() for h in api_profile.allowed_hosts}
    if host.lower() not in allowed:
        raise ProxyCollectorError(f"安全红线拦截：拒绝向非白名单主机 '{host}' 发起记录拉取。")

    clean_path = list_path if list_path.startswith("/") else f"/{list_path}"
    base_url = f"https://{host}{clean_path}"
    max_pages = api_profile.pagination.max_pages
    max_records = api_profile.pagination.max_records
    max_bytes = api_profile.pagination.max_response_bytes
    max_transient_retries = max(1, api_profile.pagination.max_retries)
    current_interval_s = max(0.0, api_profile.pagination.request_interval_ms / 1000.0)
    timeout = httpx.Timeout(
        connect=api_profile.pagination.connect_timeout_s,
        read=api_profile.pagination.read_timeout_s,
        write=10.0,
        pool=10.0,
    )
    req_headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/plain, */*",
        "Referer": f"https://{host}/",
    }

    # 错峰避开游戏内 CEF3 页面打开瞬间的 1~4 页自动预取突发流量，大幅降低 HTTP 429 概率
    if initial_delay_s > 0:
        if not _interruptible_sleep(initial_delay_s, sleep_fn=sleep_fn, cancel_event=cancel_event):
            return [], 0

    all_rows: list[dict[str, Any]] = []
    total_pages = 1
    cursor = ""
    page = 1

    # trust_env=False 强制绕过本机系统代理，防止自身请求回环打进本地监听端口；
    # 若启动前用户原本启用了外部 HTTP 系统代理（如国际服 Clash/v2rayN），则显式链式转发至上游代理。
    effective_proxy = upstream_proxy_url if transport is None else None
    with httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        proxy=effective_proxy,
        transport=transport,
    ) as client:
        while page <= total_pages and page <= max_pages and len(all_rows) < max_records:
            if cancel_event is not None and cancel_event.is_set():
                break

            payload: dict[str, Any] | None = None
            rate_limit_attempts = 0
            transient_attempts = 0

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return all_rows, total_pages

                params = {
                    "page": str(page),
                    "cursor": cursor,
                    "t": str(int(time.time() * 1000)),
                }
                try:
                    resp = client.get(base_url, params=params, headers=req_headers)
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    transient_attempts += 1
                    if transient_attempts > max_transient_retries:
                        raise ProxyCollectorError(
                            f"第 {page} 页网络请求超时或断开（已重试 {max_transient_retries} 次）。"
                        ) from exc
                    wait_s = min(8.0, 1.0 * transient_attempts)
                    if on_progress is not None:
                        on_progress(f"第 {page} 页网络波动，{wait_s:.1f} 秒后自动重试...")
                    if not _interruptible_sleep(
                        wait_s, sleep_fn=sleep_fn, cancel_event=cancel_event
                    ):
                        return all_rows, total_pages
                    continue

                if len(resp.content) > max_bytes:
                    raise ProxyCollectorError(f"响应体积超过安全上限（{max_bytes} 字节）。")

                if resp.status_code == 429:
                    rate_limit_attempts += 1
                    # 一旦命中官方频控，后续分页自动自适应降速，避免连续撞墙
                    current_interval_s = min(2.0, max(current_interval_s * 1.5, 1.1))
                    if rate_limit_attempts > max_rate_limit_retries:
                        raise ProxyCollectorError(
                            f"官方记录接口触发频率限制（HTTP 429），已自动退避重试 "
                            f"{max_rate_limit_retries} 次仍受限；"
                            "请稍等 15～30 秒后重新点开该卡池的「破幕历史」再试。"
                        )
                    retry_after = _parse_retry_after_seconds(resp.headers.get("Retry-After"))
                    sched_idx = min(rate_limit_attempts - 1, len(_RATE_LIMIT_BACKOFF_SCHEDULE) - 1)
                    wait_s = (
                        retry_after
                        if retry_after is not None
                        else _RATE_LIMIT_BACKOFF_SCHEDULE[sched_idx]
                    )
                    if on_progress is not None:
                        on_progress(
                            f"触发官方频控（HTTP 429），自动等待 {wait_s:.1f} 秒后重试第 {page} 页"
                            f"（第 {rate_limit_attempts}/{max_rate_limit_retries} 次）..."
                        )
                    if not _interruptible_sleep(
                        wait_s, sleep_fn=sleep_fn, cancel_event=cancel_event
                    ):
                        return all_rows, total_pages
                    continue

                if resp.status_code in _RETRYABLE_HTTP_STATUS:
                    transient_attempts += 1
                    if transient_attempts > max_transient_retries:
                        raise ProxyCollectorError(
                            f"官方记录接口返回异常状态码 HTTP {resp.status_code}（已重试）。"
                        )
                    wait_s = min(8.0, 1.2 * transient_attempts)
                    if on_progress is not None:
                        on_progress(
                            f"官方接口临时繁忙（HTTP {resp.status_code}），"
                            f"{wait_s:.1f} 秒后自动重试第 {page} 页..."
                        )
                    if not _interruptible_sleep(
                        wait_s, sleep_fn=sleep_fn, cancel_event=cancel_event
                    ):
                        return all_rows, total_pages
                    continue

                if resp.status_code != 200:
                    raise ProxyCollectorError(
                        f"官方记录接口返回异常状态码 HTTP {resp.status_code}。"
                    )

                parsed_json = resp.json()
                if not isinstance(parsed_json, dict):
                    raise ProxyCollectorError("官方记录接口返回了非法的 JSON 结构。")

                if parsed_json.get("code") != 0:
                    desc = str(parsed_json.get("desc") or parsed_json.get("message") or "unknown")
                    desc_low = desc.lower()
                    if any(k in desc_low for k in ("busy", "limit", "too many", "rate")):
                        rate_limit_attempts += 1
                        current_interval_s = min(2.0, max(current_interval_s * 1.5, 1.1))
                        if rate_limit_attempts <= max_rate_limit_retries:
                            sched_idx = min(
                                rate_limit_attempts - 1, len(_RATE_LIMIT_BACKOFF_SCHEDULE) - 1
                            )
                            wait_s = _RATE_LIMIT_BACKOFF_SCHEDULE[sched_idx]
                            if on_progress is not None:
                                on_progress(
                                    f"官方接口繁忙（{desc}），自动等待 {wait_s:.1f} 秒后"
                                    f"重试第 {page} 页..."
                                )
                            if not _interruptible_sleep(
                                wait_s, sleep_fn=sleep_fn, cancel_event=cancel_event
                            ):
                                return all_rows, total_pages
                            continue
                    if any(k in desc_low for k in ("expired", "invalid_ticket", "token")):
                        raise ProxyCollectorError(
                            "登录凭据已过期，请在游戏内重新点开该卡池的「破幕历史」。"
                        )
                    raise ProxyCollectorError(f"官方记录接口返回错误：{desc}")

                payload = parsed_json
                break

            data = payload.get("data") if payload is not None else None
            if not isinstance(data, dict):
                break
            if page == 1:
                total_pages = max(1, int(data.get("total_page") or 1))

            rows = data.get("log_data")
            if not isinstance(rows, list) or not rows:
                break

            for item in rows:
                if isinstance(item, dict):
                    all_rows.append(item)
                    if len(all_rows) >= max_records:
                        break

            if on_progress is not None:
                on_progress(f"第 {page}/{total_pages} 页已拉取（累计 {len(all_rows)} 条）...")

            next_cursor = data.get("next_cursor")
            if next_cursor is None or str(next_cursor) == "":
                break
            cursor = str(next_cursor)
            page += 1
            if page <= total_pages and current_interval_s > 0:
                if not _interruptible_sleep(
                    current_interval_s, sleep_fn=sleep_fn, cancel_event=cancel_event
                ):
                    break

    return all_rows, total_pages


# ---------------------------------------------------------------------------
# Per-Machine Local Proxy CA Management & Crash-Safe Windows System Proxy Guard
# ---------------------------------------------------------------------------
def _refresh_wininet_proxy() -> None:
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
        wininet.InternetSetOptionW(0, INTERNET_OPTION_REFRESH, 0, 0)


def _read_windows_proxy_state() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    import winreg

    state: dict[str, Any] = {}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_REG_PATH, 0, winreg.KEY_READ) as key:
        for name in ("ProxyEnable", "ProxyServer", "ProxyOverride"):
            try:
                val, rtype = winreg.QueryValueEx(key, name)
                state[name] = {"value": val, "type": int(rtype)}
            except FileNotFoundError:
                state[name] = None
    return state


def _apply_windows_proxy_state(state: dict[str, Any]) -> None:
    if sys.platform != "win32":
        return
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        for name in ("ProxyEnable", "ProxyServer", "ProxyOverride"):
            entry = state.get(name)
            if entry is None:
                with contextlib.suppress(FileNotFoundError):
                    winreg.DeleteValue(key, name)
            else:
                winreg.SetValueEx(key, name, 0, int(entry["type"]), entry["value"])
    _refresh_wininet_proxy()


def restore_stale_proxy_if_needed(data_dir: Path) -> bool:
    """启动自检：若上次代理捕获异常退出遗留了 proxy_backup.json，则自动恢复系统原始代理。"""
    backup_path = data_dir / PROXY_BACKUP_FILENAME
    if not backup_path.is_file():
        return False
    try:
        safe_backup = reject_unsafe_path(backup_path, allow_missing=False).resolve()
        saved = json.loads(safe_backup.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            _apply_windows_proxy_state(saved)
        safe_backup.unlink(missing_ok=True)
        logger.info("已自动恢复上次未正常关闭遗留的系统代理配置。")
        return True
    except Exception as exc:
        logger.warning("恢复遗留系统代理配置失败：%s", exc)
        return False


def _parse_windows_upstream_proxy(
    saved_state: dict[str, Any] | None,
    *,
    own_port: int = 0,
) -> tuple[str, int] | None:
    """从备份的 Windows 系统代理状态中提取原本启用的 HTTP 上游代理（供国际服链式透传）。"""
    if not isinstance(saved_state, dict):
        return None
    enable_entry = saved_state.get("ProxyEnable")
    server_entry = saved_state.get("ProxyServer")
    if not isinstance(enable_entry, dict) or not isinstance(server_entry, dict):
        return None
    try:
        if int(enable_entry.get("value") or 0) != 1:
            return None
    except (TypeError, ValueError):
        return None
    raw_server = str(server_entry.get("value") or "").strip()
    if not raw_server:
        return None

    # 兼容 "127.0.0.1:7890" 以及 "http=127.0.0.1:7890;https=127.0.0.1:7890"
    chosen = raw_server
    if "=" in raw_server:
        proto_map: dict[str, str] = {}
        for seg in raw_server.split(";"):
            seg = seg.strip()
            if "=" in seg:
                k, v = seg.split("=", 1)
                proto_map[k.strip().lower()] = v.strip()
        chosen = proto_map.get("https") or proto_map.get("http") or ""
    if not chosen:
        return None

    low = chosen.lower()
    if low.startswith(("socks://", "socks5://", "socks4://")):
        return None
    if "://" not in chosen:
        chosen = f"http://{chosen}"
    sp = urlsplit(chosen)
    if sp.scheme not in {"http", "https"} or not sp.hostname or sp.port is None:
        return None
    if not (1 <= sp.port <= 65_535):
        return None
    # 严防自回环指向本会话自身监听端口
    if own_port > 0 and sp.port == own_port and sp.hostname.lower() in {"127.0.0.1", "localhost"}:
        return None
    return sp.hostname, int(sp.port)


def _open_upstream_tcp(
    target_host: str,
    target_port: int,
    *,
    upstream_proxy: tuple[str, int] | None,
    timeout: float = 12.0,
) -> socket.socket:
    """建立到上游目标的 TCP 连接；若配置了链式 HTTP 上游代理则优先经由 CONNECT 隧道转发。"""
    if upstream_proxy is not None:
        phost, pport = upstream_proxy
        sock: socket.socket | None = None
        try:
            sock = socket.create_connection((phost, pport), timeout=timeout)
            sock.settimeout(timeout)
            connect_req = (
                f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
                f"Host: {target_host}:{target_port}\r\n"
                "Proxy-Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
            sock.sendall(connect_req)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise OSError("上游代理连接已关闭")
                buf += chunk
                if len(buf) > 16_384:
                    raise OSError("上游代理响应头过长")
            status_line = buf.split(b"\r\n", 1)[0].decode("latin1", "ignore")
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or not parts[1].startswith("200"):
                raise OSError(f"上游代理拒绝隧道：{status_line}")
            return sock
        except OSError:
            if sock is not None:
                with contextlib.suppress(Exception):
                    sock.close()
    return socket.create_connection((target_host, target_port), timeout=timeout)


class SystemProxyGuard:
    """带磁盘快照兜底的 Windows 当前用户系统代理守护器（退出必还原）。"""

    def __init__(self, data_dir: Path) -> None:
        self._backup_path = reject_unsafe_path(
            data_dir / PROXY_BACKUP_FILENAME, allow_missing=True
        ).resolve()
        self._active = False
        self._saved_state: dict[str, Any] | None = None

    @property
    def saved_state(self) -> dict[str, Any] | None:
        return self._saved_state

    def enable(self, host: str, port: int) -> None:
        if sys.platform != "win32":
            return
        if self._active:
            return
        import winreg

        saved = _read_windows_proxy_state()
        self._saved_state = saved
        self._backup_path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_path.write_text(json.dumps(saved, indent=2), encoding="utf-8")

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, INET_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, f"{host}:{port}")
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, "localhost;127.*;<local>")
        _refresh_wininet_proxy()
        self._active = True

    def restore(self) -> None:
        if not self._active and not self._backup_path.is_file():
            return
        try:
            if self._saved_state is not None:
                _apply_windows_proxy_state(self._saved_state)
            elif self._backup_path.is_file():
                loaded = json.loads(self._backup_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    _apply_windows_proxy_state(loaded)
        finally:
            self._active = False
            self._saved_state = None
            self._backup_path.unlink(missing_ok=True)


class ProxyCAManager:
    """按机本地随机生成并管理私有代理 CA（绝不内置共享私钥，仅向当前用户根证书库注册）。"""

    def __init__(self, data_dir: Path) -> None:
        self.ca_dir = reject_unsafe_path(data_dir / "proxy_ca", allow_missing=True).resolve()
        self.ca_cer_path = self.ca_dir / "silverpalace_proxy_ca.cer"
        self.ca_pem_path = self.ca_dir / "silverpalace_proxy_ca.pem"
        self.ca_key_path = self.ca_dir / "silverpalace_proxy_ca.key"

    def ensure_ca(self) -> tuple[x509.Certificate, rsa.RSAPrivateKey, str]:
        """加载或首次生成本机独占的本地代理 CA 证书与私钥，返回 (cert, key, sha1_thumbprint)。"""
        self.ca_dir.mkdir(parents=True, exist_ok=True)
        if self.ca_pem_path.is_file() and self.ca_key_path.is_file():
            try:
                cert = x509.load_pem_x509_certificate(self.ca_pem_path.read_bytes())
                key_obj = serialization.load_pem_private_key(
                    self.ca_key_path.read_bytes(), password=None
                )
                now = datetime.datetime.now(datetime.UTC)
                if isinstance(key_obj, rsa.RSAPrivateKey) and cert.not_valid_after_utc > now:
                    der = cert.public_bytes(serialization.Encoding.DER)
                    if not self.ca_cer_path.is_file():
                        self.ca_cer_path.write_bytes(der)
                    thumb = hashlib.sha1(der).hexdigest()  # noqa: S324
                    return cert, key_obj, thumb
            except Exception:
                logger.warning("现有本地代理 CA 损坏或过期，将重新生成。")

        now = datetime.datetime.now(datetime.UTC)
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, hashes.SHA256())
        )
        der = ca_cert.public_bytes(serialization.Encoding.DER)
        self.ca_cer_path.write_bytes(der)
        self.ca_pem_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
        self.ca_key_path.write_bytes(
            ca_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        thumb = hashlib.sha1(der).hexdigest()  # noqa: S324
        return ca_cert, ca_key, thumb

    def build_leaf_cert_files(self, hostname: str) -> tuple[Path, Path]:
        """为白名单内的目标主机签发临时叶子证书（SAN 精确锁定单域名）。"""
        ca_cert, ca_key, _ = self.ensure_ca()
        safe_name = re.sub(r"[^A-Za-z0-9.-]+", "_", hostname.lower())
        leaf_pem = self.ca_dir / f"leaf_{safe_name}.pem"
        leaf_key_path = self.ca_dir / f"leaf_{safe_name}.key"

        now = datetime.datetime.now(datetime.UTC)
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(leaf_name)
            .issuer_name(ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )
        leaf_pem.write_bytes(
            leaf_cert.public_bytes(serialization.Encoding.PEM)
            + ca_cert.public_bytes(serialization.Encoding.PEM)
        )
        leaf_key_path.write_bytes(
            leaf_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        return leaf_pem, leaf_key_path

    @staticmethod
    def _certutil_exe() -> str:
        system_root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidate = Path(system_root) / "System32" / "certutil.exe"
        return str(candidate)

    def is_ca_trusted_current_user(self) -> bool:
        if sys.platform != "win32" or not self.ca_cer_path.is_file():
            return False
        _, _, thumb = self.ensure_ca()
        proc = subprocess.run(  # noqa: S603
            [self._certutil_exe(), "-user", "-verifystore", "Root", thumb],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0

    def install_ca_current_user(self) -> None:
        """向当前用户受信任根证书颁发机构注册本机 CA（无需管理员权限，会弹出系统确认框）。"""
        if sys.platform != "win32":
            return
        self.ensure_ca()
        if self.is_ca_trusted_current_user():
            return
        proc = subprocess.run(  # noqa: S603
            [self._certutil_exe(), "-user", "-addstore", "Root", str(self.ca_cer_path)],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise ProxyCollectorError(
                "未完成本机代理证书信任（若取消了 Windows 安全确认弹窗，请重新开启并点击「是」）。"
            )

    def uninstall_ca_current_user(self, *, remove_files: bool = True) -> bool:
        """从当前用户根证书库卸载本机代理 CA，并可选清除本地证书文件。"""
        removed = False
        if sys.platform == "win32":
            certutil = self._certutil_exe()
            if self.ca_cer_path.is_file():
                thumb = hashlib.sha1(self.ca_cer_path.read_bytes()).hexdigest()  # noqa: S324
                proc = subprocess.run(  # noqa: S603
                    [certutil, "-user", "-delstore", "Root", thumb],
                    capture_output=True,
                    check=False,
                )
                removed = proc.returncode == 0
            else:
                proc = subprocess.run(  # noqa: S603
                    [certutil, "-user", "-delstore", "Root", CA_COMMON_NAME],
                    capture_output=True,
                    check=False,
                )
                removed = proc.returncode == 0

        if remove_files and self.ca_dir.is_dir():
            for child in self.ca_dir.iterdir():
                if child.is_file():
                    child.unlink(missing_ok=True)
        return removed


# ---------------------------------------------------------------------------
# Selective Localhost HTTPS Proxy Session
# ---------------------------------------------------------------------------
def _read_http_message(sock: socket.socket) -> tuple[bytes, dict[str, str], bytes] | None:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(8192)
        if not chunk:
            return None
        buf += chunk
        if len(buf) > 256 * 1024:
            return None
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.decode("latin1").strip().lower()] = v.decode("latin1").strip()

    body = rest
    if "transfer-encoding" in headers and "chunked" in headers["transfer-encoding"].lower():
        raw_chunked = body
        decoded = bytearray()
        while True:
            while b"\r\n" not in raw_chunked:
                c = sock.recv(8192)
                if not c:
                    break
                raw_chunked += c
            if b"\r\n" not in raw_chunked:
                break
            sz_line, raw_chunked = raw_chunked.split(b"\r\n", 1)
            sz = int(sz_line.split(b";", 1)[0].strip() or b"0", 16)
            if sz == 0:
                while b"\r\n" not in raw_chunked:
                    c = sock.recv(4096)
                    if not c:
                        break
                    raw_chunked += c
                break
            while len(raw_chunked) < sz + 2:
                c = sock.recv(8192)
                if not c:
                    break
                raw_chunked += c
            decoded.extend(raw_chunked[:sz])
            raw_chunked = raw_chunked[sz + 2 :]
        body = bytes(decoded)
    elif "content-length" in headers:
        cl = int(headers["content-length"])
        while len(body) < cl:
            c = sock.recv(min(16384, cl - len(body)))
            if not c:
                break
            body += c
        body = body[:cl]
    return head, headers, body


def _blind_tcp_tunnel(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            ready, _, _ = select.select([a, b], [], [], 15.0)
            if not ready:
                break
            for sock in ready:
                data = sock.recv(16384)
                if not data:
                    return
                (b if sock is a else a).sendall(data)
    except OSError:
        pass


class SilverPalaceProxySession:
    """运行期本机定向 HTTPS 代理会话：仅旁路白名单官方抽卡域名并自动拉全部分页。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        api_profile: ApiProfileConfig,
        items_config: ItemsConfig | None = None,
        on_snapshot: Callable[[ProxyCaptureSnapshot], None] | None = None,
        configure_system_proxy: bool = True,
    ) -> None:
        self._data_dir = data_dir
        self._api_profile = api_profile
        self._items_config = items_config
        self._on_snapshot = on_snapshot
        self._configure_system_proxy = configure_system_proxy

        self._allowed_hosts: frozenset[str] = frozenset(
            h.lower() for h in api_profile.allowed_hosts if h.strip()
        )
        self._ca_manager = ProxyCAManager(data_dir)
        self._proxy_guard = SystemProxyGuard(data_dir)

        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._fetch_cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._fetch_serial_lock = threading.Lock()
        self._ssl_contexts: dict[str, ssl.SSLContext] = {}
        self._client_ssl_ctx = ssl.create_default_context()

        self._listening_port: int = 0
        self._upstream_proxy: tuple[str, int] | None = None
        self._batches: dict[tuple[str, str, str], CapturedPoolBatch] = {}
        self._fetch_threads: list[threading.Thread] = []
        self._last_role_id: str = ""
        self._status_message: str = "代理未启动"

    @property
    def listening_port(self) -> int:
        return self._listening_port

    def start(self) -> int:
        if not self._allowed_hosts:
            raise ProxyCollectorError("api_profile.json 未配置任何官方白名单域名。")

        if self._configure_system_proxy and sys.platform == "win32":
            self._ca_manager.install_ca_current_user()

        self._ssl_contexts.clear()
        for host in sorted(self._allowed_hosts):
            leaf_pem, leaf_key = self._ca_manager.build_leaf_cert_files(host)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(leaf_pem), keyfile=str(leaf_key))
            self._ssl_contexts[host] = ctx

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # 严格仅绑定本机回环 127.0.0.1（随机空闲端口），绝不对外网卡暴露
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        srv.settimeout(0.4)
        self._listening_port = int(srv.getsockname()[1])
        self._server_sock = srv
        self._stop_event.clear()
        self._fetch_cancel_event.clear()

        if self._configure_system_proxy:
            self._proxy_guard.enable("127.0.0.1", self._listening_port)
            self._upstream_proxy = _parse_windows_upstream_proxy(
                self._proxy_guard.saved_state,
                own_port=self._listening_port,
            )
            atexit.register(self._proxy_guard.restore)

        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="SilverPalaceProxyAccept",
            daemon=True,
        )
        self._accept_thread.start()
        chain_note = (
            f"（已自动链式兼容上游代理 {self._upstream_proxy[0]}:{self._upstream_proxy[1]}）"
            if self._upstream_proxy is not None
            else ""
        )
        self._emit_snapshot(
            f"代理监听中（127.0.0.1:{self._listening_port}）{chain_note}："
            "请在国服或国际服游戏内逐个点开想同步的「破幕历史」"
        )
        return self._listening_port

    def stop(
        self,
        *,
        wait_for_fetches: bool = True,
        fetch_wait_timeout_s: float = 35.0,
    ) -> list[CapturedPoolBatch]:
        """停止代理、立即恢复系统代理并可选等待进行中的分页拉取结束，返回全部捕获批次。"""
        self._stop_event.set()
        if not wait_for_fetches:
            self._fetch_cancel_event.set()
        if self._configure_system_proxy:
            self._proxy_guard.restore()
        if self._server_sock is not None:
            with contextlib.suppress(OSError):
                self._server_sock.close()
            self._server_sock = None
        if self._accept_thread is not None and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=2.0)

        with self._lock:
            threads = list(self._fetch_threads)
        deadline = time.monotonic() + (fetch_wait_timeout_s if wait_for_fetches else 1.0)
        for th in threads:
            if th.is_alive():
                rem = max(0.05, deadline - time.monotonic())
                th.join(timeout=rem)

        with self._lock:
            return list(self._batches.values())

    def get_batches(self) -> list[CapturedPoolBatch]:
        with self._lock:
            return list(self._batches.values())

    def _emit_snapshot(self, message: str) -> None:
        with self._lock:
            self._status_message = message
            pools_summary: dict[str, int] = {}
            for b in self._batches.values():
                pools_summary[b.pool_display_name] = pools_summary.get(
                    b.pool_display_name, 0
                ) + len(b.records)
            total = sum(len(b.records) for b in self._batches.values())
            masked = mask_role_id(self._last_role_id)
            snap = ProxyCaptureSnapshot(
                listening_port=self._listening_port,
                role_id_masked=masked,
                captured_pools=pools_summary,
                total_records=total,
                status_message=message,
            )
        if self._on_snapshot is not None:
            with contextlib.suppress(Exception):
                self._on_snapshot(snap)

    def _accept_loop(self) -> None:
        srv = self._server_sock
        if srv is None:
            return
        while not self._stop_event.is_set():
            try:
                client_sock, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_client,
                args=(client_sock,),
                daemon=True,
            ).start()

    def _handle_client(self, client_sock: socket.socket) -> None:
        client_sock.settimeout(12.0)
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = client_sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
                if len(buf) > 65_536:
                    return
            head = buf.split(b"\r\n\r\n", 1)[0]
            first_line = head.split(b"\r\n", 1)[0].decode("latin1", "ignore")
            parts = first_line.split(" ")
            if len(parts) < 2:
                return
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                host, _, port_s = target.partition(":")
                port = int(port_s or "443")
                host_lower = host.lower()
                if host_lower in self._allowed_hosts and port == 443:
                    self._handle_allowlisted_mitm(client_sock, host_lower)
                    return
                up = _open_upstream_tcp(
                    host, port, upstream_proxy=self._upstream_proxy, timeout=10.0
                )
                try:
                    client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    _blind_tcp_tunnel(client_sock, up)
                finally:
                    up.close()
            else:
                sp = urlsplit(target)
                host = sp.hostname or ""
                port = sp.port or 80
                if not host:
                    return
                up = _open_upstream_tcp(
                    host, port, upstream_proxy=self._upstream_proxy, timeout=10.0
                )
                try:
                    up.sendall(buf)
                    _blind_tcp_tunnel(client_sock, up)
                finally:
                    up.close()
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                client_sock.close()

    def _handle_allowlisted_mitm(self, client_sock: socket.socket, host: str) -> None:
        ssl_ctx = self._ssl_contexts.get(host)
        if ssl_ctx is None:
            return
        client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        try:
            tls_client = ssl_ctx.wrap_socket(client_sock, server_side=True)
        except ssl.SSLError:
            return

        tls_client.settimeout(15.0)
        try:
            while not self._stop_event.is_set():
                req = _read_http_message(tls_client)
                if req is None:
                    break
                req_head, _req_hdrs, req_body = req
                first_line = req_head.split(b"\r\n", 1)[0].decode("latin1", "ignore")
                parts = first_line.split(" ")
                target_path = parts[1] if len(parts) >= 2 else "/"
                sp = urlsplit(target_path)

                raw_up = _open_upstream_tcp(
                    host, 443, upstream_proxy=self._upstream_proxy, timeout=15.0
                )
                tls_up = self._client_ssl_ctx.wrap_socket(raw_up, server_hostname=host)
                tls_up.settimeout(15.0)
                try:
                    out_lines = [req_head.split(b"\r\n", 1)[0]]
                    for line in req_head.split(b"\r\n")[1:]:
                        low = line.lower()
                        if low.startswith(
                            (b"proxy-connection:", b"connection:", b"accept-encoding:")
                        ):
                            continue
                        out_lines.append(line)
                    out_lines.append(b"Accept-Encoding: gzip, identity")
                    out_lines.append(b"Connection: close")
                    tls_up.sendall(b"\r\n".join(out_lines) + b"\r\n\r\n" + req_body)
                    resp = _read_http_message(tls_up)
                finally:
                    with contextlib.suppress(OSError):
                        tls_up.close()

                if resp is None:
                    break
                resp_head, resp_hdrs, resp_body = resp

                # 先无阻塞转发响应给游戏内 CEF3，保证页面显示流畅无卡顿
                resp_lines = [resp_head.split(b"\r\n", 1)[0]]
                for line in resp_head.split(b"\r\n")[1:]:
                    low = line.lower()
                    if low.startswith((b"transfer-encoding:", b"content-length:", b"connection:")):
                        continue
                    resp_lines.append(line)
                resp_lines.append(f"Content-Length: {len(resp_body)}".encode("ascii"))
                resp_lines.append(b"Connection: keep-alive")
                tls_client.sendall(b"\r\n".join(resp_lines) + b"\r\n\r\n" + resp_body)

                # 旁路识别 /gacha/redirect 响应中的一次性实时 Bearer Token，后台自动全分页拉取
                if "/gacha/redirect" in sp.path:
                    self._inspect_redirect_response(host, sp.query, resp_hdrs, resp_body)
        except (OSError, ssl.SSLError):
            pass
        finally:
            with contextlib.suppress(OSError):
                tls_client.close()

    def _inspect_redirect_response(
        self,
        host: str,
        raw_query: str,
        resp_hdrs: dict[str, str],
        resp_body: bytes,
    ) -> None:
        plain = resp_body
        ce = resp_hdrs.get("content-encoding", "").lower()
        if ce == "gzip":
            with contextlib.suppress(OSError, EOFError):
                plain = gzip.decompress(resp_body)
        elif ce == "deflate":
            with contextlib.suppress(zlib.error):
                plain = zlib.decompress(resp_body)

        html_text = plain.decode("utf-8", errors="ignore")
        token_m = _TOKEN_HTML_RE.search(html_text)
        if not token_m:
            return
        access_token = token_m.group(1).strip()
        if not access_token:
            return

        list_m = _LIST_URL_HTML_RE.search(html_text)
        list_path = list_m.group(1).strip() if list_m else "/server/index.php/gacha/get_list"

        qs = parse_qs(raw_query)
        role_id = (qs.get("role_id") or qs.get("user_id") or [""])[0].strip()
        raw_region = (qs.get("region") or [""])[0].strip().lower()
        region, server_tag = resolve_region_and_server_tag(raw_region, host)
        pool_id = (qs.get("pool_id") or [""])[0].strip()
        try:
            offset_sec = int((qs.get("timeoffset") or ["28800"])[0])
        except ValueError:
            offset_sec = 28800
        server_tz = timeoffset_seconds_to_iana_tz(offset_sec)

        worker = threading.Thread(
            target=self._fetch_pool_in_background,
            args=(host, list_path, access_token, role_id, region, server_tag, server_tz, pool_id),
            daemon=True,
        )
        with self._lock:
            if role_id:
                self._last_role_id = role_id
            self._fetch_threads.append(worker)
        worker.start()

    def _fetch_pool_in_background(
        self,
        host: str,
        list_path: str,
        access_token: str,
        role_id: str,
        region: RegionType,
        server_tag: str,
        server_tz: str,
        pool_id: str,
    ) -> None:
        redact_keys = self._api_profile.url_extraction.redact_query_keys
        fallback_pt = resolve_pool_type(None, pool_id)
        pool_label = _POOL_DISPLAY_NAME.get(fallback_pt, f"卡池 {pool_id or '?'}")
        srv_prefix = f"[{server_tag}] " if server_tag != "CN" else ""
        upstream_url = (
            f"http://{self._upstream_proxy[0]}:{self._upstream_proxy[1]}"
            if self._upstream_proxy is not None
            else None
        )
        try:
            self._emit_snapshot(
                f"{srv_prefix}已捕获「{pool_label}」实时凭据，等待错峰安全拉取全部历史页..."
            )
            # 串行化多池后台拉取，彻底避免玩家快速切换 5 个卡池时并发打爆官方 HTTP 429 频控
            with self._fetch_serial_lock:
                if self._fetch_cancel_event.is_set():
                    return
                self._emit_snapshot(
                    f"{srv_prefix}正在拉取「{pool_label}」历史分页（错峰防频控中）..."
                )
                raw_rows, total_pages = fetch_all_pages_with_bearer_token(
                    host=host,
                    list_path=list_path,
                    access_token=access_token,
                    api_profile=self._api_profile,
                    upstream_proxy_url=upstream_url,
                    initial_delay_s=1.2,
                    cancel_event=self._fetch_cancel_event,
                    on_progress=lambda msg: self._emit_snapshot(
                        f"{srv_prefix}「{pool_label}」{msg}"
                    ),
                )
                pool_type, display_name, parsed_records = parse_silver_palace_gacha_rows(
                    raw_rows,
                    pool_id=pool_id,
                    server_timezone=server_tz,
                    items_config=self._items_config,
                    source_batch_id=f"proxy_{server_tag.lower()}_{pool_id}_{int(time.time())}",
                )
                batch = CapturedPoolBatch(
                    role_id=role_id or "proxy_default",
                    region=region,
                    server_timezone=server_tz,
                    pool_id=pool_id,
                    pool_type=pool_type,
                    pool_display_name=display_name,
                    records=tuple(parsed_records),
                    total_pages=total_pages,
                    server_tag=server_tag,
                )
                batch_key = (batch.region, batch.role_id, batch.pool_id or batch.pool_type)
                with self._lock:
                    existing = self._batches.get(batch_key)
                    if existing is None or batch.records or not existing.records:
                        self._batches[batch_key] = batch
                self._emit_snapshot(
                    f"{srv_prefix}已完成「{display_name}」拉取：{len(parsed_records)} 条记录"
                    f"（共 {total_pages} 页）"
                )
                # 池间留 0.6s 温和冷却，避免紧接着拉下一个池子立刻触发 429
                _interruptible_sleep(
                    0.6, sleep_fn=time.sleep, cancel_event=self._fetch_cancel_event
                )
        except Exception as exc:
            safe_err = redact_sensitive_text(str(exc), extra_keys=redact_keys)
            logger.warning("代理后台拉取卡池 %s 失败：%s", pool_id, safe_err)
            self._emit_snapshot(f"{srv_prefix}拉取「{pool_label}」失败：{safe_err}")
