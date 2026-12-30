"""内置 GitHub 版本检测与安全更新程序（HTTPS 白名单 + SHA256 强制校验 + 便携/安装/Git 三模式）。"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urljoin, urlparse

import httpx

from silver_palace import APP_NAME, __version__
from silver_palace.crypto_ed25519 import ed25519_verify, verify_authenticode_win32
from silver_palace.paths import (
    AppPaths,
    PathSecurityError,
    ensure_within_root,
    get_windows_system32_dir,
    reject_unsafe_path,
)

GITHUB_REPO: Final[str] = "Heluowen/SilverPalace-Toolkit"
GITHUB_REPO_URL: Final[str] = f"https://github.com/{GITHUB_REPO}"
GITHUB_API_BASE: Final[str] = "https://api.github.com"

ALLOWED_UPDATE_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "api.github.com",
        "github.com",
        "raw.githubusercontent.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "codeload.github.com",
    }
)
REDIRECT_STATUS_CODES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECT_HOPS: Final[int] = 5
MAX_API_JSON_BYTES: Final[int] = 2 * 1024 * 1024
MAX_CHECKSUMS_BYTES: Final[int] = 256 * 1024
MAX_SIGNATURE_BYTES: Final[int] = 16 * 1024
MAX_ASSET_BYTES: Final[int] = 350 * 1024 * 1024

# R3：便携更新包流式防 ZIP 炸弹硬上限（匹配实测 180MB / ~1,050 文件的 PySide6 产物并留余量）
MAX_PORTABLE_ZIP_ENTRIES: Final[int] = 6_000
MAX_PORTABLE_SINGLE_FILE_BYTES: Final[int] = 64 * 1024 * 1024
MAX_PORTABLE_TOTAL_BYTES: Final[int] = 512 * 1024 * 1024
MAX_PORTABLE_COMPRESSION_RATIO: Final[float] = 50.0
_RATIO_CHECK_MIN_BYTES: Final[int] = 1024 * 1024

# R2：维护者离线 Ed25519 签名公钥锚点（私钥离线保管于本机及 GitHub Secret，客户端强制验签）
PINNED_RELEASE_ED25519_PUBKEY_HEX: Final[str | None] = (
    "20749f860e39fbd3e9f6130788dce1627439825956290056c1a639483766c09f"
)

_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")

ProgressFn = Callable[[int, int], None]
CancelFn = Callable[[], bool]


class UpdateError(RuntimeError):
    """更新检查、下载或应用失败通用异常。"""


class UpdateSecurityError(UpdateError):
    """触发 HTTPS/白名单域名拦截、SHA256 校验失败或压缩包路径穿越拦截时抛出。"""


class UpdateCancelledError(UpdateError):
    """用户主动取消下载任务时抛出。"""


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    """GitHub Release 附件元数据。"""

    name: str
    download_url: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class UpdateTrustPolicy:
    """更新源真实性信任策略（R2）：默认强制校验离线 Ed25519 独立签名，支持叠加 Authenticode。"""

    pinned_ed25519_public_key_hex: str | None = PINNED_RELEASE_ED25519_PUBKEY_HEX
    require_detached_signature: bool = True
    require_authenticode: bool = False


DEFAULT_TRUST_POLICY: Final[UpdateTrustPolicy] = UpdateTrustPolicy()


@dataclass(frozen=True, slots=True)
class UpdateCheckResult:
    """GitHub 最新版本检查结果（自动兼容 Release 正式版与 main 分支源码同步）。"""

    current_version: str
    latest_version: str
    has_update: bool
    update_channel: Literal["release", "git_main", "up_to_date"]
    release_url: str
    release_notes: str
    published_at: str | None
    installer_asset: ReleaseAsset | None
    portable_asset: ReleaseAsset | None
    checksums_asset: ReleaseAsset | None
    local_commit: str | None
    remote_commit: str | None
    remote_commit_message: str | None
    is_git_checkout: bool
    summary_text: str
    signature_asset: ReleaseAsset | None = None


@dataclass(frozen=True, slots=True)
class UpdateApplyResult:
    """更新同步/安装触发结果。"""

    mode: Literal["installer_launched", "portable_staged", "git_synced"]
    message: str
    requires_restart: bool
    downloaded_file: Path | None = None


def parse_semver(raw: str) -> tuple[int, int, int, int, str]:
    """解析语义化版本号，返回可比较五元组（正式版高于同号预发布版）。"""
    cleaned = raw.strip()
    match = _SEMVER_RE.match(cleaned)
    if match is None:
        raise ValueError(f"无法解析版本号：'{raw}'")
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4) or ""
    is_stable = 1 if not prerelease else 0
    return (major, minor, patch, is_stable, prerelease)


def is_newer_version(current: str, candidate: str) -> bool:
    """判断 candidate 版本是否严格高于 current 版本。"""
    try:
        return parse_semver(candidate) > parse_semver(current)
    except ValueError:
        return False


def validate_github_url(url: str) -> str:
    """强校验更新请求/下载 URL：仅允许 HTTPS、标准 443 端口、无 userinfo 且命中 GitHub 白名单。"""
    cleaned = url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00", " ")):
        raise UpdateSecurityError("更新链接为空或包含非法字符。")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise UpdateSecurityError(f"安全拦截：仅允许 HTTPS 更新链接，拒绝 '{parsed.scheme}'。")
    if parsed.username is not None or parsed.password is not None:
        raise UpdateSecurityError("安全拦截：更新链接禁止携带 userinfo 凭据。")

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_UPDATE_HOSTS:
        raise UpdateSecurityError(
            f"安全拦截：更新域名 '{host or '<empty>'}' 不在 GitHub 白名单中。"
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise UpdateSecurityError("安全拦截：更新链接端口格式非法。") from exc
    if port is not None and port != 443:
        raise UpdateSecurityError(f"安全拦截：更新链接仅允许 443 端口，拒绝端口 {port}。")
    return cleaned


def compute_file_sha256(path: Path) -> str:
    """流式计算本地文件 SHA-256 十六进制摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def parse_sha256sums(content: str) -> dict[str, str]:
    """解析标准 SHA256SUMS.txt 文本，返回 `{filename: sha256_lower}` 映射。"""
    mapping: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if match is None:
            continue
        digest_hex = match.group(1).lower()
        filename = Path(match.group(2).strip()).name
        if filename:
            mapping[filename] = digest_hex
    return mapping


