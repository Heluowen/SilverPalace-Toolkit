"""源码态 / 冻结态统一路径管理、UNC 与符号链接拦截及 Win32 DACL 权限保护。"""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from silver_palace import APP_NAME

_WINDOWS_LINK_REPARSE_TAGS: tuple[int, ...] = (
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
)
_WINDOWS_REPARSE_ATTR: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def is_link_or_junction(path: Path) -> bool:
    """精准检测路径是否为符号链接或 Windows NTFS 目录联接（Junction），不误伤 OneDrive 云目录。"""
    if path.is_symlink():
        return True
    if sys.platform == "win32":
        try:
            st = os.lstat(path)
        except OSError:
            return False
        attrs = int(getattr(st, "st_file_attributes", 0))
        if attrs & _WINDOWS_REPARSE_ATTR:
            tag = int(getattr(st, "st_reparse_tag", 0))
            if tag in _WINDOWS_LINK_REPARSE_TAGS:
                return True
    return False


class PathSecurityError(ValueError):
    """当路径触发 UNC、符号链接、目录穿越或安全边界校验失败时抛出。"""


def is_unc_path(path: str | os.PathLike[str]) -> bool:
    """检测 UNC 网络路径或 Windows 设备路径（如 \\\\server\\share、//host/share）。"""
    raw = os.fspath(path)
    if not raw:
        return False
    normalized = raw.replace("/", "\\")
    if normalized.startswith("\\\\"):
        return True
    return False


def has_symlink_component(path: Path, *, stop_at: Path | None = None) -> bool:
    """检查路径及其父级链（至多回溯到 stop_at）是否存在已存在的符号链接或目录联接。"""
    current = Path(os.path.abspath(os.fspath(path)))
    boundary = Path(os.path.abspath(os.fspath(stop_at))) if stop_at is not None else None

    while True:
        if is_link_or_junction(current):
            return True
        if boundary is not None and current == boundary:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return False


def reject_unsafe_path(
    path: str | os.PathLike[str],
    *,
    allow_missing: bool = True,
    stop_symlink_check_at: Path | None = None,
) -> Path:
    """校验路径安全性：拒绝空字符、UNC 路径、符号链接及非法缺失。"""
    raw = os.fspath(path)
    if not raw or "\x00" in raw:
        raise PathSecurityError("路径为空或包含非法空字符。")
    if is_unc_path(raw):
        raise PathSecurityError(f"已拦截不安全的 UNC / 设备路径：{raw}")

    candidate = Path(raw)
    if has_symlink_component(candidate, stop_at=stop_symlink_check_at):
        raise PathSecurityError(f"已拦截包含符号链接的路径：{raw}")

    if not allow_missing and not candidate.exists():
        raise PathSecurityError(f"目标路径不存在：{raw}")

    return candidate


def ensure_within_root(root: Path, target: str | os.PathLike[str]) -> Path:
    """确保 target 规范化后严格落在 root 目录内部，防路径穿越、绝对路径逃逸与符号链接。"""
    safe_root = reject_unsafe_path(root, allow_missing=True).resolve()
    raw_target = os.fspath(target)
    if not raw_target or "\x00" in raw_target:
        raise PathSecurityError("目标相对路径为空或包含非法空字符。")
    if is_unc_path(raw_target):
        raise PathSecurityError(f"已拦截 UNC 路径：{raw_target}")

    candidate = Path(raw_target)
    full_path = candidate if candidate.is_absolute() else (safe_root / candidate)
    if has_symlink_component(full_path, stop_at=safe_root):
        raise PathSecurityError(f"已拦截符号链接逃逸路径：{raw_target}")

    resolved_target = full_path.resolve()
    try:
        resolved_target.relative_to(safe_root)
    except ValueError as exc:
        raise PathSecurityError(f"路径越界：'{raw_target}' 超出允许根目录 '{safe_root}'。") from exc

    return resolved_target


def get_bundle_root() -> Path:
    """返回资源根路径：PyInstaller 冻结态取 _MEIPASS/exe 目录，源码态取仓库根目录。"""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if isinstance(meipass, str) and meipass:
            return reject_unsafe_path(meipass, allow_missing=False).resolve()
        return reject_unsafe_path(Path(sys.executable).parent, allow_missing=False).resolve()
    # src/silver_palace/paths.py -> parents[2] 为仓库根目录
    return Path(__file__).resolve().parents[2]


def get_default_data_dir() -> Path:
    """获取默认用户数据目录（安装目录与用户数据分离，优先 LOCALAPPDATA）。"""
    env_override = os.environ.get("SILVER_PALACE_DATA_DIR")
    if env_override:
        return reject_unsafe_path(env_override, allow_missing=True).resolve()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            base = reject_unsafe_path(local_app_data, allow_missing=True).resolve()
            return base / APP_NAME
    return (Path.home() / f".{APP_NAME.lower().replace('-', '_')}").resolve()


