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
import uuid
import zlib
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from silver_palace.config_loader import ApiProfileConfig, ItemsConfig
from silver_palace.gacha.collectors.cache_extractor import (
    UrlSecurityError,
    validate_authorized_url,
)
from silver_palace.models.schema import (
    GachaRecordInput,
    ItemType,
    PoolType,
    RarityType,
    RegionType,
    local_time_to_utc_iso8601,
    redact_sensitive_text,
)
from silver_palace.paths import (
    get_current_user_sid_string,
    get_windows_system32_dir,
    reject_unsafe_path,
)

logger = logging.getLogger(__name__)

CA_COMMON_NAME: Final[str] = "SilverPalace-Toolkit Local Proxy CA"
CA_VALIDITY_HOURS: Final[int] = 4
LEAF_VALIDITY_HOURS: Final[int] = 2
PROXY_BACKUP_FILENAME: Final[str] = "proxy_backup.json"
PROXY_GUARD_MUTEX_NAME: Final[str] = "Local\\SilverPalaceToolkit_SystemProxyGuard"
INET_REG_PATH: Final[str] = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
INTERNET_OPTION_SETTINGS_CHANGED: Final[int] = 39
INTERNET_OPTION_REFRESH: Final[int] = 37
MAX_PROXY_HTTP_HEADER_BYTES: Final[int] = 256 * 1024
MAX_PROXY_HTTP_BODY_BYTES: Final[int] = 16 * 1024 * 1024
MAX_PROXY_DECOMPRESSED_BYTES: Final[int] = 8 * 1024 * 1024
MAX_PROXY_CONCURRENT_CLIENTS: Final[int] = 64
MAX_PROXY_SESSION_FETCH_TASKS: Final[int] = 32
MAX_PROXY_CAPTURED_BATCHES: Final[int] = 32
_PROXY_TUNNEL_IDLE_TIMEOUT_S: Final[float] = 120.0
_CREATE_NO_WINDOW: Final[int] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DEFAULT_CA_PERMITTED_HOSTS: Final[tuple[str, ...]] = (
    "pd-release-cn-gacha.happyelement.com.cn",
    "pd-release-asia-gacha.silverpalacegame.com",
    "pd-release-na-gacha.silverpalacegame.com",
    "pd-release-eu-gacha.silverpalacegame.com",
    "pd-release-hmt-gacha.silverpalacegame.com",
)
_KNOWN_GAME_BROWSER_EXES: Final[frozenset[str]] = frozenset(
    {
        "epicwebhelper.exe",
        "silverpalaceclient-win64-shipping.exe",
        "silverpalaceclient.exe",
    }
)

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


@dataclass(frozen=True, slots=True)
class ProxySessionDiagnostics:
    """代理会话脱敏诊断计数（用于 0 记录时精准定位卡点，绝不含凭据或完整 UID）。"""

    total_connections: int = 0
    rejected_peer_count: int = 0
    allowlisted_connects: int = 0
    tls_handshake_errors: int = 0
    allowlisted_requests: int = 0
    redirect_hits: int = 0
    bearer_hits: int = 0
    fetch_errors: int = 0
    last_error: str = ""

    def explain_zero_capture(self) -> tuple[str, str]:
        """按本次会话真实计数生成可读的中文定位标题与可操作建议。"""
        if self.fetch_errors > 0 and self.last_error:
            return (
                "代理拉取失败",
                f"已还原系统代理。已捕获实时凭据，但分页拉取失败：{self.last_error}",
            )
        if self.rejected_peer_count > 0 and self.allowlisted_connects == 0:
            return (
                "连接被本机安全校验拦截",
                f"已还原系统代理。代理收到 {self.total_connections} 次本机连接，但有 "
                f"{self.rejected_peer_count} 次因跨会话/高权限进程校验被拦截；"
                "请尝试直接通过游戏官方启动器启动游戏，或以相同权限运行本工具。",
            )
        if self.tls_handshake_errors > 0 and self.allowlisted_requests == 0:
            return (
                "代理证书未被游戏信任",
                f"已还原系统代理。已检测到 {self.allowlisted_connects} 次官方抽卡连接，"
                f"但证书握手失败 {self.tls_handshake_errors} 次；请确认开启代理时对 Windows "
                "证书弹窗点了「是」，关闭游戏内旧历史窗口后重新点开（必要时重启游戏）。",
            )
        if self.allowlisted_requests > 0 and self.bearer_hits == 0:
            return (
                "未识别到实时抽卡凭据",
                f"已还原系统代理。已旁路 {self.allowlisted_requests} 条官方域名请求，但未发现"
                "有效实时凭据；请在代理开启期间关闭游戏内已打开的「破幕历史」弹窗并重新点开。",
            )
        if self.total_connections == 0:
            return (
                "游戏流量未经过本机代理",
                "已还原系统代理。监听期间代理收到 0 次连接，说明流量绕过了 Windows 系统代理；"
                "请先临时关闭 UU/雷神/奇游等加速器或代理软件的 TUN（虚拟网卡）模式后再试。",
            )
        return (
            "未检测到官方抽卡页面请求",
            f"已还原系统代理。代理共收到 {self.total_connections} 次常规流量，但未收到"
            "《白银之城》官方抽卡域名请求；请在开启代理后再切回游戏，关闭旧弹窗并重新点开"
            "「破幕历史」（若开着加速器请先关闭）。",
        )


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
    trust_env: bool = False,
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

    raw_list_path = list_path.strip()
    candidate_url = urljoin(f"https://{host}/", raw_list_path or "/")
    try:
        base_url = validate_authorized_url(candidate_url, api_profile)
    except UrlSecurityError as exc:
        raise ProxyCollectorError(f"安全红线拦截：列表接口地址非法（{exc}）。") from exc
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
    seen_cursors: set[str] = set()
    started_at = time.monotonic()
    total_timeout_s = max(10.0, float(api_profile.pagination.total_timeout_s))

    # 代理模式下 trust_env=False 防止自身请求回环打进本地监听端口；
    # 手动链接 / 缓存直连模式传 trust_env=True 以兼容国际服 Clash/v2rayN 系统代理。
    effective_proxy = upstream_proxy_url if transport is None else None
    with httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        trust_env=trust_env if effective_proxy is None else False,
        proxy=effective_proxy,
        transport=transport,
    ) as client:
        while page <= total_pages and page <= max_pages and len(all_rows) < max_records:
            if cancel_event is not None and cancel_event.is_set():
                break
            if (time.monotonic() - started_at) > total_timeout_s:
                raise ProxyCollectorError(
                    f"记录拉取总耗时超出上限（{total_timeout_s:.0f} 秒），已安全中止。"
                )

            payload: dict[str, Any] | None = None
            rate_limit_attempts = 0
            transient_attempts = 0

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return all_rows, total_pages
                if (time.monotonic() - started_at) > total_timeout_s:
                    raise ProxyCollectorError(
                        f"记录拉取总耗时超出上限（{total_timeout_s:.0f} 秒），已安全中止。"
                    )

                params = {
                    "page": str(page),
                    "cursor": cursor,
                    "t": str(int(time.time() * 1000)),
                }
                status_code = 0
                retry_after_hdr: str | None = None
                raw_body = bytearray()
                try:
                    # 严格流式读取并在达到 max_bytes+1 时立即中止，杜绝后验体积校验 OOM
                    with client.stream("GET", base_url, params=params, headers=req_headers) as resp:
                        status_code = resp.status_code
                        retry_after_hdr = resp.headers.get("Retry-After")
                        for chunk in resp.iter_bytes():
                            raw_body.extend(chunk)
                            if len(raw_body) > max_bytes:
                                raise ProxyCollectorError(
                                    f"响应体积超过安全上限（{max_bytes} 字节）。"
                                )
                except ProxyCollectorError:
                    raise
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

                if status_code == 429:
                    rate_limit_attempts += 1
                    # 一旦命中官方频控，后续分页自动自适应降速，避免连续撞墙
                    current_interval_s = min(2.0, max(current_interval_s * 1.5, 1.1))
                    if rate_limit_attempts > max_rate_limit_retries:
                        raise ProxyCollectorError(
                            f"官方记录接口触发频率限制（HTTP 429），已自动退避重试 "
                            f"{max_rate_limit_retries} 次仍受限；"
                            "请稍等 15～30 秒后重新点开该卡池的「破幕历史」再试。"
                        )
                    retry_after = _parse_retry_after_seconds(retry_after_hdr)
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

                if status_code in _RETRYABLE_HTTP_STATUS:
                    transient_attempts += 1
                    if transient_attempts > max_transient_retries:
                        raise ProxyCollectorError(
                            f"官方记录接口返回异常状态码 HTTP {status_code}（已重试）。"
                        )
                    wait_s = min(8.0, 1.2 * transient_attempts)
                    if on_progress is not None:
                        on_progress(
                            f"官方接口临时繁忙（HTTP {status_code}），"
                            f"{wait_s:.1f} 秒后自动重试第 {page} 页..."
                        )
                    if not _interruptible_sleep(
                        wait_s, sleep_fn=sleep_fn, cancel_event=cancel_event
                    ):
                        return all_rows, total_pages
                    continue

                if status_code != 200:
                    raise ProxyCollectorError(f"官方记录接口返回异常状态码 HTTP {status_code}。")

                try:
                    parsed_json = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ProxyCollectorError(f"官方记录接口返回了无法解析的 JSON：{exc}") from exc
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
            next_cursor_str = "" if next_cursor is None else str(next_cursor)
            if not next_cursor_str or next_cursor_str in seen_cursors:
                break
            seen_cursors.add(next_cursor_str)
            cursor = next_cursor_str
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