def _default_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{APP_NAME}/{__version__}",
    }


def _stream_get_bytes(
    client: httpx.Client,
    url: str,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """受限 HTTPS GET：手工逐跳校验重定向白名单并严格限制响应体大小。"""
    current_url = validate_github_url(url)
    hops = 0
    while True:
        with client.stream("GET", current_url, headers=headers) as resp:
            status = resp.status_code
            if status in REDIRECT_STATUS_CODES:
                hops += 1
                if hops > MAX_REDIRECT_HOPS:
                    raise UpdateSecurityError(f"更新重定向超过 {MAX_REDIRECT_HOPS} 跳，已拦截。")
                loc = resp.headers.get("location")
                if not loc:
                    raise UpdateSecurityError("重定向缺少 Location 响应头。")
                current_url = validate_github_url(urljoin(current_url, loc))
                continue

            buf = bytearray()
            for chunk in resp.iter_bytes(65_536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise UpdateSecurityError(f"更新响应体积超出安全上限（>{max_bytes} 字节）。")
            return status, bytes(buf)


def _stream_download_to_file(
    client: httpx.Client,
    url: str,
    dest_path: Path,
    *,
    max_bytes: int,
    on_progress: ProgressFn | None = None,
    cancel_check: CancelFn | None = None,
) -> int:
    """受限流式下载文件至磁盘，支持实时进度回调、重定向重检与用户取消。"""
    current_url = validate_github_url(url)
    hops = 0
    while True:
        with client.stream(
            "GET",
            current_url,
            headers={"User-Agent": f"{APP_NAME}/{__version__}"},
        ) as resp:
            status = resp.status_code
            if status in REDIRECT_STATUS_CODES:
                hops += 1
                if hops > MAX_REDIRECT_HOPS:
                    raise UpdateSecurityError(f"下载重定向超过 {MAX_REDIRECT_HOPS} 跳，已拦截。")
                loc = resp.headers.get("location")
                if not loc:
                    raise UpdateSecurityError("下载重定向缺少 Location 响应头。")
                current_url = validate_github_url(urljoin(current_url, loc))
                continue

            if status != 200:
                raise UpdateError(f"下载更新包失败（HTTP {status}）。")

            raw_len = resp.headers.get("content-length")
            total_bytes = int(raw_len) if raw_len and raw_len.isdigit() else 0
            if total_bytes > max_bytes:
                raise UpdateSecurityError(f"更新包体积超出安全上限（>{max_bytes} 字节）。")

            downloaded = 0
            with dest_path.open("wb") as fp:
                for chunk in resp.iter_bytes(65_536):
                    if cancel_check is not None and cancel_check():
                        raise UpdateCancelledError("已取消下载更新包。")
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise UpdateSecurityError(f"下载体积超出安全上限（>{max_bytes} 字节）。")
                    fp.write(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, total_bytes)
            return downloaded


def _read_local_git_head(project_root: Path | None) -> tuple[bool, str | None]:
    """检测当前工作目录是否为本地 Git 源码仓库并读取当前 HEAD 提交哈希。"""
    if project_root is None or not (project_root / ".git").exists():
        return False, None
    git_bin = shutil.which("git")
    if not git_bin:
        return True, None
    try:
        proc = subprocess.run(  # noqa: S603
            [git_bin, "rev-parse", "HEAD"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError:
        return True, None
    if proc.returncode != 0:
        return True, None
    sha = proc.stdout.strip()
    return True, sha if len(sha) >= 7 else None


def _read_remote_git_main_sha(project_root: Path | None) -> str | None:
    """在本地 Git 仓库下通过 `git ls-remote` 直查远端 main 提交（不消耗 GitHub API 限额）。"""
    if project_root is None or not (project_root / ".git").exists():
        return None
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    try:
        proc = subprocess.run(  # noqa: S603
            [git_bin, "ls-remote", "origin", "refs/heads/main"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    sha = proc.stdout.strip().split()[0]
    return sha if len(sha) >= 7 else None


def _probe_release_via_web_redirect(
    client: httpx.Client,
    repo: str,
) -> tuple[str, str, ReleaseAsset, ReleaseAsset, ReleaseAsset, ReleaseAsset] | None:
    """api.github.com 限流时，改用 github.com/releases/latest 302 跳转识别最新 Tag。"""
    web_latest = validate_github_url(f"https://github.com/{repo}/releases/latest")
    with client.stream(
        "GET",
        web_latest,
        headers={"User-Agent": f"{APP_NAME}/{__version__}"},
    ) as resp:
        if resp.status_code not in REDIRECT_STATUS_CODES:
            return None
        loc = resp.headers.get("location")
        if not loc:
            return None
        target = validate_github_url(urljoin(web_latest, loc))
    marker = "/releases/tag/"
    if marker not in target:
        return None
    tag = target.split(marker, 1)[1].split("?", 1)[0].strip("/")
    if not tag:
        return None
    ver_tag = tag if tag.lower().startswith("v") else f"v{tag}"
    dl_base = f"https://github.com/{repo}/releases/download/{tag}"
    installer = ReleaseAsset(
        name=f"{APP_NAME}-{ver_tag}-win64-Setup.exe",
        download_url=f"{dl_base}/{APP_NAME}-{ver_tag}-win64-Setup.exe",
        size_bytes=0,
    )
    portable = ReleaseAsset(
        name=f"{APP_NAME}-{ver_tag}-win64-portable.zip",
        download_url=f"{dl_base}/{APP_NAME}-{ver_tag}-win64-portable.zip",
        size_bytes=0,
    )
    checksums = ReleaseAsset(
        name="SHA256SUMS.txt",
        download_url=f"{dl_base}/SHA256SUMS.txt",
        size_bytes=0,
    )
    signature = ReleaseAsset(
        name="SHA256SUMS.txt.sig",
        download_url=f"{dl_base}/SHA256SUMS.txt.sig",
        size_bytes=0,
    )
    return tag, target, installer, portable, checksums, signature


def _parse_release_assets(
    raw_assets: Any,
) -> tuple[
    ReleaseAsset | None,
    ReleaseAsset | None,
    ReleaseAsset | None,
    ReleaseAsset | None,
]:
    installer: ReleaseAsset | None = None
    portable: ReleaseAsset | None = None
    checksums: ReleaseAsset | None = None
    signature: ReleaseAsset | None = None
    if not isinstance(raw_assets, list):
        return installer, portable, checksums, signature

    for item in raw_assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("browser_download_url") or "").strip()
        size = int(item.get("size") or 0)
        if not name or not url:
            continue
        lower = name.lower()
        asset = ReleaseAsset(name=name, download_url=url, size_bytes=size)
        if lower == "sha256sums.txt":
            checksums = asset
        elif lower in ("sha256sums.txt.sig", "sha256sums.sig"):
            signature = asset
        elif lower.endswith("-setup.exe") or lower.endswith("setup.exe"):
            installer = asset
        elif lower.endswith("-portable.zip") or lower.endswith(".zip"):
            portable = asset
    return installer, portable, checksums, signature


def check_github_updates(
    *,
    repo: str = GITHUB_REPO,
    current_version: str = __version__,
    project_root: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = 15.0,
) -> UpdateCheckResult:
    """检查 GitHub 最新 Release 与主分支提交，自动判断是否存在可同步更新。"""
    is_git_checkout, local_commit = _read_local_git_head(project_root)
    repo_url = f"https://github.com/{repo}"
    release_api = f"{GITHUB_API_BASE}/repos/{repo}/releases/latest"
    commit_api = f"{GITHUB_API_BASE}/repos/{repo}/commits/main"

    timeout = httpx.Timeout(connect=5.0, read=timeout_s, write=5.0, pool=5.0)
    headers = _default_headers()

    latest_tag = f"v{current_version}"
    release_url = repo_url
    release_notes = ""
    published_at: str | None = None
    installer_asset: ReleaseAsset | None = None
    portable_asset: ReleaseAsset | None = None
    checksums_asset: ReleaseAsset | None = None
    signature_asset: ReleaseAsset | None = None
    release_found = False

    remote_commit: str | None = None
    remote_commit_msg: str | None = None

    try:
        with httpx.Client(
            follow_redirects=False,
            timeout=timeout,
            transport=transport,
        ) as client:
            api_rate_limited = False
            status, body = _stream_get_bytes(
                client, release_api, max_bytes=MAX_API_JSON_BYTES, headers=headers
            )
            if status == 200:
                payload = json.loads(body.decode("utf-8"))
                if isinstance(payload, dict):
                    release_found = True
                    latest_tag = str(payload.get("tag_name") or latest_tag).strip()
                    release_url = str(payload.get("html_url") or repo_url).strip()
                    release_notes = str(payload.get("body") or "").strip()
                    pub = payload.get("published_at")
                    published_at = str(pub) if pub else None
                    installer_asset, portable_asset, checksums_asset, signature_asset = (
                        _parse_release_assets(payload.get("assets"))
                    )
            elif status in (403, 429):
                # api.github.com 限流时，自动切至无配额限制的 github.com/releases/latest 跳转探测
                api_rate_limited = True
                web_probe = _probe_release_via_web_redirect(client, repo)
                if web_probe is not None:
                    release_found = True
                    (
                        latest_tag,
                        release_url,
                        installer_asset,
                        portable_asset,
                        checksums_asset,
                        signature_asset,
                    ) = web_probe
            elif status not in (404,):
                raise UpdateError(f"查询 GitHub Release 失败（HTTP {status}）。")

            # 若有更新的 Release，直接返回 Release 更新通道
            if release_found and is_newer_version(current_version, latest_tag):
                summary = (
                    f"发现新版本 {latest_tag}（当前 v{current_version}），可一键下载并校验升级。"
                )
                return UpdateCheckResult(
                    current_version=current_version,
                    latest_version=latest_tag,
                    has_update=True,
                    update_channel="release",
                    release_url=release_url,
                    release_notes=release_notes,
                    published_at=published_at,
                    installer_asset=installer_asset,
                    portable_asset=portable_asset,
                    checksums_asset=checksums_asset,
                    signature_asset=signature_asset,
                    local_commit=local_commit,
                    remote_commit=None,
                    remote_commit_message=None,
                    is_git_checkout=is_git_checkout,
                    summary_text=summary,
                )

            # 无更新 Release 时，检查 GitHub main 分支最新提交（API 限流时自动回退至 git ls-remote）
            if not api_rate_limited:
                c_status, c_body = _stream_get_bytes(
                    client, commit_api, max_bytes=MAX_API_JSON_BYTES, headers=headers
                )
                if c_status == 200:
                    c_payload = json.loads(c_body.decode("utf-8"))
                    if isinstance(c_payload, dict):
                        sha_val = str(c_payload.get("sha") or "").strip()
                        remote_commit = sha_val or None
                        commit_obj = c_payload.get("commit")
                        if isinstance(commit_obj, dict):
                            raw_msg = str(commit_obj.get("message") or "").strip()
                            remote_commit_msg = raw_msg.splitlines()[0] if raw_msg else None
                            committer = commit_obj.get("committer")
                            if (
                                isinstance(committer, dict)
                                and committer.get("date")
                                and not published_at
                            ):
                                published_at = str(committer["date"])
                        if not release_found and c_payload.get("html_url"):
                            release_url = str(c_payload["html_url"])
                elif c_status in (403, 429):
                    api_rate_limited = True

            if remote_commit is None and is_git_checkout and transport is None:
                remote_commit = _read_remote_git_main_sha(project_root)

            if not release_found and remote_commit is None and api_rate_limited:
                raw_init = (
                    f"https://raw.githubusercontent.com/{repo}/main/src/silver_palace/__init__.py"
                )
                r_status, r_bytes = _stream_get_bytes(
                    client,
                    raw_init,
                    max_bytes=MAX_CHECKSUMS_BYTES,
                    headers={"User-Agent": f"{APP_NAME}/{__version__}"},
                )
                if r_status == 200:
                    ver_match = re.search(
                        r'__version__\s*=\s*["\']([^"\']+)["\']',
                        r_bytes.decode("utf-8", errors="replace"),
                    )
                    if ver_match:
                        latest_tag = f"v{ver_match.group(1)}"
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise UpdateError(f"无法连接 GitHub（请检查网络环境）：{exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"GitHub 返回数据格式异常：{exc}") from exc

    if is_git_checkout and local_commit and remote_commit and local_commit != remote_commit:
        short_local = local_commit[:7]
        short_remote = remote_commit[:7]
        summary = (
            f"检测到 GitHub 主分支有新提交（{short_local} → {short_remote}）："
            f"{remote_commit_msg or '代码更新'}，可一键同步。"
        )
        return UpdateCheckResult(
            current_version=current_version,
            latest_version=f"{latest_tag} ({short_remote})",
            has_update=True,
            update_channel="git_main",
            release_url=release_url,
            release_notes=remote_commit_msg or "",
            published_at=published_at,
            installer_asset=installer_asset,
            portable_asset=portable_asset,
            checksums_asset=checksums_asset,
            signature_asset=signature_asset,
            local_commit=local_commit,
            remote_commit=remote_commit,
            remote_commit_message=remote_commit_msg,
            is_git_checkout=is_git_checkout,
            summary_text=summary,
        )

    short_tip = f"（GitHub 最新提交 {remote_commit[:7]}）" if remote_commit else ""
    summary = f"当前已是最新版本 v{current_version}{short_tip}。"
    return UpdateCheckResult(
        current_version=current_version,
        latest_version=latest_tag,
        has_update=False,
        update_channel="up_to_date",
        release_url=release_url,
        release_notes=release_notes or (remote_commit_msg or ""),
        published_at=published_at,
        installer_asset=installer_asset,
        portable_asset=portable_asset,
        checksums_asset=checksums_asset,
        local_commit=local_commit,
        remote_commit=remote_commit,
        remote_commit_message=remote_commit_msg,
        is_git_checkout=is_git_checkout,
        summary_text=summary,
    )


def _parse_detached_ed25519_signature(raw_bytes: bytes) -> bytes:
    """解析 SHA256SUMS.txt.sig（支持 JSON 封装或纯 128 位十六进制 Ed25519 签名）。"""
    try:
        text = raw_bytes.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise UpdateSecurityError("独立签名文件编码非法。") from exc
    if not text:
        raise UpdateSecurityError("独立签名文件为空。")
    if text.startswith("{"):
        try:
            doc = json.loads(text)
            sig_hex = str(doc.get("signature") or "").strip()
        except (json.JSONDecodeError, AttributeError) as exc:
            raise UpdateSecurityError("独立签名 JSON 格式损坏。") from exc
    else:
        sig_hex = text.splitlines()[0].strip()
    try:
        sig_bytes = bytes.fromhex(sig_hex)
    except ValueError as exc:
        raise UpdateSecurityError("独立签名不是合法十六进制编码。") from exc
    if len(sig_bytes) != 64:
        raise UpdateSecurityError("独立 Ed25519 签名长度非法（必须为 64 字节）。")
    return sig_bytes


_ASSET_VERSION_RE = re.compile(r"(?:^|[-_])v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)(?:[-_.]|$)")

# 静态零插值 PowerShell 便携版原地替换脚本：全部路径与等待 PID 仅经由进程环境变量传入，
# 彻底杜绝 cmd.exe &^()%! 命令注入，严格等待主进程退出并校检 robocopy 退出码（失败自动回滚）。
_PORTABLE_SWAP_PS1_SCRIPT: Final[str] = r"""
$ErrorActionPreference = 'Stop'
$stage = $env:SP_UPDATE_STAGE
$src = $env:SP_UPDATE_SRC
$dst = $env:SP_UPDATE_DST
$exeName = $env:SP_UPDATE_EXE_NAME
$waitPidRaw = $env:SP_UPDATE_WAIT_PID
$robocopyExe = $env:SP_UPDATE_ROBOCOPY
if ([string]::IsNullOrWhiteSpace($robocopyExe)) {
    $robocopyExe = Join-Path $env:SystemRoot 'System32\robocopy.exe'
}

if (
    [string]::IsNullOrWhiteSpace($stage) -or
    [string]::IsNullOrWhiteSpace($src) -or
    [string]::IsNullOrWhiteSpace($dst) -or
    [string]::IsNullOrWhiteSpace($exeName) -or
    (-not (Test-Path -LiteralPath $robocopyExe -PathType Leaf))
) {
    exit 2
}

$waitPid = 0
if ([int]::TryParse($waitPidRaw, [ref]$waitPid) -and $waitPid -gt 0) {
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline) {
        $proc = Get-Process -Id $waitPid -ErrorAction SilentlyContinue
        if ($null -eq $proc) { break }
        Start-Sleep -Milliseconds 250
    }
    if ($null -ne (Get-Process -Id $waitPid -ErrorAction SilentlyContinue)) {
        exit 3
    }
}

$srcApp = Join-Path $src 'app'
$dstApp = Join-Path $dst 'app'
$rollbackApp = Join-Path $stage 'rollback_app'

if (-not (Test-Path -LiteralPath $srcApp -PathType Container)) {
    exit 4
}

# 替换前先热备现有 app/，若 robocopy 失败则完整回滚，避免留下新旧混杂 DLL
if (Test-Path -LiteralPath $dstApp -PathType Container) {
    & $robocopyExe $dstApp $rollbackApp /MIR /R:5 /W:1 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) {
        exit 5
    }
}

& $robocopyExe $srcApp $dstApp /MIR /R:10 /W:1 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null
if ($LASTEXITCODE -ge 8) {
    if (Test-Path -LiteralPath $rollbackApp -PathType Container) {
        $rbArgs = @($rollbackApp, $dstApp, '/MIR', '/R:5', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS')
        & $robocopyExe @rbArgs /NC /NS /NP | Out-Null
    }
    exit 6
}

$srcLauncher = Join-Path $src $exeName
$dstLauncher = Join-Path $dst $exeName
if (Test-Path -LiteralPath $srcLauncher -PathType Leaf) {
    $copied = $false
    for ($attempt = 0; $attempt -lt 5; $attempt++) {
        try {
            Copy-Item -LiteralPath $srcLauncher -Destination $dstLauncher -Force
            $copied = $true
            break
        } catch {
            Start-Sleep -Milliseconds 250
        }
    }
    if (-not $copied) {
        exit 7
    }
}

if (Test-Path -LiteralPath $dstLauncher -PathType Leaf) {
    Start-Process -FilePath $dstLauncher -WorkingDirectory $dst
}

Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
if ($PSCommandPath) {
    Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
}
""".lstrip()


_PLATFORM_ASSET_SUFFIX_RE = re.compile(
    r"(?:-(?:win64|win32|x64|arm64))?(?:-(?:Setup|portable))?$",
    re.IGNORECASE,
)


def _extract_asset_semver(filename: str) -> str | None:
    """从更新包文件名提取完整语义化版本号（保留预发布标签，剥离扩展名与平台/安装包后缀）。"""
    stem = re.sub(r"\.(?:exe|zip|msi|7z|tar\.gz)$", "", filename, flags=re.IGNORECASE)
    m = _ASSET_VERSION_RE.search(stem)
    if not m:
        return None
    raw = m.group(1)
    stripped = _PLATFORM_ASSET_SUFFIX_RE.sub("", raw).rstrip(".-")
    try:
        parse_semver(stripped)
        return stripped
    except ValueError:
        return None


def download_and_verify_release_asset(
    *,
    asset: ReleaseAsset,
    checksums_asset: ReleaseAsset | None,
    dest_dir: Path,
    signature_asset: ReleaseAsset | None = None,
    trust_policy: UpdateTrustPolicy = DEFAULT_TRUST_POLICY,
    transport: httpx.BaseTransport | None = None,
    on_progress: ProgressFn | None = None,
    cancel_check: CancelFn | None = None,
    timeout_s: float = 60.0,
    expected_version: str | None = None,
    current_version: str | None = None,
) -> Path:
    """下载 Release 附件并执行 SHA256SUMS + Ed25519 签名 + 版本防降级 + 可选 Authenticode 校验。"""
    if checksums_asset is None:
        raise UpdateSecurityError("该 Release 缺少 SHA256SUMS.txt 校验文件，已拒绝自动安装。")

    need_sig = trust_policy.require_detached_signature or (
        trust_policy.pinned_ed25519_public_key_hex is not None
    )
    if need_sig:
        if not trust_policy.pinned_ed25519_public_key_hex:
            raise UpdateSecurityError("已开启强制独立签名校验，但未配置固定 Ed25519 公钥。")
        if signature_asset is None:
            raise UpdateSecurityError(
                "安全拦截：该 Release 缺少 SHA256SUMS.txt.sig 独立签名，无法确认发布者真实性。"
            )

    safe_dest_dir = reject_unsafe_path(dest_dir, allow_missing=True).resolve()
    safe_dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(asset.name).name
    if safe_name != asset.name or not safe_name:
        raise UpdateSecurityError(f"非法的更新包文件名：'{asset.name}'")

    # 防重放降级攻击（H3）：被签名清单中的目标文件名必须携带与目标 Release 一致且严格递增的版本号
    if expected_version is not None:
        asset_ver = _extract_asset_semver(safe_name)
        if asset_ver is None:
            raise UpdateSecurityError(
                f"安全拦截：更新包文件名 '{safe_name}' 未携带可验证的版本号，"
                "已拒绝安装以防降级重放。"
            )
        if parse_semver(asset_ver) != parse_semver(expected_version):
            raise UpdateSecurityError(
                f"安全拦截：签名清单中的资产版本 v{asset_ver} 与目标发布版本 {expected_version} "
                "不一致（疑似重放旧版官方签名实施降级攻击）！"
            )
        if current_version is not None and not is_newer_version(current_version, asset_ver):
            raise UpdateSecurityError(
                f"安全拦截：目标更新包版本 v{asset_ver} 不高于当前版本 "
                f"v{current_version}，已阻止降级。"
            )

    timeout = httpx.Timeout(connect=8.0, read=timeout_s, write=8.0, pool=8.0)
    part_path = safe_dest_dir / f".{safe_name}.part"
    final_path = safe_dest_dir / safe_name

    try:
        with httpx.Client(
            follow_redirects=False,
            timeout=timeout,
            transport=transport,
        ) as client:
            c_status, c_bytes = _stream_get_bytes(
                client,
                checksums_asset.download_url,
                max_bytes=MAX_CHECKSUMS_BYTES,
                headers={"User-Agent": f"{APP_NAME}/{__version__}"},
            )
            if c_status != 200:
                raise UpdateError(f"下载 SHA256SUMS.txt 失败（HTTP {c_status}）。")

            # R2：离线 Ed25519 独立签名校验（在下载主安装包前即可验证清单真实性）
            if need_sig and signature_asset is not None:
                s_status, s_bytes = _stream_get_bytes(
                    client,
                    signature_asset.download_url,
                    max_bytes=MAX_SIGNATURE_BYTES,
                    headers={"User-Agent": f"{APP_NAME}/{__version__}"},
                )
                if s_status != 200:
                    raise UpdateSecurityError(
                        f"下载独立签名文件 SHA256SUMS.txt.sig 失败（HTTP {s_status}）。"
                    )
                sig_bytes = _parse_detached_ed25519_signature(s_bytes)
                pub_hex = trust_policy.pinned_ed25519_public_key_hex or ""
                try:
                    pub_bytes = bytes.fromhex(pub_hex.strip())
                except ValueError as exc:
                    raise UpdateSecurityError("固定 Ed25519 公钥格式非法。") from exc
                if not ed25519_verify(pub_bytes, c_bytes, sig_bytes):
                    raise UpdateSecurityError(
                        "安全拦截：SHA256SUMS.txt 独立 Ed25519 签名验证不通过，拒绝下载与安装！"
                    )

            sums = parse_sha256sums(c_bytes.decode("utf-8"))
            expected_sha = sums.get(safe_name)
            if not expected_sha:
                raise UpdateSecurityError(f"SHA256SUMS.txt 中未找到 '{safe_name}' 的校验摘要。")

            _stream_download_to_file(
                client,
                asset.download_url,
                part_path,
                max_bytes=MAX_ASSET_BYTES,
                on_progress=on_progress,
                cancel_check=cancel_check,
            )

        actual_sha = compute_file_sha256(part_path)
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise UpdateSecurityError(
                f"更新包 SHA-256 校验失败（期望 {expected_sha[:12]}…，"
                f"实际 {actual_sha[:12]}…），已销毁。"
            )

        # R2：可选 Windows 原生 Authenticode（WinVerifyTrust）可执行文件签名校验
        if trust_policy.require_authenticode and safe_name.lower().endswith(".exe"):
            auth_res = verify_authenticode_win32(part_path)
            if not auth_res.trusted:
                raise UpdateSecurityError(f"安全拦截：{auth_res.message}")

        part_path.replace(final_path)
        return final_path
    except Exception:
        part_path.unlink(missing_ok=True)
        raise


def sync_git_workspace(project_root: Path) -> UpdateApplyResult:
    """在本地 Git 仓库执行安全快进拉取（仅工作区干净时执行 `git pull --ff-only origin main`）。"""
    safe_root = reject_unsafe_path(project_root, allow_missing=False).resolve()
    if not (safe_root / ".git").exists():
        raise UpdateError("当前目录不是 Git 仓库，无法执行 Git 同步。")

    git_bin = shutil.which("git")
    if not git_bin:
        raise UpdateError("系统未安装 git 命令，无法自动同步源码。")

    status_proc = subprocess.run(  # noqa: S603
        [git_bin, "status", "--porcelain"],
        cwd=str(safe_root),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if status_proc.returncode != 0:
        raise UpdateError(f"检测 Git 工作区状态失败：{status_proc.stderr.strip()}")
    if status_proc.stdout.strip():
        raise UpdateError(
            "检测到本地存在未提交修改，为保护您的数据已跳过自动覆盖，请先清理或提交后再同步。"
        )

    pull_proc = subprocess.run(  # noqa: S603
        [git_bin, "pull", "--ff-only", "origin", "main"],
        cwd=str(safe_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if pull_proc.returncode != 0:
        raise UpdateError(
            f"Git 快进同步失败：{pull_proc.stderr.strip() or pull_proc.stdout.strip()}"
        )

    _, new_head = _read_local_git_head(safe_root)
    short_head = new_head[:7] if new_head else "main"
    return UpdateApplyResult(
        mode="git_synced",
        message=f"已同步至 GitHub 最新提交（{short_head}），重启软件即可应用全部更新。",
        requires_restart=True,
    )


def _safe_extract_zip(
    zip_path: Path,
    target_dir: Path,
    *,
    max_entries: int = MAX_PORTABLE_ZIP_ENTRIES,
    max_single_file_bytes: int = MAX_PORTABLE_SINGLE_FILE_BYTES,
    max_total_bytes: int = MAX_PORTABLE_TOTAL_BYTES,
    max_compression_ratio: float = MAX_PORTABLE_COMPRESSION_RATIO,
) -> Path:
    """安全流式解压便携更新包（R3）：先校验目标目录再清理，拦截目录穿越、符号链接与 ZIP 炸弹。"""
    try:
        safe_zip = reject_unsafe_path(zip_path, allow_missing=False).resolve()
        safe_target = reject_unsafe_path(target_dir, allow_missing=True).resolve()
    except PathSecurityError as exc:
        raise UpdateSecurityError(f"更新包或解压目标路径不安全：{exc}") from exc

    if safe_target.exists():
        shutil.rmtree(safe_target)
    safe_target.mkdir(parents=True, exist_ok=True)

    total_written = 0
    try:
        with zipfile.ZipFile(safe_zip, "r") as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise UpdateSecurityError(
                    f"更新压缩包条目数超出安全上限（{len(infos)} > {max_entries}），疑似 ZIP 炸弹。"
                )

            for info in infos:
                if info.flag_bits & 0x1:
                    raise UpdateSecurityError(f"更新压缩包包含加密条目 '{info.filename}'，已拦截。")
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise UpdateSecurityError(f"更新压缩包包含符号链接 '{info.filename}'，已拦截。")
                if info.filename.startswith(("/", "\\")) or ":" in info.filename:
                    raise UpdateSecurityError(
                        f"更新压缩包包含非法绝对路径 '{info.filename}'，已拦截。"
                    )
                try:
                    dest = ensure_within_root(safe_target, info.filename)
                except PathSecurityError as exc:
                    raise UpdateSecurityError(f"更新压缩包存在目录穿越风险：{exc}") from exc

                if info.is_dir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue

                if info.file_size > max_single_file_bytes:
                    raise UpdateSecurityError(
                        f"更新包单文件 '{info.filename}' 体积超出上限"
                        f"（>{max_single_file_bytes} 字节）。"
                    )
                if info.file_size >= _RATIO_CHECK_MIN_BYTES:
                    comp_denom = max(1, info.compress_size)
                    if (info.file_size / comp_denom) > max_compression_ratio:
                        raise UpdateSecurityError(
                            f"更新包文件 '{info.filename}' 压缩比异常"
                            f"（>{max_compression_ratio:.0f}:1），疑似 ZIP 炸弹已拦截。"
                        )

                dest.parent.mkdir(parents=True, exist_ok=True)
                file_written = 0
                comp_denom = max(1, info.compress_size)
                with zf.open(info, "r") as src_fp, dest.open("wb") as dst_fp:
                    while True:
                        chunk = src_fp.read(65_536)
                        if not chunk:
                            break
                        file_written += len(chunk)
                        total_written += len(chunk)
                        if file_written > max_single_file_bytes:
                            raise UpdateSecurityError(
                                f"流式解压拦截：单文件 '{info.filename}' "
                                f"超出上限（>{max_single_file_bytes} 字节）。"
                            )
                        if total_written > max_total_bytes:
                            raise UpdateSecurityError(
                                "流式解压拦截：更新包总解压体积超出上限"
                                f"（>{max_total_bytes} 字节）。"
                            )
                        if (
                            file_written >= _RATIO_CHECK_MIN_BYTES
                            and (file_written / comp_denom) > max_compression_ratio
                        ):
                            raise UpdateSecurityError(
                                f"流式解压拦截：文件 '{info.filename}' "
                                f"实际压缩比超出 {max_compression_ratio:.0f}:1。"
                            )
                        dst_fp.write(chunk)
    except Exception:
        shutil.rmtree(safe_target, ignore_errors=True)
        raise
    return safe_target


def stage_portable_zip_update(
    zip_path: Path,
    *,
    install_root: Path,
    temp_root: Path,
    launch_swapper: bool = True,
    max_entries: int = MAX_PORTABLE_ZIP_ENTRIES,
    max_single_file_bytes: int = MAX_PORTABLE_SINGLE_FILE_BYTES,
    max_total_bytes: int = MAX_PORTABLE_TOTAL_BYTES,
    max_compression_ratio: float = MAX_PORTABLE_COMPRESSION_RATIO,
) -> UpdateApplyResult:
    """安全解压便携 ZIP 并启动零插值环境变量传参的自替换守护脚本（绝不触碰用户数据库目录）。"""
    safe_install = reject_unsafe_path(install_root, allow_missing=False).resolve()
    safe_temp = reject_unsafe_path(temp_root, allow_missing=True).resolve()
    stage_dir = safe_temp / "portable_update_stage"
    _safe_extract_zip(
        zip_path,
        stage_dir,
        max_entries=max_entries,
        max_single_file_bytes=max_single_file_bytes,
        max_total_bytes=max_total_bytes,
        max_compression_ratio=max_compression_ratio,
    )

    # 定位解压后的顶层目录（含 SilverPalace-Toolkit.exe 与 app/）
    payload_root = stage_dir
    top_dirs = [p for p in stage_dir.iterdir() if p.is_dir()]
    if len(top_dirs) == 1 and (top_dirs[0] / "app").is_dir():
        payload_root = top_dirs[0]
    if not (payload_root / "app").is_dir():
        raise UpdateSecurityError("便携更新包结构异常：缺少 app/ 目录。")

    if launch_swapper and sys.platform == "win32":
        swap_ps1 = reject_unsafe_path(
            safe_temp / "apply_silverpalace_update.ps1", allow_missing=True
        ).resolve()
        # 写入完全静态常量脚本（UTF-8 with BOM 兼容 Windows PowerShell 5.1），零路径内插免疫注入
        swap_ps1.write_text(_PORTABLE_SWAP_PS1_SCRIPT, encoding="utf-8-sig")

        sys32 = get_windows_system32_dir()
        ps_exe = sys32 / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if not ps_exe.is_file():
            raise UpdateError(f"未在系统目录找到受信任的 Windows PowerShell：{ps_exe}")
        ps_bin = str(ps_exe)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        swap_env = dict(os.environ)
        swap_env["SP_UPDATE_STAGE"] = str(stage_dir)
        swap_env["SP_UPDATE_SRC"] = str(payload_root)
        swap_env["SP_UPDATE_DST"] = str(safe_install)
        swap_env["SP_UPDATE_EXE_NAME"] = f"{APP_NAME}.exe"
        swap_env["SP_UPDATE_WAIT_PID"] = str(os.getpid())
        swap_env["SP_UPDATE_ROBOCOPY"] = str(sys32 / "robocopy.exe")
        subprocess.Popen(  # noqa: S603
            [
                ps_bin,
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(swap_ps1),
            ],
            env=swap_env,
            creationflags=creationflags,
            close_fds=True,
        )

    return UpdateApplyResult(
        mode="portable_staged",
        message="便携更新包已通过 SHA-256 校验，正在退出并自动替换新版程序（个人数据完整保留）。",
        requires_restart=True,
        downloaded_file=zip_path,
    )


def launch_verified_installer(installer_path: Path) -> UpdateApplyResult:
    """启动已通过 SHA-256 校验的 Windows Setup.exe 安装向导。"""
    safe_installer = reject_unsafe_path(installer_path, allow_missing=False).resolve()
    if not safe_installer.is_file():
        raise UpdateError(f"未找到安装包文件：{safe_installer}")
    if sys.platform == "win32":
        subprocess.Popen([str(safe_installer)], close_fds=True)  # noqa: S603
    return UpdateApplyResult(
        mode="installer_launched",
        message=f"安装包 {safe_installer.name} 已通过 SHA-256 校验并启动，请按向导完成升级。",
        requires_restart=True,
        downloaded_file=safe_installer,
    )


def is_portable_install(
    install_root: Path,
    *,
    current_executable: Path | None = None,
) -> bool:
    """判断程序根目录是否为合法便携解压版（含 app/、无 unins*.exe，冻结态 exe 须位于 app/）。"""
    try:
        safe_root = reject_unsafe_path(install_root, allow_missing=False).resolve()
    except PathSecurityError:
        return False
    app_dir = safe_root / "app"
    if not app_dir.is_dir():
        return False
    if any(safe_root.glob("unins*.exe")):
        return False
    exe_to_check = (
        current_executable
        if current_executable is not None
        else (Path(sys.executable) if getattr(sys, "frozen", False) else None)
    )
    if exe_to_check is not None:
        try:
            exe_resolved = reject_unsafe_path(exe_to_check, allow_missing=False).resolve()
            exe_resolved.relative_to(app_dir.resolve())
        except (PathSecurityError, ValueError):
            return False
    return True


def apply_update_result(
    check_result: UpdateCheckResult,
    *,
    paths: AppPaths,
    trust_policy: UpdateTrustPolicy = DEFAULT_TRUST_POLICY,
    transport: httpx.BaseTransport | None = None,
    on_progress: ProgressFn | None = None,
    cancel_check: CancelFn | None = None,
    launch_external: bool = True,
    prefer_portable: bool | None = None,
) -> UpdateApplyResult:
    """根据检查结果执行对应通道的一键更新（便携原地替换 / 安装包向导 / Git 源码快进）。"""
    if not check_result.has_update:
        raise UpdateError("当前已是最新版本，无需更新。")

    if check_result.update_channel == "git_main":
        return sync_git_workspace(paths.project_root)

    updates_dir = paths.temp_dir / "updates"
    frozen_mode = bool(getattr(sys, "frozen", False))
    install_root = (
        Path(sys.executable).resolve().parent.parent if frozen_mode else paths.project_root
    )
    use_portable = (
        prefer_portable
        if prefer_portable is not None
        else (frozen_mode and is_portable_install(install_root))
    )

    # 便携解压版优先下载 portable.zip 原地替换，避免 Setup.exe 装到新目录导致旧快捷方式仍开旧版
    if use_portable and check_result.portable_asset is not None:
        verified_zip = download_and_verify_release_asset(
            asset=check_result.portable_asset,
            checksums_asset=check_result.checksums_asset,
            signature_asset=check_result.signature_asset,
            trust_policy=trust_policy,
            dest_dir=updates_dir,
            transport=transport,
            on_progress=on_progress,
            cancel_check=cancel_check,
            expected_version=check_result.latest_version,
            current_version=check_result.current_version,
        )
        return stage_portable_zip_update(
            verified_zip,
            install_root=install_root,
            temp_root=updates_dir,
            launch_swapper=launch_external,
        )

    if check_result.installer_asset is not None:
        verified_exe = download_and_verify_release_asset(
            asset=check_result.installer_asset,
            checksums_asset=check_result.checksums_asset,
            signature_asset=check_result.signature_asset,
            trust_policy=trust_policy,
            dest_dir=updates_dir,
            transport=transport,
            on_progress=on_progress,
            cancel_check=cancel_check,
            expected_version=check_result.latest_version,
            current_version=check_result.current_version,
        )
        if launch_external:
            return launch_verified_installer(verified_exe)
        return UpdateApplyResult(
            mode="installer_launched",
            message=f"安装包 {verified_exe.name} 已下载并通过完整性校验。",
            requires_restart=True,
            downloaded_file=verified_exe,
        )

    if check_result.portable_asset is not None:
        if not use_portable:
            raise UpdateError(
                "当前并非便携解压版安装且该 Release 缺少 Windows Setup.exe 安装包，"
                "为保护您的安装目录已拒绝原地覆盖，请前往 GitHub 页面手动下载。"
            )
        verified_zip = download_and_verify_release_asset(
            asset=check_result.portable_asset,
            checksums_asset=check_result.checksums_asset,
            signature_asset=check_result.signature_asset,
            trust_policy=trust_policy,
            dest_dir=updates_dir,
            transport=transport,
            on_progress=on_progress,
            cancel_check=cancel_check,
            expected_version=check_result.latest_version,
            current_version=check_result.current_version,
        )
        return stage_portable_zip_update(
            verified_zip,
            install_root=install_root,
            temp_root=updates_dir,
            launch_swapper=launch_external,
        )

    raise UpdateError("该 GitHub Release 未包含可用的 Windows 更新包，请前往 GitHub 页面手动下载。")


def main(argv: list[str] | None = None) -> int:
    """内置独立 CLI 更新器入口：`python -m silver_palace.updater --check / --apply`。"""
    parser = argparse.ArgumentParser(description=f"{APP_NAME} 内置 GitHub 更新程序")
    parser.add_argument("--check", action="store_true", help="检查 GitHub 最新版本")
    parser.add_argument("--apply", action="store_true", help="检查并同步最新 GitHub 版本")
    parser.add_argument("--repo", default=GITHUB_REPO, help="目标 GitHub 仓库 (owner/repo)")
    args = parser.parse_args(argv)

    paths = AppPaths.create()
    try:
        res = check_github_updates(repo=args.repo, project_root=paths.project_root)
    except UpdateError as exc:
        print(f"[Updater] 检查失败：{exc}", file=sys.stderr)
        return 1

    print(f"[Updater] {res.summary_text}")
    if args.apply and res.has_update:
        try:
            applied = apply_update_result(res, paths=paths)
        except UpdateError as exc:
            print(f"[Updater] 更新失败：{exc}", file=sys.stderr)
            return 1
        print(f"[Updater] {applied.message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
