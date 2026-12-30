"""源码态 / 冻结态统一路径管理、UNC 与符号链接拦截及 Win32 DACL 权限保护。"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from silver_palace import APP_NAME

logger = logging.getLogger(__name__)

_WINDOWS_LINK_REPARSE_TAGS: tuple[int, ...] = (
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
)
_WINDOWS_REPARSE_ATTR: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
_WINDOWS_RESERVED_DEVICE_BASES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
        "COM¹",
        "COM²",
        "COM³",
        "LPT¹",
        "LPT²",
        "LPT³",
    }
)


def is_link_or_junction(path: Path) -> bool:
    """精准检测路径是否为符号链接或 Windows NTFS 目录联接（Junction），不误伤 OneDrive 云目录。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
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


def get_current_user_sid_string() -> str | None:
    """获取当前进程自身登录用户的 Windows SID 字符串（仅查询自身令牌，零外部进程访问）。"""
    if sys.platform != "win32":
        return None
    try:
        import win32api
        import win32con
        import win32security

        proc_handle = win32api.GetCurrentProcess()
        token_handle = win32security.OpenProcessToken(proc_handle, win32con.TOKEN_QUERY)
        try:
            user_sid, _ = win32security.GetTokenInformation(token_handle, win32security.TokenUser)
            return str(win32security.ConvertSidToStringSid(user_sid))
        finally:
            win32api.CloseHandle(token_handle)
    except Exception:
        return None


def get_windows_system32_dir() -> Path:
    """通过 kernel32.GetSystemDirectoryW 获取可信 System32 目录，避免受 %SystemRoot% 篡改。"""
    if sys.platform != "win32":
        return Path("/usr/bin")
    buf_len = 512
    buf = ctypes.create_unicode_buffer(buf_len)
    kernel32 = ctypes.windll.kernel32
    kernel32.GetSystemDirectoryW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
    kernel32.GetSystemDirectoryW.restype = ctypes.c_uint
    written = int(kernel32.GetSystemDirectoryW(buf, buf_len))
    if 0 < written < buf_len:
        return Path(buf.value)
    if written >= buf_len:
        big_buf = ctypes.create_unicode_buffer(written + 1)
        if int(kernel32.GetSystemDirectoryW(big_buf, written + 1)) > 0:
            return Path(big_buf.value)
    return Path(r"C:\Windows\System32")


def is_unc_path(path: str | os.PathLike[str]) -> bool:
    """检测 UNC 网络路径、Win32 设备路径及 NT 对象管理器前缀（\\\\、//、\\??\\）。"""
    raw = os.fspath(path)
    if not raw:
        return False
    normalized = raw.replace("/", "\\")
    if normalized.startswith("\\\\"):
        return True
    if normalized == "\\??" or normalized.startswith("\\??\\"):
        return True
    return False


def has_ntfs_ads(path: str | os.PathLike[str]) -> bool:
    """检测非法冒号（拦截 Windows NTFS 备用数据流 ADS，仅允许合法盘符前缀如 C:\\）。"""
    raw = os.fspath(path)
    if ":" not in raw:
        return False
    if _WINDOWS_DRIVE_PREFIX_RE.match(raw):
        return ":" in raw[2:]
    return True


def has_windows_reserved_device_name(path: str | os.PathLike[str]) -> bool:
    """检测 Windows 保留设备名及其扩展名/尾随空格与点变体（CON/NUL/PRN/AUX/COM1-9/LPT1-9 等）。"""
    raw = os.fspath(path)
    if not raw:
        return False
    normalized = raw.replace("/", "\\")
    parts = normalized.split("\\")
    for idx, segment in enumerate(parts):
        if not segment:
            continue
        if idx == 0 and len(segment) == 2 and segment[0].isalpha() and segment[1] == ":":
            continue
        cleaned = segment.rstrip(" .")
        if not cleaned:
            continue
        base = cleaned.split(".", 1)[0].upper()
        if base in _WINDOWS_RESERVED_DEVICE_BASES:
            return True
    return False


