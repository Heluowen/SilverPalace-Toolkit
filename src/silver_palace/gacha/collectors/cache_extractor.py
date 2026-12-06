"""本地日志 / WebView 缓存防锁只读拷贝与授权 URL 提取器（默认关闭，P0-02）。"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from silver_palace.config_loader import ApiProfileConfig
from silver_palace.models.schema import redact_sensitive_text
from silver_palace.paths import (
    PathSecurityError,
    ensure_within_root,
    is_link_or_junction,
    reject_unsafe_path,
)

logger = logging.getLogger(__name__)

# 常见 UE5 / Chromium Embedded (CEF / WebView2) 抽卡页面缓存与日志文件名特征
DEFAULT_CACHE_FILENAMES: tuple[str, ...] = ("data_2", "data_3", "data_1")
DEFAULT_CACHE_SUBDIRS: tuple[str, ...] = (
    "webCaches",
    "WebCache",
    "Cache_Data",
    "Cache",
    "Saved/Logs",
    "Logs",
)
MAX_DISCOVERY_DEPTH: int = 6
MAX_DISCOVERY_FILES: int = 32


@dataclass(frozen=True, slots=True)
class DiscoveredCacheFile:
    """本地离线探测到的候选缓存/日志文件元数据（不含任何内容或凭据）。"""

    path: Path
    relative_label: str
    size_bytes: int
    mtime: float


class CollectorDisabledError(RuntimeError):
    """采集配置处于默认关闭态（api_profile.enabled=False）时抛出。"""


class UrlSecurityError(ValueError):
    """URL 违反 HTTPS、域名白名单、端口限制或包含非法结构时抛出。"""


class CacheExtractionError(RuntimeError):
    """缓存目录不可达、文件拷贝失败或未提取到合法授权 URL 时抛出。"""


@dataclass(frozen=True, slots=True)
class CacheExtractionResult:
    """缓存提取结果：auth_url 仅驻留内存使用，严禁落盘或打印日志。"""

    auth_url: str
    redacted_url: str
    source_label: str


def validate_authorized_url(url: str, api_profile: ApiProfileConfig) -> str:
    """校验授权或重定向 URL 的硬安全边界（强制 HTTPS、精确域名白名单、标准端口、无 userinfo）。"""
    cleaned = url.strip()
    if not cleaned:
        raise UrlSecurityError("URL 不能为空。")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", " ")):
        raise UrlSecurityError("URL 包含非法控制字符或空白字符。")

    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if api_profile.require_https and scheme != "https":
        raise UrlSecurityError(f"安全红线拦截：仅允许 HTTPS 协议，拒绝 '{scheme or 'empty'}'。")

    if parsed.username is not None or parsed.password is not None:
        raise UrlSecurityError("安全红线拦截：URL 禁止携带 userinfo 凭据段。")

    hostname = (parsed.hostname or "").lower()
    allowed = {h.lower() for h in api_profile.allowed_hosts}
    if not hostname or hostname not in allowed:
        raise UrlSecurityError(
            f"安全红线拦截：目标域名 '{hostname or '<empty>'}' 不在官方白名单中。"
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise UrlSecurityError("安全红线拦截：URL 端口格式非法。") from exc

    if port is not None and port != 443:
        raise UrlSecurityError(f"安全红线拦截：仅允许标准 HTTPS 端口 443，拒绝端口 {port}。")

    return cleaned


def _copy_readonly_bounded(src: Path, dst: Path, *, max_bytes: int) -> int:
    """分块只读拷贝受游戏可能占用的日志文件，读取上限为 max_bytes（若超出则截取尾部）。"""
    file_size = src.stat().st_size
    start_offset = max(0, file_size - max_bytes)
    copied = 0
    with src.open("rb") as src_fp, dst.open("wb") as dst_fp:
        if start_offset > 0:
            src_fp.seek(start_offset)
        while copied < max_bytes:
            chunk = src_fp.read(min(65_536, max_bytes - copied))
            if not chunk:
                break
            dst_fp.write(chunk)
            copied += len(chunk)
    return copied


_ASCII_PRINTABLE_TRANS_TABLE: bytes = bytes(b if 32 <= b <= 126 else 32 for b in range(256))
_HTTPS_TOKEN_RE = re.compile(r"https://[^\s\"'<>\\\x00-\x1f\x7f]+")
MAX_CLIPBOARD_SCAN_CHARS: int = 65_536


def extract_authorized_url_from_text(
    text: str,
    api_profile: ApiProfileConfig,
) -> CacheExtractionResult | None:
    """从剪贴板或任意文本中安全识别最新一条通过白名单校验的 HTTPS 授权链接（纯只读、零落盘）。"""
    if not text or not text.strip():
        return None
    snippet = text[:MAX_CLIPBOARD_SCAN_CHARS]
    redact_keys = api_profile.url_extraction.redact_query_keys

    # 1. 优先用配置的 url_pattern 反向匹配
    pattern = re.compile(api_profile.url_extraction.url_pattern)
    for candidate in reversed(pattern.findall(snippet)):
        cleaned = str(candidate).strip().rstrip("\"'<>);,")
        try:
            valid = validate_authorized_url(cleaned, api_profile)
        except UrlSecurityError:
            continue
        return CacheExtractionResult(
            auth_url=valid,
            redacted_url=redact_sensitive_text(valid, extra_keys=redact_keys),
            source_label="clipboard",
        )

    # 2. 兜底匹配常规 HTTPS 链接并严格执行 HTTPS + 官方白名单校验（兼容 SPA #/record?... 链接）
    for candidate in reversed(_HTTPS_TOKEN_RE.findall(snippet)):
        cleaned = str(candidate).strip().rstrip("\"'<>);,")
        try:
            valid = validate_authorized_url(cleaned, api_profile)
        except UrlSecurityError:
            continue
        return CacheExtractionResult(
            auth_url=valid,
            redacted_url=redact_sensitive_text(valid, extra_keys=redact_keys),
            source_label="clipboard",
        )
    return None


def _scan_latest_valid_url(
    raw_bytes: bytes,
    api_profile: ApiProfileConfig,
) -> str | None:
    """对二进制缓存切片执行高速 C 层转换并反向提取最新一条通过白名单校验的 HTTPS 授权 URL。"""
    pattern = re.compile(api_profile.url_extraction.url_pattern)
    # 使用 bytes.translate 一次性将非可打印 ASCII（含 NUL）转为空白，16MB 仅耗时毫秒级
    cleaned_ascii = raw_bytes.translate(_ASCII_PRINTABLE_TRANS_TABLE).decode("ascii")
    matches = pattern.findall(cleaned_ascii)
    for candidate in reversed(matches):
        url_str = str(candidate).strip().rstrip("\"'<>);")
        try:
            return validate_authorized_url(url_str, api_profile)
        except UrlSecurityError:
            continue
    return None


def discover_candidate_cache_files(
    game_root: Path,
    api_profile: ApiProfileConfig,
    *,
    include_heuristics: bool = False,
) -> list[DiscoveredCacheFile]:
    """安全发现游戏目录（或单个缓存文件）下的候选 WebView 缓存 / 日志文件（按最新修改倒序）。

    严格执行 UNC 拦截、符号链接/Junction 拦截与根目录约束；绝不读取文件内容或凭据。
    """
    try:
        safe_target = reject_unsafe_path(game_root, allow_missing=False).resolve()
    except PathSecurityError as exc:
        raise CacheExtractionError(f"目标路径不安全：{exc}") from exc

    if safe_target.is_file():
        st = safe_target.stat()
        return [
            DiscoveredCacheFile(
                path=safe_target,
                relative_label=safe_target.name,
                size_bytes=st.st_size,
                mtime=st.st_mtime,
            )
        ]

    if not safe_target.is_dir():
        raise CacheExtractionError("指定的游戏根目录不存在或既不是目录也不是文件。")

    redact_keys = api_profile.url_extraction.redact_query_keys
    seen: set[Path] = set()
    found: list[DiscoveredCacheFile] = []

    def _add_file(file_path: Path, label: str) -> None:
        resolved = file_path.resolve()
        if resolved in seen or not resolved.is_file():
            return
        seen.add(resolved)
        try:
            st = resolved.stat()
        except OSError:
            return
        if st.st_size <= 0:
            return
        found.append(
            DiscoveredCacheFile(
                path=resolved,
                relative_label=label,
                size_bytes=st.st_size,
                mtime=st.st_mtime,
            )
        )

    # 1. 优先采信 api_profile.json 中显式声明的缓存与日志相对路径
    candidate_rels = [
        *api_profile.cache_discovery.log_relative_paths,
        *api_profile.cache_discovery.webview_cache_relative_paths,
    ]
    for rel_path in candidate_rels:
        try:
            src_file = ensure_within_root(safe_target, rel_path)
        except PathSecurityError as exc:
            logger.warning(
                "跳过不安全缓存路径配置：%s", redact_sensitive_text(str(exc), redact_keys)
            )
            continue
        if src_file.is_file():
            _add_file(src_file, rel_path)

    # 2. 可选受限启发式扫描常见 Chromium/WebView2 缓存 (data_2/data_3) 与 UE5 日志 (.log)
    if include_heuristics:
        base_depth = len(safe_target.parts)
        for cur_root, dirnames, filenames in os.walk(safe_target, followlinks=False):
            cur_path = Path(cur_root)
            depth = len(cur_path.parts) - base_depth
            if depth >= MAX_DISCOVERY_DEPTH:
                dirnames[:] = []
            else:
                dirnames[:] = [
                    d
                    for d in dirnames
                    if not d.startswith(".") and not is_link_or_junction(cur_path / d)
                ]

            for fname in filenames:
                if len(found) >= MAX_DISCOVERY_FILES:
                    break
                lower = fname.lower()
                is_cache_bin = lower in DEFAULT_CACHE_FILENAMES
                is_log_file = lower.endswith(".log") and (
                    "log" in cur_path.name.lower() or "saved" in str(cur_path).lower()
                )
                if not (is_cache_bin or is_log_file):
                    continue
                candidate = cur_path / fname
                if is_link_or_junction(candidate):
                    continue
                try:
                    safe_file = ensure_within_root(safe_target, candidate.relative_to(safe_target))
                except (PathSecurityError, ValueError):
                    continue
                rel_label = safe_file.relative_to(safe_target).as_posix()
                _add_file(safe_file, rel_label)
            if len(found) >= MAX_DISCOVERY_FILES:
                break

    found.sort(key=lambda item: item.mtime, reverse=True)
    return found


def extract_url_from_cache(
    api_profile: ApiProfileConfig,
    *,
    game_root: Path,
    temp_root: Path | None = None,
    include_heuristics: bool = False,
) -> CacheExtractionResult:
    """防文件锁只读拷贝本地日志/WebView 缓存并反向提取最新授权 URL，结束立即销毁临时副本。"""
    if not api_profile.enabled:
        raise CollectorDisabledError(
            "本地缓存提取通道默认处于关闭状态（api_profile.enabled=false），"
            "待 2026-12-14 公测实机核验合规后再通过配置启用。"
        )

    candidate_rels = [
        *api_profile.cache_discovery.log_relative_paths,
        *api_profile.cache_discovery.webview_cache_relative_paths,
    ]
    if not candidate_rels and not include_heuristics and not game_root.is_file():
        raise CacheExtractionError("api_profile.json 中未配置任何缓存或日志相对路径。")

    discovered = discover_candidate_cache_files(
        game_root, api_profile, include_heuristics=include_heuristics
    )

    if temp_root is not None:
        safe_temp_parent = reject_unsafe_path(temp_root, allow_missing=True).resolve()
        safe_temp_parent.mkdir(parents=True, exist_ok=True)
    else:
        safe_temp_parent = Path(tempfile.gettempdir())

    redact_keys = api_profile.url_extraction.redact_query_keys
    max_scan = api_profile.cache_discovery.max_scan_bytes

    for item in discovered:
        tmp_copy = safe_temp_parent / f".sp_cache_{uuid.uuid4().hex}.tmp"
        try:
            _copy_readonly_bounded(item.path, tmp_copy, max_bytes=max_scan)
            raw_data = tmp_copy.read_bytes()
        except OSError as exc:
            logger.warning(
                "读取本地缓存失败（已跳过）：%s",
                redact_sensitive_text(str(exc), redact_keys),
            )
            continue
        finally:
            # 无论成败，读取结束立即彻底删除临时副本
            tmp_copy.unlink(missing_ok=True)

        found_url = _scan_latest_valid_url(raw_data, api_profile)
        if found_url is not None:
            return CacheExtractionResult(
                auth_url=found_url,
                redacted_url=redact_sensitive_text(found_url, extra_keys=redact_keys),
                source_label=item.relative_label,
            )

    raise CacheExtractionError("未在配置的本地日志或 WebView 缓存中找到有效的官方 HTTPS 授权链接。")