_INET_PROXY_KEYS: Final[tuple[str, ...]] = (
    "ProxyEnable",
    "ProxyServer",
    "ProxyOverride",
    "AutoConfigURL",
)


def _is_pid_alive(pid: int) -> bool:
    """检测指定 PID 进程当前是否仍存活（用于防止双开互相覆盖或误抢活跃代理）。"""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    th32cs_snapprocess = 0x00000002
    invalid_handle = ctypes.c_void_p(-1).value
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if not snap or snap == invalid_handle:
        return False
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        ok = bool(kernel32.Process32FirstW(snap, ctypes.byref(entry)))
        while ok:
            if int(entry.th32ProcessID) == pid:
                return True
            ok = bool(kernel32.Process32NextW(snap, ctypes.byref(entry)))
        return False
    finally:
        kernel32.CloseHandle(snap)


def _read_windows_proxy_state() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    import winreg

    state: dict[str, Any] = {}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_REG_PATH, 0, winreg.KEY_READ) as key:
        for name in _INET_PROXY_KEYS:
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
        for name in _INET_PROXY_KEYS:
            if name not in state:
                continue
            entry = state.get(name)
            if entry is None:
                with contextlib.suppress(FileNotFoundError):
                    winreg.DeleteValue(key, name)
            else:
                winreg.SetValueEx(key, name, 0, int(entry["type"]), entry["value"])
    _refresh_wininet_proxy()


def _unwrap_proxy_backup_payload(raw_obj: Any) -> tuple[int | None, dict[str, Any] | None]:
    """解析 proxy_backup.json（兼容新版带 owner_pid 封装与旧版扁平字典）。"""
    if not isinstance(raw_obj, dict):
        return None, None
    if "state" in raw_obj and isinstance(raw_obj["state"], dict):
        raw_pid = raw_obj.get("owner_pid")
        owner_pid = int(raw_pid) if isinstance(raw_pid, int) else None
        return owner_pid, raw_obj["state"]
    return None, raw_obj


