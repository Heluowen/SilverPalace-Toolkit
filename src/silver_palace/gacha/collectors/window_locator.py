"""纯只读游戏窗口探测与缓存路径自动定位器（基于系统窗口枚举与 WMI，零内存读取/零进程句柄）。"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from silver_palace.config_loader import ApiProfileConfig
from silver_palace.gacha.collectors.cache_extractor import (
    CacheExtractionError,
    DiscoveredCacheFile,
    discover_candidate_cache_files,
)
from silver_palace.paths import PathSecurityError, is_link_or_junction, reject_unsafe_path

logger = logging.getLogger(__name__)

# 排除浏览器、开发工具与常见聊天软件，避免打开「白银之城攻略网页」时误识别为游戏窗口
_EXCLUDED_HOST_EXECUTABLES: Final[frozenset[str]] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "vivaldi.exe",
        "360chrome.exe",
        "qqbrowser.exe",
        "explorer.exe",
        "code.exe",
        "cursor.exe",
        "devenv.exe",
        "pycharm64.exe",
        "idea64.exe",
        "notepad.exe",
        "notepad++.exe",
        "python.exe",
        "pythonw.exe",
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "conhost.exe",
        "wechat.exe",
        "weixin.exe",
        "qq.exe",
        "tim.exe",
        "discord.exe",
        "telegram.exe",
        "slack.exe",
        "silverpalace-toolkit.exe",
        "silverpalacelaunchercn.exe",
        "silverpalacemonitorcn.exe",
        "silverpalacelauncherglobal.exe",
        "silverpalacemonitorglobal.exe",
        "silverpalacelaunchergoogle.exe",
    }
)

# 排除本工具自身窗口标题关键字
_SELF_TITLE_KEYWORDS: Final[tuple[str, ...]] = ("silverpalace-toolkit", "侦探手账")

# 常见的单层嵌套启动子目录（遇到时仅向父目录回溯 1 级）
_NESTED_SUBDIR_NAMES: Final[frozenset[str]] = frozenset({"game", "client", "bin", "binaries"})

# 禁止当作游戏根目录扫描的系统/通用库容器名
_GENERIC_CONTAINER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "windows",
        "system32",
        "syswow64",
        "program files",
        "program files (x86)",
        "programdata",
        "users",
        "games",
        "steamlibrary",
        "steamapps",
        "common",
        "epic games",
        "desktop",
        "downloads",
        "documents",
        "appdata",
        "local",
        "locallow",
        "roaming",
        "temp",
        "tmp",
    }
)


@dataclass(frozen=True, slots=True)
class VisibleWindowInfo:
    """运行中的顶层可见窗口元数据（纯只读）。"""

    hwnd: int
    pid: int
    title: str
    executable_path: Path | None


@dataclass(frozen=True, slots=True)
class GameWindowLocateResult:
    """游戏窗口识别与本地缓存定位结果。"""

    window_title: str
    pid: int
    executable_path: Path
    game_root: Path
    cache_target_path: Path
    cache_files: tuple[DiscoveredCacheFile, ...]
    searched_dirs: tuple[Path, ...]


WindowProvider = Callable[[], Sequence[VisibleWindowInfo]]


def _query_process_paths_via_wmi_win32() -> dict[int, Path]:
    """通过 Windows 官方只读 WMI（Win32_Process）查询进程可执行路径，全程不打开任何进程句柄。"""
    if sys.platform != "win32":
        return {}

    pid_to_path: dict[int, Path] = {}
    com_initialized = False
    try:
        import pythoncom  # type: ignore[import-untyped]
        import win32com.client  # type: ignore[import-untyped]

        try:
            pythoncom.CoInitialize()
            com_initialized = True
        except Exception:
            com_initialized = False

        wmi = win32com.client.GetObject("winmgmts:")
        query = (
            "SELECT ProcessId, ExecutablePath FROM Win32_Process WHERE ExecutablePath IS NOT NULL"
        )
        rows = wmi.ExecQuery(query)
        for proc in rows:
            raw_pid = getattr(proc, "ProcessId", None)
            raw_path = getattr(proc, "ExecutablePath", None)
            if raw_pid is None or not raw_path:
                continue
            pid_to_path[int(raw_pid)] = Path(str(raw_path))
        proc = None
        rows = None
        wmi = None
    except Exception as exc:
        logger.debug("WMI 进程路径查询不可用（已优雅降级）：%s", exc)
    finally:
        if com_initialized:
            try:
                import pythoncom as _pythoncom

                _pythoncom.CoUninitialize()
            except Exception as exc:
                logger.debug("COM 反初始化跳过：%s", exc)
    return pid_to_path


def enumerate_visible_windows() -> list[VisibleWindowInfo]:
    """枚举当前桌面所有带标题的可见顶层窗口并关联 WMI 进程路径（仅 Windows 生效）。"""
    if sys.platform != "win32":
        return []

    user32 = ctypes.windll.user32
    raw_windows: list[tuple[int, int, str]] = []
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        raw_windows.append((int(hwnd), int(pid.value), title))
        return True

    callback_ref = enum_proc_type(_callback)
    user32.EnumWindows(callback_ref, 0)

    if not raw_windows:
        return []

    pid_paths = _query_process_paths_via_wmi_win32()
    return [
        VisibleWindowInfo(
            hwnd=hwnd,
            pid=pid,
            title=title,
            executable_path=pid_paths.get(pid),
        )
        for hwnd, pid, title in raw_windows
    ]


def _is_path_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _score_game_window(
    win: VisibleWindowInfo,
    *,
    title_keywords: Sequence[str],
    process_keywords: Sequence[str],
    ignored_pids: frozenset[int],
    current_project_root: Path | None,
) -> int:
    """给候选窗口打分：0 表示非目标/需排除，3 为进程名+标题双重精准命中。"""
    if win.pid in ignored_pids or win.executable_path is None:
        return 0

    title_lower = win.title.casefold()
    if any(self_kw in title_lower for self_kw in _SELF_TITLE_KEYWORDS):
        return 0

    exe_name_lower = win.executable_path.name.casefold()
    if exe_name_lower in _EXCLUDED_HOST_EXECUTABLES:
        return 0

    if current_project_root is not None and _is_path_inside(
        win.executable_path, current_project_root
    ):
        return 0

    stem_lower = win.executable_path.stem.casefold()
    title_hit = any(kw.casefold() in title_lower for kw in title_keywords if kw.strip())
    exe_hit = any(kw.casefold() in stem_lower for kw in process_keywords if kw.strip())

    if exe_hit and title_hit:
        return 3
    if exe_hit:
        return 2
    if title_hit:
        return 1
    return 0


def _is_safe_game_dir(directory: Path) -> bool:
    """判断目录是否为合法的游戏安装/数据目录（先做字符串级 UNC/设备名拦截，再触碰文件系统）。"""
    try:
        reject_unsafe_path(directory, allow_missing=True)
    except PathSecurityError:
        return False
    if len(directory.parts) <= 1:
        return False
    if directory.name.casefold() in _GENERIC_CONTAINER_NAMES:
        return False
    if is_link_or_junction(directory):
        return False
    try:
        resolved = reject_unsafe_path(directory, allow_missing=False).resolve()
    except PathSecurityError:
        return False
    return resolved.is_dir()


def _infer_game_root_and_search_dirs(
    exe_path: Path,
    *,
    process_keywords: Sequence[str],
    local_appdata_roots: Sequence[Path] | None = None,
) -> tuple[Path, list[Path]]:
    """根据游戏主程序路径精准推断安装根目录（不越界回溯无关父目录），生成候选扫描目录。"""
    exe_dir = exe_path.parent
    candidates: list[Path] = []

    # 1. 识别 UE5 标准结构：.../<GameRoot>/Binaries/Win64/<Game>-Win64-Shipping.exe
    if (
        exe_dir.name.casefold() in {"win64", "win32"}
        and exe_dir.parent.name.casefold() == "binaries"
        and _is_safe_game_dir(exe_dir.parent.parent)
    ):
        game_root = exe_dir.parent.parent.resolve()
        candidates.append(game_root)
        # 若外层还有同名套娃目录（如 SilverPalace/SilverPalace/Binaries/Win64），纳入外层
        outer = game_root.parent
        if _is_safe_game_dir(outer) and (
            outer.name.casefold() == game_root.name.casefold()
            or any(kw.casefold() in outer.name.casefold() for kw in process_keywords if kw.strip())
        ):
            candidates.append(outer.resolve())
    # 2. 识别单层嵌套目录（.../SilverPalace/Game/SilverPalace.exe 等）
    elif exe_dir.name.casefold() in _NESTED_SUBDIR_NAMES and _is_safe_game_dir(exe_dir.parent):
        game_root = exe_dir.parent.resolve()
        candidates.append(game_root)
        if _is_safe_game_dir(exe_dir):
            candidates.append(exe_dir.resolve())
    # 3. 扁平目录结构（.../SilverPalace/SilverPalace.exe）：严格锁定在 exe_dir 内，不向上越界
    else:
        if _is_safe_game_dir(exe_dir):
            game_root = exe_dir.resolve()
            candidates.append(game_root)
        else:
            game_root = exe_dir

    search_dirs: list[Path] = []
    seen: set[Path] = set()

    def _push(candidate: Path) -> None:
        try:
            safe_dir = reject_unsafe_path(candidate, allow_missing=False).resolve()
        except PathSecurityError:
            return
        if not safe_dir.is_dir() or safe_dir in seen:
            return
        seen.add(safe_dir)
        search_dirs.append(safe_dir)

    for cand in candidates:
        _push(cand)

    # 4. 兼顾 UE5 / Unity 游戏常见的 Windows 用户目录（%LOCALAPPDATA% / AppData\LocalLow）
    stem_prefix = exe_path.stem.split("-")[0].strip()
    folder_hints = list(
        dict.fromkeys(
            h
            for h in (
                stem_prefix,
                game_root.name,
                "SilverPalace",
                "Silver Palace",
                "SilverPalaceGame",
            )
            if h and h.casefold() not in _GENERIC_CONTAINER_NAMES
        )
    )

    if local_appdata_roots is not None:
        appdata_bases = list(local_appdata_roots)
    else:
        appdata_bases = []
        for env_key in ("LOCALAPPDATA", "APPDATA"):
            val = os.environ.get(env_key)
            if val:
                appdata_bases.append(Path(val))
        user_profile = os.environ.get("USERPROFILE")
        if user_profile:
            appdata_bases.append(Path(user_profile) / "AppData" / "LocalLow")
            appdata_bases.append(Path(user_profile) / "AppData" / "LocalLow" / "Elementa")

    for base in appdata_bases:
        try:
            reject_unsafe_path(base, allow_missing=True)
        except PathSecurityError:
            continue
        for hint in folder_hints:
            cand = base / hint
            try:
                reject_unsafe_path(cand, allow_missing=True)
            except PathSecurityError:
                continue
            if cand.is_dir() and not is_link_or_junction(cand):
                _push(cand)

    return game_root, search_dirs


def _query_running_game_process_via_wmi(
    process_keywords: Sequence[str],
) -> tuple[int, str, Path | None] | None:
    """只读 WMI 检测运行中的游戏进程（兼容管理员提权导致 ExecutablePath 为空的场景）。"""
    if sys.platform != "win32":
        return None

    com_initialized = False
    try:
        import pythoncom
        import win32com.client

        try:
            pythoncom.CoInitialize()
            com_initialized = True
        except Exception:
            com_initialized = False

        wmi = win32com.client.GetObject("winmgmts:")
        query = "SELECT ProcessId, Name, ExecutablePath FROM Win32_Process"
        best: tuple[int, int, str, Path | None] | None = None
        rows = wmi.ExecQuery(query)
        for proc in rows:
            raw_pid = getattr(proc, "ProcessId", None)
            raw_name = getattr(proc, "Name", None)
            if raw_pid is None or not raw_name:
                continue
            name_str = str(raw_name)
            name_lower = name_str.casefold()
            if name_lower in _EXCLUDED_HOST_EXECUTABLES:
                continue
            stem_lower = Path(name_str).stem.casefold()
            if not any(kw.casefold() in stem_lower for kw in process_keywords if kw.strip()):
                continue
            raw_path = getattr(proc, "ExecutablePath", None)
            exe_path = Path(str(raw_path)) if raw_path else None
            # 优先匹配 UE5 主体进程（*-Win64-Shipping.exe）
            rank = 2 if "shipping" in stem_lower else 1
            if best is None or rank > best[0]:
                best = (rank, int(raw_pid), name_str, exe_path)
        proc = None
        rows = None
        wmi = None
        if best is not None:
            return (best[1], best[2], best[3])
    except Exception as exc:
        logger.debug("WMI 游戏进程探测不可用（已跳过）：%s", exc)
    finally:
        if com_initialized:
            try:
                import pythoncom as _pythoncom

                _pythoncom.CoUninitialize()
            except Exception as exc:
                logger.debug("COM 反初始化跳过：%s", exc)
    return None


def _parse_launcher_binding_file(binding_file: Path) -> list[Path]:
    """只读解析官方启动器 game_install_binding.conf.dat 首行 JSON 中的安装目录。"""
    try:
        safe_file = reject_unsafe_path(binding_file, allow_missing=False).resolve()
        if not safe_file.is_file() or safe_file.stat().st_size > 65_536:
            return []
        first_line = safe_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
        if not first_line:
            return []
        parsed = json.loads(first_line)
    except (OSError, IndexError, ValueError, PathSecurityError):
        return []

    entries = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    roots: list[Path] = []
    seen: set[Path] = set()
    # 官方 CN 启动器实测字段名为 SilverPalacerPath，同时兼容标准拼写与通用字段名
    path_keys = ("SilverPalacerPath", "SilverPalacePath", "gamePath", "installPath")
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for key in path_keys:
            raw_val = entry.get(key)
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            cand = Path(raw_val.strip())
            if not _is_safe_game_dir(cand):
                continue
            resolved = cand.resolve()
            if resolved not in seen:
                seen.add(resolved)
                roots.append(resolved)
    return roots


def _discover_install_roots_from_launcher_binding(
    *,
    roaming_appdata_roots: Sequence[Path] | None = None,
) -> list[Path]:
    """从官方启动器只读配置（%APPDATA%/SilverPalaceLauncher*/game_install_binding.conf.dat）定位游戏目录。"""
    if roaming_appdata_roots is not None:
        bases = list(roaming_appdata_roots)
    else:
        appdata = os.environ.get("APPDATA")
        bases = [Path(appdata)] if appdata else []

    roots: list[Path] = []
    seen: set[Path] = set()
    for base in bases:
        try:
            safe_base = reject_unsafe_path(base, allow_missing=True)
        except PathSecurityError:
            continue
        if not safe_base.is_dir() or is_link_or_junction(safe_base):
            continue
        for launcher_dir in sorted(safe_base.glob("SilverPalaceLauncher*")):
            if not launcher_dir.is_dir() or is_link_or_junction(launcher_dir):
                continue
            binding = launcher_dir / "game_install_binding.conf.dat"
            if not binding.is_file() or is_link_or_junction(binding):
                continue
            for root in _parse_launcher_binding_file(binding):
                if root not in seen:
                    seen.add(root)
                    roots.append(root)
    return roots


def _resolve_game_executable_in_root(game_root: Path) -> Path:
    """在已知游戏根目录中查找官方 UE5 主体程序或启动入口（仅路径存在性判断）。"""
    preferred = (
        game_root / "SilverPalace" / "Binaries" / "Win64" / "SilverPalaceClient-Win64-Shipping.exe",
        game_root / "SilverPalaceClient.exe",
    )
    for cand in preferred:
        if cand.is_file() and not is_link_or_junction(cand):
            return cand.resolve()
    return game_root.resolve()


def _scan_cache_files_in_dirs(
    search_dirs: Sequence[Path],
    api_profile: ApiProfileConfig,
    *,
    fallback_root: Path,
) -> tuple[Path, list[DiscoveredCacheFile]]:
    """对候选目录集合执行统一去重缓存扫描并返回最佳目标目录与按优先级排序的缓存清单。"""
    all_files: list[DiscoveredCacheFile] = []
    seen_paths: set[Path] = set()
    file_owner_dir: dict[Path, Path] = {}

    for directory in search_dirs:
        try:
            discovered = discover_candidate_cache_files(
                directory,
                api_profile,
                include_heuristics=True,
            )
        except CacheExtractionError:
            continue
        for item in discovered:
            resolved = item.path.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            all_files.append(item)
            file_owner_dir[resolved] = directory

    all_files.sort(
        key=lambda item: (
            item.path.name.lower() == "history",
            item.path.name.lower() in {"data_1", "data_2", "data_3"},
            item.mtime,
        ),
        reverse=True,
    )
    if all_files:
        cache_target = file_owner_dir.get(all_files[0].path.resolve(), fallback_root)
    else:
        cache_target = fallback_root
    return cache_target, all_files


def locate_game_cache_from_window(
    api_profile: ApiProfileConfig,
    *,
    window_provider: WindowProvider | None = None,
    local_appdata_roots: Sequence[Path] | None = None,
    launcher_binding_roots: Sequence[Path] | None = None,
    current_project_root: Path | None = None,
) -> GameWindowLocateResult | None:
    """检测《白银之城》运行窗口或官方启动器绑定目录，并自动定位 WebView/日志缓存文件。

    全程仅调用系统顶层窗口枚举、只读 WMI 查询与用户目录只读配置解析，
    绝不打开游戏进程句柄、绝不读取进程内存；兼容游戏以管理员权限运行的场景。
    """
    provider = window_provider or enumerate_visible_windows
    windows = list(provider())

    ignored_pids = frozenset(pid for pid in (os.getpid(), os.getppid()) if pid > 0)
    title_keywords = api_profile.cache_discovery.window_title_keywords
    process_keywords = api_profile.cache_discovery.process_name_keywords

    scored: list[tuple[int, VisibleWindowInfo]] = []
    for win in windows:
        score = _score_game_window(
            win,
            title_keywords=title_keywords,
            process_keywords=process_keywords,
            ignored_pids=ignored_pids,
            current_project_root=current_project_root,
        )
        if score > 0:
            scored.append((score, win))

    if scored:
        scored.sort(key=lambda item: item[0], reverse=True)
        best_win = scored[0][1]
        if best_win.executable_path is not None:
            game_root, search_dirs = _infer_game_root_and_search_dirs(
                best_win.executable_path,
                process_keywords=process_keywords,
                local_appdata_roots=local_appdata_roots,
            )
            cache_target, all_files = _scan_cache_files_in_dirs(
                search_dirs,
                api_profile,
                fallback_root=game_root,
            )
            return GameWindowLocateResult(
                window_title=best_win.title,
                pid=best_win.pid,
                executable_path=best_win.executable_path,
                game_root=game_root,
                cache_target_path=cache_target,
                cache_files=tuple(all_files),
                searched_dirs=tuple(search_dirs),
            )

    # 兜底链路（兼容游戏以管理员提权运行时 WMI ExecutablePath 为空，或刚关闭游戏后导入的场景）：
    # 仅真实桌面探测（window_provider is None）或显式注入 launcher_binding_roots 时启用。
    if window_provider is not None and launcher_binding_roots is None:
        return None

    running_proc = (
        _query_running_game_process_via_wmi(process_keywords) if window_provider is None else None
    )
    install_roots = _discover_install_roots_from_launcher_binding(
        roaming_appdata_roots=launcher_binding_roots
    )
    if running_proc is not None and running_proc[2] is not None:
        proc_root, _ = _infer_game_root_and_search_dirs(
            running_proc[2],
            process_keywords=process_keywords,
            local_appdata_roots=local_appdata_roots,
        )
        if proc_root not in install_roots:
            install_roots.insert(0, proc_root)

    if not install_roots:
        return None

    game_root = install_roots[0]
    exe_path = (
        running_proc[2]
        if (running_proc is not None and running_proc[2] is not None)
        else _resolve_game_executable_in_root(game_root)
    )
    _, inferred_dirs = _infer_game_root_and_search_dirs(
        exe_path,
        process_keywords=process_keywords,
        local_appdata_roots=local_appdata_roots,
    )
    fallback_search_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    # 兼容同时安装国服与国际服：优先已运行目录，并纳入全部启动器目录按缓存时间择优
    all_candidates: list[Path] = []
    for root_item in install_roots:
        all_candidates.extend((root_item, root_item / "SilverPalace"))
    all_candidates.extend(inferred_dirs)
    for cand in all_candidates:
        try:
            safe_d = reject_unsafe_path(cand, allow_missing=False).resolve()
        except PathSecurityError:
            continue
        if safe_d.is_dir() and safe_d not in seen_dirs:
            seen_dirs.add(safe_d)
            fallback_search_dirs.append(safe_d)

    cache_target, all_files = _scan_cache_files_in_dirs(
        fallback_search_dirs,
        api_profile,
        fallback_root=game_root,
    )
    pid = running_proc[0] if running_proc is not None else 0
    window_title = (
        f"白银之城 ({running_proc[1]} · 启动器目录定位)"
        if running_proc is not None
        else "白银之城（官方启动器绑定目录）"
    )
    return GameWindowLocateResult(
        window_title=window_title,
        pid=pid,
        executable_path=exe_path,
        game_root=game_root,
        cache_target_path=cache_target,
        cache_files=tuple(all_files),
        searched_dirs=tuple(fallback_search_dirs),
    )
