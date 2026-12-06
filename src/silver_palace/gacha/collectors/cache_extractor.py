"""本地日志 / WebView 缓存防锁只读拷贝与授权 URL 提取器（默认关闭，P0-02）。"""

from __future__ import annotations

import logging
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from silver_palace.config_loader import ApiProfileConfig
from silver_palace.models.schema import redact_sensitive_text
from silver_palace.paths import PathSecurityError, ensure_within_root, reject_unsafe_path

logger = logging.getLogger(__name__)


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


def extract_url_from_cache(
    api_profile: ApiProfileConfig,
    *,
    game_root: Path,
    temp_root: Path | None = None,
) -> CacheExtractionResult:
    """防文件锁只读拷贝本地日志/WebView 缓存并反向提取最新授权 URL，结束立即销毁临时副本。"""
    if not api_profile.enabled:
        raise CollectorDisabledError(
            "本地缓存提取通道默认处于关闭状态（api_profile.enabled=false），"
            "待 2026-12-14 公测实机核验合规后再通过配置启用。"
        )

    try:
        safe_game_root = reject_unsafe_path(game_root, allow_missing=False).resolve()
    except PathSecurityError as exc:
        raise CacheExtractionError(f"游戏根目录路径不安全：{exc}") from exc

    if not safe_game_root.is_dir():
        raise CacheExtractionError("指定的游戏根目录不存在或不是目录。")

    candidate_rels = [
        *api_profile.cache_discovery.log_relative_paths,
        *api_profile.cache_discovery.webview_cache_relative_paths,
    ]
    if not candidate_rels:
        raise CacheExtractionError("api_profile.json 中未配置任何缓存或日志相对路径。")

    if temp_root is not None:
        safe_temp_parent = reject_unsafe_path(temp_root, allow_missing=True).resolve()
        safe_temp_parent.mkdir(parents=True, exist_ok=True)
    else:
        safe_temp_parent = Path(tempfile.gettempdir())

    redact_keys = api_profile.url_extraction.redact_query_keys
    max_scan = api_profile.cache_discovery.max_scan_bytes

    for rel_path in candidate_rels:
        try:
            src_file = ensure_within_root(safe_game_root, rel_path)
        except PathSecurityError as exc:
            logger.warning(
                "跳过不安全缓存路径配置：%s", redact_sensitive_text(str(exc), redact_keys)
            )
            continue

        if not src_file.is_file():
            continue

        tmp_copy = safe_temp_parent / f".sp_cache_{uuid.uuid4().hex}.tmp"
        try:
            _copy_readonly_bounded(src_file, tmp_copy, max_bytes=max_scan)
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
                source_label=rel_path,
            )

    raise CacheExtractionError("未在配置的本地日志或 WebView 缓存中找到有效的官方 HTTPS 授权链接。")