def restore_stale_proxy_if_needed(data_dir: Path) -> bool:
    """启动自检：仅当遗留 proxy_backup.json 所属进程已退出时，自动恢复系统原始代理。"""
    backup_path = data_dir / PROXY_BACKUP_FILENAME
    if not backup_path.is_file():
        return False
    try:
        safe_backup = reject_unsafe_path(backup_path, allow_missing=False).resolve()
        raw_obj = json.loads(safe_backup.read_text(encoding="utf-8"))
        owner_pid, saved_state = _unwrap_proxy_backup_payload(raw_obj)
        if owner_pid is not None and owner_pid != os.getpid() and _is_pid_alive(owner_pid):
            logger.info(
                "检测到另一活跃实例（PID=%d）正在使用本机代理，跳过启动代理恢复。",
                owner_pid,
            )
            return False
        if saved_state is not None:
            _apply_windows_proxy_state(saved_state)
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
    """建立到上游目标的 TCP 连接；配置了链式上游代理时经由 CONNECT 转发（失败不静默 Fail-Open）。"""
    if upstream_proxy is not None:
        phost, pport = upstream_proxy
        sock: socket.socket | None = None
        formatted_host = f"[{target_host}]" if ":" in target_host else target_host
        try:
            connect_req = (
                f"CONNECT {formatted_host}:{target_port} HTTP/1.1\r\n"
                f"Host: {formatted_host}:{target_port}\r\n"
                "Proxy-Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
        except UnicodeEncodeError as exc:
            raise OSError(f"上游目标主机名包含非 ASCII 字符：{exc}") from exc
        try:
            sock = socket.create_connection((phost, pport), timeout=timeout)
            sock.settimeout(timeout)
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
            raise
    return socket.create_connection((target_host, target_port), timeout=timeout)


class SystemProxyGuard:
    """带命名互斥锁、PID 归属检测与原子磁盘快照兜底的 Windows 系统代理守护器（退出必还原）。"""

    def __init__(self, data_dir: Path) -> None:
        self._backup_path = reject_unsafe_path(
            data_dir / PROXY_BACKUP_FILENAME, allow_missing=True
        ).resolve()
        self._active = False
        self._saved_state: dict[str, Any] | None = None
        self._mutex_handle: int | None = None

    @property
    def saved_state(self) -> dict[str, Any] | None:
        return self._saved_state

    def _acquire_mutex(self) -> None:
        if sys.platform != "win32" or self._mutex_handle is not None:
            return
        error_already_exists = 183
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateMutexW(None, False, PROXY_GUARD_MUTEX_NAME)
        last_err = ctypes.get_last_error()
        if not handle:
            raise ProxyCollectorError("无法创建系统代理互斥锁。")
        if last_err == error_already_exists:
            kernel32.CloseHandle(handle)
            raise ProxyCollectorError(
                "检测到另一个 SilverPalace-Toolkit 实例正在占用本机代理，请先停止该实例后再试。"
            )
        self._mutex_handle = int(handle)

    def _release_mutex(self) -> None:
        if sys.platform != "win32" or self._mutex_handle is None:
            return
        kernel32 = ctypes.windll.kernel32
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        with contextlib.suppress(Exception):
            kernel32.CloseHandle(self._mutex_handle)
        self._mutex_handle = None

    def _write_backup_atomically(self, saved: dict[str, Any]) -> None:
        self._backup_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"owner_pid": os.getpid(), "state": saved}
        tmp_path = self._backup_path.with_name(f".{self._backup_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._backup_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def enable(self, host: str, port: int) -> None:
        if sys.platform != "win32":
            return
        if self._active:
            return
        import winreg

        self._acquire_mutex()
        try:
            # 若存在遗留备份：属活跃其他进程则拒绝抢占；属已死进程则先复用其保存的原始系统代理
            if self._backup_path.is_file():
                try:
                    raw_existing = json.loads(self._backup_path.read_text(encoding="utf-8"))
                    owner_pid, stale_state = _unwrap_proxy_backup_payload(raw_existing)
                except (OSError, json.JSONDecodeError):
                    owner_pid, stale_state = None, None
                if owner_pid is not None and owner_pid != os.getpid() and _is_pid_alive(owner_pid):
                    raise ProxyCollectorError(
                        f"另一运行实例（PID={owner_pid}）正在占用系统代理，已阻止覆盖您的原始网络设置。"
                    )
                saved = stale_state if stale_state is not None else _read_windows_proxy_state()
            else:
                saved = _read_windows_proxy_state()

            self._saved_state = saved
            self._write_backup_atomically(saved)

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, INET_REG_PATH, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
                winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, f"{host}:{port}")
                winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, "localhost;127.*;<local>")
                # 临时暂停 PAC AutoConfigURL 防止分流冲突，退出时完整还原
                with contextlib.suppress(FileNotFoundError):
                    winreg.DeleteValue(key, "AutoConfigURL")
            _refresh_wininet_proxy()
            self._active = True
        except Exception:
            self._release_mutex()
            raise

    def restore(self) -> None:
        if not self._active and not self._backup_path.is_file():
            self._release_mutex()
            return
        restored_ok = False
        try:
            state_to_apply: dict[str, Any] | None = self._saved_state
            if state_to_apply is None and self._backup_path.is_file():
                loaded = json.loads(self._backup_path.read_text(encoding="utf-8"))
                owner_pid, unwrapped = _unwrap_proxy_backup_payload(loaded)
                if owner_pid is not None and owner_pid != os.getpid() and _is_pid_alive(owner_pid):
                    return
                state_to_apply = unwrapped
            if state_to_apply is not None:
                _apply_windows_proxy_state(state_to_apply)
            restored_ok = True
        except Exception as exc:
            logger.warning("恢复系统代理失败（已保留备份文件以供下次启动自愈）：%s", exc)
        finally:
            self._active = False
            if restored_ok:
                self._saved_state = None
                self._backup_path.unlink(missing_ok=True)
            self._release_mutex()