def has_symlink_component(path: Path, *, stop_at: Path | None = None) -> bool:
    """检查路径逐段原始前缀（不先折叠 ..）及其规范父级链是否存在符号链接或目录联接。"""
    raw = os.fspath(path)
    boundary = Path(os.path.abspath(os.fspath(stop_at))) if stop_at is not None else None

    # 1. 先按原始段从左向右逐级检查，防止通过 symlink\\.. 词法折叠绕过中间重解析点检测
    raw_parts = Path(raw).parts
    if raw_parts:
        prefix = Path(raw_parts[0]) if Path(raw).is_absolute() else Path(os.getcwd())
        start_idx = 1 if Path(raw).is_absolute() else 0
        boundary_parts = boundary.parts if boundary is not None else None
        for part in raw_parts[start_idx:]:
            if part in ("", "."):
                continue
            if part == "..":
                if (
                    boundary_parts is None or len(prefix.parts) >= len(boundary_parts)
                ) and is_link_or_junction(prefix):
                    return True
                prefix = prefix.parent
                continue
            prefix = prefix / part
            if (
                boundary_parts is None or len(prefix.parts) >= len(boundary_parts)
            ) and is_link_or_junction(prefix):
                return True

    # 2. 再从规范绝对路径向上回溯至 boundary，确保父目录链同样不含重解析点
    current = Path(os.path.abspath(raw))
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
    """校验路径安全性：拒绝空字符、UNC/NT 设备路径、NTFS ADS、保留设备名、符号链接及非法缺失。"""
    raw = os.fspath(path)
    if not raw or "\x00" in raw:
        raise PathSecurityError("路径为空或包含非法空字符。")
    if is_unc_path(raw):
        raise PathSecurityError(f"已拦截不安全的 UNC / 设备路径：{raw}")
    if has_ntfs_ads(raw):
        raise PathSecurityError(f"已拦截包含非法冒号或 NTFS 备用数据流的路径：{raw}")
    if has_windows_reserved_device_name(raw):
        raise PathSecurityError(f"已拦截 Windows 保留设备名路径：{raw}")

    candidate = Path(raw)
    if has_symlink_component(candidate, stop_at=stop_symlink_check_at):
        raise PathSecurityError(f"已拦截包含符号链接的路径：{raw}")

    try:
        resolved_preview = candidate.resolve(strict=False)
    except OSError as exc:
        raise PathSecurityError(f"路径规范化失败：{raw}") from exc
    if is_unc_path(resolved_preview) or has_windows_reserved_device_name(resolved_preview):
        raise PathSecurityError(f"已拦截解析后指向 UNC 或设备对象的路径：{raw}")

    if not allow_missing and not candidate.exists():
        raise PathSecurityError(f"目标路径不存在：{raw}")

    return candidate


def ensure_within_root(root: Path, target: str | os.PathLike[str]) -> Path:
    """确保 target 规范化后严格落在 root 目录内部，防路径穿越、绝对路径逃逸、设备名与符号链接。"""
    safe_root = reject_unsafe_path(root, allow_missing=True).resolve()
    raw_target = os.fspath(target)
    if not raw_target or "\x00" in raw_target:
        raise PathSecurityError("目标相对路径为空或包含非法空字符。")
    if is_unc_path(raw_target):
        raise PathSecurityError(f"已拦截 UNC 路径：{raw_target}")
    if has_ntfs_ads(raw_target):
        raise PathSecurityError(f"已拦截包含非法冒号或 NTFS 备用数据流的相对路径：{raw_target}")
    if has_windows_reserved_device_name(raw_target):
        raise PathSecurityError(f"已拦截 Windows 保留设备名路径：{raw_target}")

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
    """使用 Win32 句柄级 DACL 将目录权限收紧为仅当前用户与 SYSTEM 可完全访问（消除 TOCTOU）。

    非 Windows 平台降级为 chmod 0o700；FAT32/exFAT 等不支持 ACL 的文件系统优雅降级并返回 False。
    """
    safe_dir = reject_unsafe_path(directory, allow_missing=False).resolve()
    if not safe_dir.is_dir():
        raise PathSecurityError(f"DACL 目标必须是已存在的目录：{safe_dir}")

    if sys.platform != "win32":
        os.chmod(safe_dir, 0o700)
        return False

    import ntsecuritycon
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security

    file_flag_open_reparse_point = 0x00200000

    # 检测目标卷是否支持持久 ACL（FAT32/exFAT 返回 False，避免启动未捕获崩溃）
    fs_persistent_acls = 0x00000008
    try:
        drive_root = str(Path(safe_dir.drive + "\\")) if safe_dir.drive else ""
        if drive_root:
            vol_info = win32api.GetVolumeInformation(drive_root)
            if not (int(vol_info[3]) & fs_persistent_acls):
                logger.warning(
                    "数据目录所在文件系统（%s）不支持 NTFS ACL，已跳过 DACL 加固：%s",
                    vol_info[4],
                    safe_dir,
                )
                return False
    except pywintypes.error as exc:
        logger.debug("卷文件系统探测失败，继续尝试句柄级 DACL：%s", exc)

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
    dir_handle = None
    try:
        dir_handle = win32file.CreateFile(
            str(safe_dir),
            win32con.WRITE_DAC | win32con.READ_CONTROL,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            None,
            win32con.OPEN_EXISTING,
            win32con.FILE_FLAG_BACKUP_SEMANTICS | file_flag_open_reparse_point,
            None,
        )
        file_attrs = int(win32file.GetFileInformationByHandle(dir_handle)[0])
        if not (file_attrs & win32con.FILE_ATTRIBUTE_DIRECTORY):
            raise PathSecurityError(f"已拦截 DACL 写入前的非目录替换：{safe_dir}")
        if (file_attrs & _WINDOWS_REPARSE_ATTR) and is_link_or_junction(safe_dir):
            raise PathSecurityError(f"已拦截 DACL 写入前的重解析点替换：{safe_dir}")
        win32security.SetSecurityInfo(
            dir_handle,
            win32security.SE_FILE_OBJECT,
            sec_info,
            None,
            None,
            dacl,
            None,
        )
        return True
    except pywintypes.error as exc:
        # FAT32/exFAT 或不支持 ACL 的卷返回 ERROR_INVALID_FUNCTION(1) / ERROR_NOT_SUPPORTED(50)
        if exc.winerror in (1, 50, 87):
            logger.warning(
                "目标文件系统不支持 Win32 DACL（winerror=%s），已优雅降级。",
                exc.winerror,
            )
            return False
        raise PathSecurityError(f"设置目录安全权限失败：{exc}") from exc
    finally:
        if dir_handle is not None:
            win32file.CloseHandle(dir_handle)