@dataclass(frozen=True, slots=True)
class AppPaths:
    """应用全量路径集合，严格隔离只读内置资源与可写用户数据。"""

    project_root: Path
    bundled_configs_dir: Path
    bundled_assets_dir: Path
    bundled_icons_dir: Path
    data_dir: Path
    override_configs_dir: Path
    override_icons_dir: Path
    db_path: Path
    backups_dir: Path
    temp_dir: Path

    @classmethod
    def create(
        cls,
        *,
        project_root: Path | None = None,
        data_dir: Path | None = None,
    ) -> AppPaths:
        root = (
            reject_unsafe_path(project_root, allow_missing=False).resolve()
            if project_root is not None
            else get_bundle_root()
        )
        user_data = (
            reject_unsafe_path(data_dir, allow_missing=True).resolve()
            if data_dir is not None
            else get_default_data_dir()
        )
        return cls(
            project_root=root,
            bundled_configs_dir=root / "configs",
            bundled_assets_dir=root / "assets",
            bundled_icons_dir=root / "assets" / "icons",
            data_dir=user_data,
            override_configs_dir=user_data / "overrides" / "configs",
            override_icons_dir=user_data / "overrides" / "icons",
            db_path=user_data / "silver_palace.db",
            backups_dir=user_data / "backups",
            temp_dir=user_data / "tmp",
        )


def protect_directory_dacl(directory: Path) -> bool:
    """使用 Win32 原生 DACL 将目录权限收紧为仅当前用户与 SYSTEM 可完全访问。

    非 Windows 平台降级为 chmod 0o700 并返回 False（表示未使用 Win32 DACL）。
    """
    safe_dir = reject_unsafe_path(directory, allow_missing=False).resolve()
    if not safe_dir.is_dir():
        raise PathSecurityError(f"DACL 目标必须是已存在的目录：{safe_dir}")

    if sys.platform != "win32":
        os.chmod(safe_dir, 0o700)
        return False

    import ntsecuritycon
    import win32api
    import win32con
    import win32security

    process_handle = win32api.GetCurrentProcess()
    token_handle = win32security.OpenProcessToken(process_handle, win32con.TOKEN_QUERY)
    try:
        user_sid, _ = win32security.GetTokenInformation(token_handle, win32security.TokenUser)
    finally:
        win32api.CloseHandle(token_handle)

    system_sid = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)

    dacl = win32security.ACL()
    inheritance = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
    dacl.AddAccessAllowedAceEx(
        win32security.ACL_REVISION,
        inheritance,
        ntsecuritycon.FILE_ALL_ACCESS,
        user_sid,
    )
    dacl.AddAccessAllowedAceEx(
        win32security.ACL_REVISION,
        inheritance,
        ntsecuritycon.FILE_ALL_ACCESS,
        system_sid,
    )

    sec_info = (
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION
    )
    win32security.SetNamedSecurityInfo(
        str(safe_dir),
        win32security.SE_FILE_OBJECT,
        sec_info,
        None,
        None,
        dacl,
        None,
    )
    return True


def verify_directory_dacl(directory: Path) -> tuple[bool, list[str]]:
    """校验目录 Win32 DACL 是否受保护且仅包含当前用户与 SYSTEM 主体。"""
    safe_dir = reject_unsafe_path(directory, allow_missing=False).resolve()
    if sys.platform != "win32":
        mode = safe_dir.stat().st_mode & 0o777
        if mode != 0o700:
            return False, [f"POSIX 权限非 0700：{oct(mode)}"]
        return True, []

    import win32api
    import win32con
    import win32security

    issues: list[str] = []
    sd = win32security.GetFileSecurity(str(safe_dir), win32security.DACL_SECURITY_INFORMATION)
    control, _ = sd.GetSecurityDescriptorControl()
    if not (control & win32security.SE_DACL_PROTECTED):
        issues.append("DACL 未启用 PROTECTED 标志（仍在继承父目录权限）。")

    dacl = sd.GetSecurityDescriptorDacl()
    if dacl is None:
        return False, [*issues, "目录缺少显式 DACL（等同 Everyone 完全访问）。"]

    process_handle = win32api.GetCurrentProcess()
    token_handle = win32security.OpenProcessToken(process_handle, win32con.TOKEN_QUERY)
    try:
        user_sid, _ = win32security.GetTokenInformation(token_handle, win32security.TokenUser)
    finally:
        win32api.CloseHandle(token_handle)

    system_sid = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)
    allowed_sids = {
        win32security.ConvertSidToStringSid(user_sid),
        win32security.ConvertSidToStringSid(system_sid),
    }

    found_sids: set[str] = set()
    for idx in range(dacl.GetAceCount()):
        ace = dacl.GetAce(idx)
        ace_sid = ace[2]
        sid_str = win32security.ConvertSidToStringSid(ace_sid)
        found_sids.add(sid_str)
        if sid_str not in allowed_sids:
            issues.append(f"存在非预期主体 SID：{sid_str}")

    if not allowed_sids.issubset(found_sids):
        missing = sorted(allowed_sids - found_sids)
        issues.append(f"缺少必要主体 SID：{missing}")

    return len(issues) == 0, issues


def ensure_user_dirs(paths: AppPaths, *, apply_dacl: bool = True) -> None:
    """初始化所有用户数据子目录，并对数据根目录施加 Win32 DACL 防护。"""
    for target in (
        paths.data_dir,
        paths.override_configs_dir,
        paths.override_icons_dir,
        paths.backups_dir,
        paths.temp_dir,
    ):
        reject_unsafe_path(target, allow_missing=True)
        target.mkdir(parents=True, exist_ok=True)

    if apply_dacl:
        protect_directory_dacl(paths.data_dir)