def _lookup_loopback_peer_pid_win32(peer_port: int, server_port: int) -> int | None:
    """在 Windows 下经 iphlpapi.GetExtendedTcpTable 查询回环连接发起进程 PID（零 OpenProcess）。"""
    if sys.platform != "win32":
        return None
    af_inet = 2
    tcp_table_owner_pid_connections = 4
    error_insufficient_buffer = 122

    class _MibTcpRowOwnerPid(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    try:
        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        iphlpapi.GetExtendedTcpTable(
            None, ctypes.byref(size), False, af_inet, tcp_table_owner_pid_connections, 0
        )
        if size.value <= 0:
            return None
        buf_size = int(size.value) + 4096
        raw = (ctypes.c_byte * buf_size)()
        rc = error_insufficient_buffer
        for _ in range(3):
            size.value = buf_size
            rc = int(
                iphlpapi.GetExtendedTcpTable(
                    raw, ctypes.byref(size), False, af_inet, tcp_table_owner_pid_connections, 0
                )
            )
            if rc == 0:
                break
            if rc != error_insufficient_buffer:
                return None
            buf_size = max(buf_size * 2, int(size.value) + 4096)
            raw = (ctypes.c_byte * buf_size)()
        if rc != 0:
            return None
        count = int(ctypes.cast(raw, ctypes.POINTER(wintypes.DWORD)).contents.value)
        rows = (_MibTcpRowOwnerPid * count).from_buffer(raw, ctypes.sizeof(wintypes.DWORD))
        target_local_port = socket.htons(peer_port) & 0xFFFF
        target_remote_port = socket.htons(server_port) & 0xFFFF
        loopback_addr = int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
        for row in rows:
            # MIB_TCPROW_OWNER_PID 端口仅低 16 位有效，高 16 位可能含未初始化数据
            if (
                int(row.dwLocalAddr) == loopback_addr
                and int(row.dwRemoteAddr) == loopback_addr
                and (int(row.dwLocalPort) & 0xFFFF) == target_local_port
                and (int(row.dwRemotePort) & 0xFFFF) == target_remote_port
            ):
                return int(row.dwOwningPid)
    except Exception:
        return None
    return None


def _lookup_current_session_process_info_win32(
    target_pid: int | None = None,
) -> dict[int, tuple[str | None, str]] | None:
    """经 WTSEnumerateProcessesExW 枚举当前会话进程 -> (SID, 进程名)，支持单 PID 惰性转换。"""
    if sys.platform != "win32":
        return None

    class _WtsProcessInfoExW(ctypes.Structure):
        _fields_ = [
            ("SessionId", wintypes.DWORD),
            ("ProcessId", wintypes.DWORD),
            ("pProcessName", wintypes.LPWSTR),
            ("pUserSid", ctypes.c_void_p),
            ("NumberOfThreads", wintypes.DWORD),
            ("HandleCount", wintypes.DWORD),
            ("PagefileUsage", wintypes.DWORD),
            ("PeakPagefileUsage", wintypes.DWORD),
            ("WorkingSetSize", wintypes.DWORD),
            ("PeakWorkingSetSize", wintypes.DWORD),
            ("UserTime", wintypes.LARGE_INTEGER),
            ("KernelTime", wintypes.LARGE_INTEGER),
        ]

    try:
        wts = ctypes.windll.wtsapi32
        adv = ctypes.windll.advapi32
        kernel32 = ctypes.windll.kernel32
        wts.WTSEnumerateProcessesExW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        wts.WTSEnumerateProcessesExW.restype = wintypes.BOOL
        wts.WTSFreeMemoryExW.argtypes = [wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        wts.WTSFreeMemoryExW.restype = wintypes.BOOL
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
        adv.ConvertSidToStringSidW.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        level = wintypes.DWORD(1)
        p_info = ctypes.c_void_p(0)
        p_cnt = wintypes.DWORD(0)
        # WTS_CURRENT_SESSION = (DWORD)-1 = 0xFFFFFFFF，严格仅枚举当前登录用户的交互会话
        # （注：WTS_ANY_SESSION 才是 0xFFFFFFFE，切勿混淆）
        wts_current_session = 0xFFFFFFFF
        ok = bool(
            wts.WTSEnumerateProcessesExW(
                0,
                ctypes.byref(level),
                wts_current_session,
                ctypes.byref(p_info),
                ctypes.byref(p_cnt),
            )
        )
        if not ok or not p_info.value:
            return None
        my_pid = os.getpid()
        raw_ptrs: list[tuple[int, int, int, str]] = []
        my_session_id: int | None = None
        target_entry: tuple[int, int, int, str] | None = None

        def _convert_sid(ptr: int) -> str | None:
            if not ptr:
                return None
            sid_ptr = wintypes.LPWSTR()
            if adv.ConvertSidToStringSidW(ptr, ctypes.byref(sid_ptr)):
                try:
                    return str(sid_ptr.value) if sid_ptr.value else None
                finally:
                    kernel32.LocalFree(sid_ptr)
            return None

        try:
            arr = ctypes.cast(p_info, ctypes.POINTER(_WtsProcessInfoExW))
            for idx in range(int(p_cnt.value)):
                item = arr[idx]
                pid = int(item.ProcessId)
                sess_id = int(item.SessionId)
                proc_name = str(item.pProcessName or "")
                sid_addr = int(item.pUserSid or 0)
                if pid == my_pid:
                    my_session_id = sess_id
                rec = (pid, sess_id, sid_addr, proc_name)
                if target_pid is not None and pid == target_pid:
                    target_entry = rec
                raw_ptrs.append(rec)

            # 快路径（99% 场景）：目标 PID 位于当前会话且自带可见 SID，仅转换该 1 个 SID 即可返回
            if (
                target_entry is not None
                and (my_session_id is None or target_entry[1] == my_session_id)
                and target_entry[2]
            ):
                return {target_entry[0]: (_convert_sid(target_entry[2]), target_entry[3])}

            # 沙箱 / 提权回退路径：转换当前会话全部进程 SID 以支持父进程链归属验证
            result: dict[int, tuple[str | None, str]] = {}
            for pid, sess_id, sid_addr, proc_name in raw_ptrs:
                if my_session_id is None or sess_id == my_session_id:
                    result[pid] = (_convert_sid(sid_addr), proc_name)
            return result
        finally:
            wts.WTSFreeMemoryExW(1, p_info, p_cnt.value)
    except Exception:
        return None


def _lookup_current_session_processes_win32() -> dict[int, str | None] | None:
    """经 WTSEnumerateProcessesExW 枚举当前会话全部 PID -> 用户 SID（零 OpenProcess）。"""
    info = _lookup_current_session_process_info_win32()
    if info is None:
        return None
    return {pid: sid for pid, (sid, _name) in info.items()}


def _lookup_parent_pids_win32() -> dict[int, int]:
    """经 CreateToolhelp32Snapshot 构建全机 PID -> ParentPID 映射表（零 OpenProcess）。"""
    if sys.platform != "win32":
        return {}

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    th32cs_snapprocess = 0x00000002
    invalid_handle = ctypes.c_void_p(-1).value
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if not snap or snap == invalid_handle:
        return {}
    mapping: dict[int, int] = {}
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        ok = bool(kernel32.Process32FirstW(snap, ctypes.byref(entry)))
        while ok:
            mapping[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            ok = bool(kernel32.Process32NextW(snap, ctypes.byref(entry)))
    finally:
        kernel32.CloseHandle(snap)
    return mapping


def _lookup_pid_user_sid_win32(pid: int) -> str | None:
    """通过 wtsapi32.WTSEnumerateProcessesExW 读取指定 PID 的用户 SID（零 OpenProcess）。"""
    if sys.platform != "win32" or pid <= 0:
        return None
    procs = _lookup_current_session_processes_win32()
    if procs is None:
        return None
    return procs.get(pid)


def _verify_peer_pid_belongs_to_current_user(
    peer_pid: int,
    expected_sid: str,
    session_procs: dict[int, str | None],
    parent_pids: dict[int, int],
    *,
    peer_process_name: str = "",
) -> bool:
    """校验 PID 是否归属当前用户会话：精确核对可见 SID，并兼容 CEF 沙箱/UAC 提权子进程。"""
    if peer_pid not in session_procs:
        # 位于 Session 0（系统服务）或其它登录用户会话（RDP / 快速用户切换）→ 拒绝
        return False

    peer_sid = session_procs[peer_pid]
    if peer_sid is not None:
        return peer_sid == expected_sid

    # 当 Windows WTS 对沙箱（如 UE5 CEF EpicWebHelper.exe）或 UAC 提权进程隐藏 pUserSid 时，
    # 沿无 OpenProcess 的父进程链核验归属：
    # - 命中同会话可见祖先 SID：必须等于 expected_sid；
    # - 命中跨会话存活父进程（如 Session 0 服务）：仅放行已知游戏/内置浏览器进程名
    #   （兼容经 UU/雷神等服务拉起的提权游戏），其余一律拒绝；
    # - 全部存活祖先均位于当前用户交互会话且无冲突 SID（如启动器已退出的提权游戏）：放行。
    cur = peer_pid
    visited: set[int] = {cur}
    for _ in range(8):
        parent_pid = parent_pids.get(cur, 0)
        if parent_pid <= 0 or parent_pid in visited:
            break
        visited.add(parent_pid)
        if parent_pid in session_procs:
            ancestor_sid = session_procs[parent_pid]
            if ancestor_sid is not None:
                return ancestor_sid == expected_sid
            cur = parent_pid
            continue
        if parent_pid in parent_pids:
            # 存活父进程不在当前用户会话（如 Session 0 服务或 UAC Appinfo）
            return peer_process_name.strip().casefold() in _KNOWN_GAME_BROWSER_EXES
        # 父进程已退出（如启动器拉起提权游戏后关闭）→ 仅依赖同会话验证放行
        break
    return True


def _verify_same_user_loopback_peer(
    peer_ip: str,
    peer_port: int,
    server_port: int,
    expected_sid: str | None,
) -> bool:
    """A2：仅放行来自 127.0.0.1 且归属当前 Windows 用户会话/SID 的本机连接（Fail-Closed）。"""
    if peer_ip != "127.0.0.1":
        return False
    if sys.platform != "win32":
        return True
    if not expected_sid:
        return False
    peer_pid = _lookup_loopback_peer_pid_win32(peer_port, server_port)
    if peer_pid is None:
        return False
    proc_info = _lookup_current_session_process_info_win32(target_pid=peer_pid)
    if proc_info is None or peer_pid not in proc_info:
        return False
    peer_sid, peer_name = proc_info[peer_pid]
    if peer_sid is not None:
        return peer_sid == expected_sid
    session_procs = {pid: sid for pid, (sid, _nm) in proc_info.items()}
    parent_pids = _lookup_parent_pids_win32()
    return _verify_peer_pid_belongs_to_current_user(
        peer_pid,
        expected_sid,
        session_procs,
        parent_pids,
        peer_process_name=peer_name,
    )


class ProxyCAManager:
    """会话级临时代理 CA（A1）：私钥纯内存驻留不落盘、4 小时有效、NameConstraints 严格限域。"""

    def __init__(
        self,
        data_dir: Path,
        *,
        permitted_hosts: Sequence[str] = _DEFAULT_CA_PERMITTED_HOSTS,
    ) -> None:
        self.ca_dir = reject_unsafe_path(data_dir / "proxy_ca", allow_missing=True).resolve()
        self.ca_cer_path = self.ca_dir / "silverpalace_proxy_ca.cer"
        self.ca_pem_path = self.ca_dir / "silverpalace_proxy_ca.pem"
        self.ca_key_path = self.ca_dir / "silverpalace_proxy_ca.key"
        self.ca_key_dpapi_path = self.ca_dir / "silverpalace_proxy_ca.key.dpapi"
        norm_hosts = sorted({h.strip().lower() for h in permitted_hosts if h.strip()})
        self._permitted_hosts: tuple[str, ...] = tuple(norm_hosts or _DEFAULT_CA_PERMITTED_HOSTS)
        self._ephemeral_ca: tuple[x509.Certificate, rsa.RSAPrivateKey, str] | None = None

    def _cert_matches_name_constraints(self, cert: x509.Certificate) -> bool:
        try:
            nc = cert.extensions.get_extension_for_class(x509.NameConstraints)
        except x509.ExtensionNotFound:
            return False
        if not nc.critical or not nc.value.permitted_subtrees:
            return False
        permitted_dns = {
            sub.value.lower()
            for sub in nc.value.permitted_subtrees
            if isinstance(sub, x509.DNSName)
        }
        return set(self._permitted_hosts).issubset(permitted_dns)

    def _purge_legacy_ca_key_files(self) -> None:
        """清除任何旧版本残留的磁盘 CA 私钥文件（含明文 .key 与旧版 .key.dpapi）。"""
        for path in (self.ca_key_path, self.ca_key_dpapi_path):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    def ensure_ca(self) -> tuple[x509.Certificate, rsa.RSAPrivateKey, str]:
        """在内存中生成或复用当前会话的 4 小时短期 CA（私钥永不写盘，仅写出公钥 .cer 供注册）。"""
        self.ca_dir.mkdir(parents=True, exist_ok=True)
        self._purge_legacy_ca_key_files()

        now = datetime.datetime.now(datetime.UTC)
        if self._ephemeral_ca is not None:
            cert, key_obj, thumb = self._ephemeral_ca
            if cert.not_valid_after_utc > now and self._cert_matches_name_constraints(cert):
                if not self.ca_cer_path.is_file():
                    self.ca_cer_path.write_bytes(cert.public_bytes(serialization.Encoding.DER))
                return cert, key_obj, thumb

        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
        permitted_subtrees = [x509.DNSName(h) for h in self._permitted_hosts]
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=CA_VALIDITY_HOURS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.NameConstraints(permitted_subtrees=permitted_subtrees, excluded_subtrees=None),
                critical=True,
            )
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
        thumb = hashlib.sha1(der).hexdigest()  # noqa: S324
        self._ephemeral_ca = (ca_cert, ca_key, thumb)
        return ca_cert, ca_key, thumb

    def build_leaf_cert_files(self, hostname: str) -> tuple[Path, Path]:
        """为白名单内的目标主机签发 2 小时短期叶子证书（SAN 锁定单域名，载入内存后立即销毁）。"""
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
            .not_valid_after(now + datetime.timedelta(hours=LEAF_VALIDITY_HOURS))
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

    def cleanup_leaf_files(self) -> None:
        """清除所有会话期临时叶子证书与私钥，最小化落盘暴露面。"""
        if not self.ca_dir.is_dir():
            return
        for child in self.ca_dir.glob("leaf_*"):
            if child.is_file():
                with contextlib.suppress(OSError):
                    child.unlink(missing_ok=True)

    def discard_ephemeral_ca(self) -> None:
        """立即销毁内存中的临时 CA 私钥并清理本地 CA 公钥与任何旧版残留私钥文件。"""
        self._ephemeral_ca = None
        self.cleanup_leaf_files()
        self._purge_legacy_ca_key_files()
        for path in (self.ca_cer_path, self.ca_pem_path):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    @staticmethod
    def _certutil_exe() -> str:
        # A3：通过 kernel32.GetSystemDirectoryW 定位可信 System32\certutil.exe，不信任 %SystemRoot%
        return str(get_windows_system32_dir() / "certutil.exe")

    def has_any_installed_ca_current_user(self) -> bool:
        """静默探测当前用户根证书库是否存在本工具的代理 CA（零弹窗）。"""
        if sys.platform != "win32":
            return False
        proc = subprocess.run(  # noqa: S603
            [self._certutil_exe(), "-user", "-verifystore", "Root", CA_COMMON_NAME],
            capture_output=True,
            check=False,
            timeout=15,
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode == 0

    def is_ca_trusted_current_user(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._ephemeral_ca is not None:
            thumb = self._ephemeral_ca[2]
        elif self.ca_cer_path.is_file():
            thumb = hashlib.sha1(self.ca_cer_path.read_bytes()).hexdigest()  # noqa: S324
        else:
            return False
        proc = subprocess.run(  # noqa: S603
            [self._certutil_exe(), "-user", "-verifystore", "Root", thumb],
            capture_output=True,
            check=False,
            timeout=15,
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode == 0

    def install_ca_current_user(self) -> None:
        """向当前用户受信任根证书颁发机构注册本会话临时 CA（无需管理员权限，会弹出系统确认框）。"""
        if sys.platform != "win32":
            return
        self.ensure_ca()
        if self.is_ca_trusted_current_user():
            return
        proc = subprocess.run(  # noqa: S603
            [self._certutil_exe(), "-user", "-addstore", "Root", str(self.ca_cer_path)],
            capture_output=True,
            check=False,
            timeout=60,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            raise ProxyCollectorError(
                "未完成本机代理证书信任（若取消了 Windows 安全确认弹窗，请重新开启并点击「是」）。"
            )

    def uninstall_ca_current_user(self, *, remove_files: bool = True) -> bool:
        """从当前用户根库卸载全部同名本机代理 CA，并清除本地证书/私钥（保留 proxy_backup）。"""
        removed = False
        if sys.platform == "win32" and self.has_any_installed_ca_current_user():
            certutil = self._certutil_exe()
            proc_cn = subprocess.run(  # noqa: S603
                [certutil, "-user", "-delstore", "Root", CA_COMMON_NAME],
                capture_output=True,
                check=False,
                timeout=30,
                creationflags=_CREATE_NO_WINDOW,
            )
            removed = proc_cn.returncode == 0

        if remove_files:
            self.discard_ephemeral_ca()
        else:
            self._ephemeral_ca = None
        return removed


# ---------------------------------------------------------------------------
# Selective Localhost HTTPS Proxy Session
# ---------------------------------------------------------------------------
def _parse_connect_host_port(target: str) -> tuple[str, int] | None:
    """安全解析 CONNECT 目标（兼容 IPv4、域名与 IPv6 字面量如 [::1]:443）。"""
    cleaned = target.strip()
    if not cleaned:
        return None
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket <= 1:
            return None
        host = cleaned[1:end_bracket]
        rest = cleaned[end_bracket + 1 :]
        if rest and not rest.startswith(":"):
            return None
        port_s = rest[1:] if rest.startswith(":") else "443"
    else:
        host, sep, port_s = cleaned.rpartition(":")
        if not sep:
            host, port_s = cleaned, "443"
    if not host or any(ch.isspace() for ch in host):
        return None
    try:
        port = int(port_s)
    except ValueError:
        return None
    if not (1 <= port <= 65_535):
        return None
    return host, port


def _safe_decompress_body(
    body: bytes,
    encoding: str,
    *,
    max_bytes: int = MAX_PROXY_DECOMPRESSED_BYTES,
) -> bytes:
    """有界解压 gzip / deflate 响应体，杜绝百 KB 级压缩炸弹导致 OOM。"""
    enc = encoding.strip().lower()
    if enc not in ("gzip", "deflate"):
        return body
    wbits = (16 + zlib.MAX_WBITS) if enc == "gzip" else zlib.MAX_WBITS
    try:
        decomp = zlib.decompressobj(wbits)
        out = decomp.decompress(body, max_bytes + 1)
        if len(out) > max_bytes or decomp.unconsumed_tail:
            logger.warning("已拦截疑似 gzip/deflate 解压炸弹（超出 %d 字节上限）。", max_bytes)
            return b""
        tail = decomp.flush(max_bytes - len(out) + 1)
        if len(out) + len(tail) > max_bytes:
            return b""
        return out + tail
    except (zlib.error, OSError, EOFError):
        return body


def _read_http_message(
    sock: socket.socket,
    *,
    is_response: bool = False,
    request_method: str = "",
    max_body_bytes: int = MAX_PROXY_HTTP_BODY_BYTES,
) -> tuple[bytes, dict[str, str], bytes] | None:
    """带完整字节上限、分块边界与 HEAD/204/304/EOF 处理的安全 HTTP/1.1 报文读取器。"""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(8192)
        if not chunk:
            return None
        buf += chunk
        if len(buf) > MAX_PROXY_HTTP_HEADER_BYTES:
            return None
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    if not lines:
        return None

    headers: dict[str, str] = {}
    content_lengths: list[int] = []
    for line in lines[1:]:
        if b":" not in line:
            continue
        k, v = line.split(b":", 1)
        key_low = k.decode("latin1").strip().lower()
        val_str = v.decode("latin1").strip()
        if key_low == "content-length":
            try:
                parsed_cl = int(val_str)
            except ValueError:
                return None
            if parsed_cl < 0 or parsed_cl > max_body_bytes:
                return None
            content_lengths.append(parsed_cl)
        headers[key_low] = val_str

    # 拒绝多个冲突 Content-Length（防 HTTP 走私）
    if len(set(content_lengths)) > 1:
        return None

    # 对 HEAD 或 1xx / 204 / 304 响应无正文，直接返回避免挂死
    if is_response:
        first_parts = lines[0].decode("latin1", "ignore").split(" ")
        try:
            status_num = int(first_parts[1]) if len(first_parts) >= 2 else 200
        except ValueError:
            status_num = 200
        if (
            request_method.upper() == "HEAD"
            or (100 <= status_num < 200)
            or status_num in (204, 304)
        ):
            return head, headers, b""

    body = rest
    if "transfer-encoding" in headers and "chunked" in headers["transfer-encoding"].lower():
        raw_chunked = body
        decoded = bytearray()
        while True:
            while b"\r\n" not in raw_chunked:
                if len(raw_chunked) > 4096:
                    return None
                c = sock.recv(8192)
                if not c:
                    return None
                raw_chunked += c
            sz_line, raw_chunked = raw_chunked.split(b"\r\n", 1)
            sz_token = sz_line.split(b";", 1)[0].strip()
            if not sz_token or len(sz_token) > 16:
                return None
            try:
                sz = int(sz_token, 16)
            except ValueError:
                return None
            if sz < 0 or len(decoded) + sz > max_body_bytes:
                return None
            if sz == 0:
                while b"\r\n" not in raw_chunked:
                    if len(raw_chunked) > 16_384:
                        return None
                    c = sock.recv(4096)
                    if not c:
                        break
                    raw_chunked += c
                break
            while len(raw_chunked) < sz + 2:
                c = sock.recv(min(16_384, sz + 2 - len(raw_chunked)))
                if not c:
                    return None
                raw_chunked += c
            decoded.extend(raw_chunked[:sz])
            raw_chunked = raw_chunked[sz + 2 :]
        body = bytes(decoded)
    elif content_lengths:
        cl = content_lengths[0]
        if len(body) > cl:
            body = body[:cl]
        else:
            chunks = [body]
            total = len(body)
            while total < cl:
                c = sock.recv(min(16_384, cl - total))
                if not c:
                    break
                chunks.append(c)
                total += len(c)
            body = b"".join(chunks)[:cl]
    elif is_response:
        # Close-delimited HTTP/1.1 响应：读至上游 EOF（带硬字节上限防 OOM）
        chunks = [body]
        total = len(body)
        if total > max_body_bytes:
            return None
        while True:
            c = sock.recv(16_384)
            if not c:
                break
            total += len(c)
            if total > max_body_bytes:
                return None
            chunks.append(c)
        body = b"".join(chunks)
    return head, headers, body


def _blind_tcp_tunnel(
    a: socket.socket,
    b: socket.socket,
    *,
    stop_event: threading.Event | None = None,
    idle_timeout_s: float = _PROXY_TUNNEL_IDLE_TIMEOUT_S,
) -> None:
    """双向 TCP 盲透传：支持 TCP 半关闭（SHUT_WR）与合理空闲超时，及时响应停止事件。"""
    open_readers: list[socket.socket] = [a, b]
    last_activity = time.monotonic()
    try:
        while open_readers:
            if stop_event is not None and stop_event.is_set():
                break
            if (time.monotonic() - last_activity) > idle_timeout_s:
                break
            ready, _, _ = select.select(open_readers, [], [], 1.0)
            if not ready:
                continue
            last_activity = time.monotonic()
            for sock in ready:
                peer = b if sock is a else a
                data = sock.recv(16_384)
                if not data:
                    open_readers.remove(sock)
                    with contextlib.suppress(OSError):
                        peer.shutdown(socket.SHUT_WR)
                    continue
                peer.sendall(data)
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
        auto_uninstall_ca_on_stop: bool | None = None,
        enforce_same_user_peer: bool = True,
    ) -> None:
        self._data_dir = data_dir
        self._api_profile = api_profile
        self._items_config = items_config
        self._on_snapshot = on_snapshot
        self._configure_system_proxy = configure_system_proxy
        self._auto_uninstall_ca_on_stop = (
            configure_system_proxy
            if auto_uninstall_ca_on_stop is None
            else auto_uninstall_ca_on_stop
        )
        self._enforce_same_user_peer = enforce_same_user_peer
        self._owner_user_sid: str | None = None

        self._allowed_hosts: frozenset[str] = frozenset(
            h.lower() for h in api_profile.allowed_hosts if h.strip()
        )
        self._ca_manager = ProxyCAManager(data_dir, permitted_hosts=sorted(self._allowed_hosts))
        self._proxy_guard = SystemProxyGuard(data_dir)
        self._client_semaphore = threading.BoundedSemaphore(MAX_PROXY_CONCURRENT_CLIENTS)
        self._atexit_registered = False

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
        self._seen_token_hashes: set[str] = set()
        self._total_fetch_tasks: int = 0
        self._last_role_id: str = ""
        self._last_server_tz: str = "Etc/GMT-8"
        self._status_message: str = "代理未启动"

        # 脱敏诊断计数器（便于 0 记录时秒级定位原因，严禁记录凭据或明文 UID）
        self._diag_total_connections: int = 0
        self._diag_rejected_peers: int = 0
        self._diag_allowlisted_connects: int = 0
        self._diag_tls_errors: int = 0
        self._diag_allowlisted_requests: int = 0
        self._diag_redirect_hits: int = 0
        self._diag_bearer_hits: int = 0
        self._diag_fetch_errors: int = 0
        self._diag_last_error: str = ""

    def get_diagnostics(self) -> ProxySessionDiagnostics:
        """返回本次会话的脱敏诊断快照（仅含计数与脱敏错误摘要）。"""
        with self._lock:
            return ProxySessionDiagnostics(
                total_connections=self._diag_total_connections,
                rejected_peer_count=self._diag_rejected_peers,
                allowlisted_connects=self._diag_allowlisted_connects,
                tls_handshake_errors=self._diag_tls_errors,
                allowlisted_requests=self._diag_allowlisted_requests,
                redirect_hits=self._diag_redirect_hits,
                bearer_hits=self._diag_bearer_hits,
                fetch_errors=self._diag_fetch_errors,
                last_error=self._diag_last_error,
            )

    @property
    def listening_port(self) -> int:
        return self._listening_port

    def start(self) -> int:
        if not self._allowed_hosts:
            raise ProxyCollectorError("api_profile.json 未配置任何官方白名单域名。")

        if self._enforce_same_user_peer and sys.platform == "win32":
            self._owner_user_sid = get_current_user_sid_string() or _lookup_pid_user_sid_win32(
                os.getpid()
            )
            if not self._owner_user_sid:
                raise ProxyCollectorError(
                    "无法读取当前 Windows 用户安全标识（SID），已拒绝启动非隔离本机代理。"
                )

        if self._configure_system_proxy and sys.platform == "win32":
            self._ca_manager.install_ca_current_user()

        self._ssl_contexts.clear()
        try:
            for host in sorted(self._allowed_hosts):
                leaf_pem, leaf_key = self._ca_manager.build_leaf_cert_files(host)
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(certfile=str(leaf_pem), keyfile=str(leaf_key))
                self._ssl_contexts[host] = ctx
        finally:
            # A1：叶子证书载入 OpenSSL 内存后立即销毁磁盘临时文件，实现会话期间私钥零落盘
            self._ca_manager.cleanup_leaf_files()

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
            self._atexit_registered = True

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
            if self._atexit_registered:
                atexit.unregister(self._proxy_guard.restore)
                self._atexit_registered = False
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

        # A1：会话结束即刻清空内存 TLS 上下文、销毁临时 CA 私钥并自动从用户根库卸载临时 CA
        self._ssl_contexts.clear()
        if self._auto_uninstall_ca_on_stop and sys.platform == "win32":
            with contextlib.suppress(Exception):
                self._ca_manager.uninstall_ca_current_user(remove_files=True)
        else:
            self._ca_manager.discard_ephemeral_ca()

        with self._lock:
            return list(self._batches.values())

    def cancel_pending_fetches(self) -> None:
        """立即中断所有正在进行中的后台分页拉取（供窗口退出时快速安全释放线程）。"""
        self._fetch_cancel_event.set()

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
                client_sock, peer_addr = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            peer_ip, peer_port = str(peer_addr[0]), int(peer_addr[1])
            with self._lock:
                self._diag_total_connections += 1
            if not self._client_semaphore.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    client_sock.close()
                continue
            threading.Thread(
                target=self._handle_client,
                args=(client_sock, peer_ip, peer_port),
                daemon=True,
            ).start()

    def _handle_client(
        self,
        client_sock: socket.socket,
        peer_ip: str = "127.0.0.1",
        peer_port: int = 0,
    ) -> None:
        client_sock.settimeout(12.0)
        try:
            if (
                self._enforce_same_user_peer
                and peer_port > 0
                and not _verify_same_user_loopback_peer(
                    peer_ip, peer_port, self._listening_port, self._owner_user_sid
                )
            ):
                with self._lock:
                    self._diag_rejected_peers += 1
                logger.warning("已拒绝非同用户回环代理连接：%s:%d", peer_ip, peer_port)
                return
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
                parsed_hp = _parse_connect_host_port(target)
                if parsed_hp is None:
                    return
                host, port = parsed_hp
                host_lower = host.lower()
                if host_lower in ("127.0.0.1", "localhost", "::1") and port == self._listening_port:
                    return
                if host_lower in self._allowed_hosts and port == 443:
                    self._handle_allowlisted_mitm(client_sock, host_lower)
                    return
                up = _open_upstream_tcp(
                    host, port, upstream_proxy=self._upstream_proxy, timeout=10.0
                )
                try:
                    client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    _blind_tcp_tunnel(client_sock, up, stop_event=self._stop_event)
                finally:
                    up.close()
            else:
                try:
                    sp = urlsplit(target)
                    host = (sp.hostname or "").strip()
                    port = int(sp.port) if sp.port is not None else 80
                except ValueError:
                    return
                if not host or not (1 <= port <= 65535):
                    return
                if (
                    host.lower() in ("127.0.0.1", "localhost", "::1")
                    and port == self._listening_port
                ):
                    return
                up = _open_upstream_tcp(
                    host, port, upstream_proxy=self._upstream_proxy, timeout=10.0
                )
                try:
                    up.sendall(buf)
                    _blind_tcp_tunnel(client_sock, up, stop_event=self._stop_event)
                finally:
                    up.close()
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError):
                client_sock.close()
            self._client_semaphore.release()

    def _handle_allowlisted_mitm(self, client_sock: socket.socket, host: str) -> None:
        ssl_ctx = self._ssl_contexts.get(host)
        if ssl_ctx is None:
            return
        with self._lock:
            self._diag_allowlisted_connects += 1
        client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        try:
            tls_client = ssl_ctx.wrap_socket(client_sock, server_side=True)
        except ssl.SSLError as exc:
            with self._lock:
                self._diag_tls_errors += 1
                err_cnt = self._diag_tls_errors
            logger.warning("官方白名单域名 %s 本地证书握手失败：%s", host, exc)
            if err_cnt <= 2:
                self._emit_snapshot(
                    "检测到官方抽卡连接证书握手失败（请确认 Windows 证书确认框点了「是」，"
                    "并在游戏内关闭抽卡历史后重新点开）"
                )
            return

        tls_client.settimeout(15.0)
        try:
            while not self._stop_event.is_set():
                req = _read_http_message(tls_client, is_response=False)
                if req is None:
                    break
                req_head, req_hdrs, req_body = req
                with self._lock:
                    self._diag_allowlisted_requests += 1
                first_line = req_head.split(b"\r\n", 1)[0].decode("latin1", "ignore")
                parts = first_line.split(" ")
                req_method = parts[0].upper() if parts else "GET"
                target_path = parts[1] if len(parts) >= 2 else "/"
                sp = urlsplit(target_path)

                raw_up = _open_upstream_tcp(
                    host, 443, upstream_proxy=self._upstream_proxy, timeout=15.0
                )
                tls_up: ssl.SSLSocket | None = None
                try:
                    tls_up = self._client_ssl_ctx.wrap_socket(raw_up, server_hostname=host)
                    tls_up.settimeout(15.0)
                    out_lines = [req_head.split(b"\r\n", 1)[0]]
                    for line in req_head.split(b"\r\n")[1:]:
                        low = line.lower()
                        if low.startswith(
                            (
                                b"proxy-connection:",
                                b"connection:",
                                b"accept-encoding:",
                                b"transfer-encoding:",
                                b"content-length:",
                            )
                        ):
                            continue
                        out_lines.append(line)
                    if req_body or req_method in ("POST", "PUT", "PATCH"):
                        out_lines.append(f"Content-Length: {len(req_body)}".encode("ascii"))
                    out_lines.append(b"Accept-Encoding: gzip, identity")
                    out_lines.append(b"Connection: close")
                    tls_up.sendall(b"\r\n".join(out_lines) + b"\r\n\r\n" + req_body)
                    resp = _read_http_message(
                        tls_up,
                        is_response=True,
                        request_method=req_method,
                    )
                finally:
                    if tls_up is not None:
                        with contextlib.suppress(OSError):
                            tls_up.close()
                    else:
                        with contextlib.suppress(OSError):
                            raw_up.close()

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

                # 旁路识别：同时兼容 /gacha/redirect HTML 注入与 /gacha/get_list Bearer 请求头
                path_low = sp.path.lower()
                if "/gacha/redirect" in path_low:
                    self._inspect_redirect_response(host, sp.query, resp_hdrs, resp_body)
                elif "/gacha/get_list" in path_low:
                    self._inspect_get_list_exchange(host, sp.path, req_hdrs, resp_hdrs, resp_body)
        except (OSError, ssl.SSLError):
            pass
        finally:
            with contextlib.suppress(OSError):
                tls_client.close()

    def _schedule_fetch_task(
        self,
        *,
        host: str,
        list_path: str,
        access_token: str,
        role_id: str,
        region: RegionType,
        server_tag: str,
        server_tz: str,
        pool_id: str,
    ) -> bool:
        """按 Token SHA-256 去重并在任务上限内调度后台全分页拉取线程。"""
        token_digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        worker = threading.Thread(
            target=self._fetch_pool_in_background,
            args=(host, list_path, access_token, role_id, region, server_tag, server_tz, pool_id),
            daemon=True,
        )
        with self._lock:
            if role_id:
                self._last_role_id = role_id
            if server_tz:
                self._last_server_tz = server_tz
            self._diag_bearer_hits += 1
            # A3：去重相同 Token、清理已结束线程对象并强制单会话任务数上限，防止内存与线程无限增长
            self._fetch_threads = [t for t in self._fetch_threads if t.is_alive()]
            if token_digest in self._seen_token_hashes:
                return False
            if self._total_fetch_tasks >= MAX_PROXY_SESSION_FETCH_TASKS:
                logger.warning(
                    "单次代理会话捕获任务数已达安全上限（%d），跳过额外拉取。",
                    MAX_PROXY_SESSION_FETCH_TASKS,
                )
                return False
            self._seen_token_hashes.add(token_digest)
            self._total_fetch_tasks += 1
            self._fetch_threads.append(worker)
        worker.start()
        return True

    def _inspect_redirect_response(
        self,
        host: str,
        raw_query: str,
        resp_hdrs: dict[str, str],
        resp_body: bytes,
    ) -> None:
        with self._lock:
            self._diag_redirect_hits += 1
        ce = resp_hdrs.get("content-encoding", "").lower()
        plain = _safe_decompress_body(resp_body, ce)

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

        self._schedule_fetch_task(
            host=host,
            list_path=list_path,
            access_token=access_token,
            role_id=role_id,
            region=region,
            server_tag=server_tag,
            server_tz=server_tz,
            pool_id=pool_id,
        )

    def _inspect_get_list_exchange(
        self,
        host: str,
        list_path: str,
        req_hdrs: dict[str, str],
        resp_hdrs: dict[str, str],
        resp_body: bytes,
    ) -> None:
        """兜底旁路 /gacha/get_list 的 Authorization: Bearer 凭据（兼容弹窗内翻页/切池）。"""
        auth_val = req_hdrs.get("authorization", "").strip()
        if not auth_val.lower().startswith("bearer "):
            return
        access_token = auth_val[7:].strip()
        if not access_token:
            return

        referer = req_hdrs.get("referer", "").strip()
        ref_qs = parse_qs(urlsplit(referer).query) if referer else {}
        with self._lock:
            fallback_role = self._last_role_id
            fallback_tz = self._last_server_tz
        role_id = (ref_qs.get("role_id") or ref_qs.get("user_id") or [fallback_role])[0].strip()
        raw_region = (ref_qs.get("region") or [""])[0].strip().lower()
        region, server_tag = resolve_region_and_server_tag(raw_region, host)
        pool_id = (ref_qs.get("pool_id") or [""])[0].strip()
        if "timeoffset" in ref_qs:
            try:
                server_tz = timeoffset_seconds_to_iana_tz(int(ref_qs["timeoffset"][0]))
            except (ValueError, IndexError):
                server_tz = fallback_tz
        else:
            server_tz = fallback_tz

        # 若 Referer 缺少 pool_id，尝试从首包响应 JSON 中读取 pool_type_name 反推兜底 pool_id
        if not pool_id and resp_body:
            ce = resp_hdrs.get("content-encoding", "").lower()
            plain = _safe_decompress_body(resp_body, ce)
            with contextlib.suppress(UnicodeDecodeError, json.JSONDecodeError, TypeError):
                doc = json.loads(plain.decode("utf-8", errors="ignore"))
                if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
                    logs = doc["data"].get("log_data")
                    if isinstance(logs, list) and logs and isinstance(logs[0], dict):
                        pname = str(logs[0].get("pool_type_name") or "").strip()
                        if pname:
                            pt = resolve_pool_type(pname, None)
                            rev_map = {v: k for k, v in _POOL_ID_FALLBACK.items()}
                            pool_id = rev_map.get(pt, "")

        self._schedule_fetch_task(
            host=host,
            list_path=list_path or "/server/index.php/gacha/get_list",
            access_token=access_token,
            role_id=role_id,
            region=region,
            server_tag=server_tag,
            server_tz=server_tz,
            pool_id=pool_id,
        )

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
                # 严禁在拉取被取消后继续解析提交半截分页数据
                if self._fetch_cancel_event.is_set():
                    return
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
                    if existing is not None:
                        if batch.records or not existing.records:
                            self._batches[batch_key] = batch
                    elif len(self._batches) < MAX_PROXY_CAPTURED_BATCHES:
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
            with self._lock:
                self._diag_fetch_errors += 1
                self._diag_last_error = safe_err
            logger.warning("代理后台拉取卡池 %s 失败：%s", pool_id, safe_err)
            self._emit_snapshot(f"{srv_prefix}拉取「{pool_label}」失败：{safe_err}")