def verify_directory_dacl(directory: Path) -> tuple[bool, list[str]]:
    """校验目录 Win32 DACL 是否受保护、仅包含当前用户与 SYSTEM 的允许型继承 ACE。"""
    safe_dir = reject_unsafe_path(directory, allow_missing=False).resolve()
    if sys.platform != "win32":
        mode = safe_dir.stat().st_mode & 0o777
        if mode != 0o700:
            return False, [f"POSIX 权限非 0700：{oct(mode)}"]
        return True, []

    import ntsecuritycon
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

    expected_inherit = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
    found_sids: set[str] = set()
    for idx in range(dacl.GetAceCount()):
        ace = dacl.GetAce(idx)
        ace_type, ace_flags = ace[0]
        ace_mask = int(ace[1])
        ace_sid = ace[2]
        sid_str = win32security.ConvertSidToStringSid(ace_sid)
        if ace_type != win32security.ACCESS_ALLOWED_ACE_TYPE:
            issues.append(f"存在非允许型 ACE（type={ace_type}, sid={sid_str}）。")
            continue
        if sid_str not in allowed_sids:
            issues.append(f"存在非预期主体 SID：{sid_str}")
            continue
        if (ace_flags & expected_inherit) != expected_inherit:
            issues.append(f"主体 {sid_str} 缺少完整子目录继承标志。")
        if (ace_mask & ntsecuritycon.FILE_GENERIC_READ) != ntsecuritycon.FILE_GENERIC_READ:
            issues.append(f"主体 {sid_str} 权限掩码异常：{hex(ace_mask)}")
        found_sids.add(sid_str)

    if not allowed_sids.issubset(found_sids):
        missing = sorted(allowed_sids - found_sids)
        issues.append(f"缺少必要主体 SID：{missing}")

    return len(issues) == 0, issues


def _recover_interrupted_overrides_rollback(data_dir: Path) -> None:
    """启动自愈：若 overrides 目录因上次替换回滚中断而缺失，则自动恢复最新回滚备份。"""
    overrides_dir = data_dir / "overrides"
    if overrides_dir.exists() or not data_dir.is_dir():
        return
    rollbacks = sorted(
        (
            p
            for p in data_dir.glob(".overrides.rollback.*")
            if not is_link_or_junction(p) and p.is_dir()
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if rollbacks:
        try:
            rollbacks[0].rename(overrides_dir)
            logger.warning("检测到中断的社区覆盖回滚目录，已自动恢复：%s", rollbacks[0].name)
        except OSError as exc:
            logger.warning("自动恢复社区覆盖回滚目录失败：%s", exc)


def ensure_user_dirs(paths: AppPaths, *, apply_dacl: bool = True) -> None:
    """初始化所有用户数据子目录，自愈中断回滚目录，并对数据根目录施加 Win32 DACL 防护。"""
    safe_root = reject_unsafe_path(paths.data_dir, allow_missing=True).resolve()
    safe_root.mkdir(parents=True, exist_ok=True)
    _recover_interrupted_overrides_rollback(safe_root)

    for target in (
        paths.data_dir,
        paths.override_configs_dir,
        paths.override_icons_dir,
        paths.backups_dir,
        paths.temp_dir,
    ):
        safe_target = reject_unsafe_path(target, allow_missing=True).resolve()
        safe_target.mkdir(parents=True, exist_ok=True)

    if apply_dacl:
        protect_directory_dacl(paths.data_dir)
