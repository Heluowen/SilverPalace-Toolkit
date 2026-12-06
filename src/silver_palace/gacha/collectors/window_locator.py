"""纯只读游戏窗口探测与缓存路径自动定位器（基于系统窗口枚举与 WMI，零内存读取/零进程句柄）。"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from collections.abc import Callable, Sequence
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
        for proc in wmi.ExecQuery(query):
            raw_pid = getattr(proc, "ProcessId", None)
            raw_path = getattr(proc, "ExecutablePath", None)
            if raw_pid is None or not raw_path:
                continue
            pid_to_path[int(raw_pid)] = Path(str(raw_path))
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
    enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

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

        pid = ctypes.c_uint32(0)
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
    """判断目录是否为合法的游戏安装/数据目录（排除盘符根目录与系统通用父目录）。"""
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
        game_root = exe_dir.resolve() if exe_dir.is_dir() else exe_dir
        if _is_safe_game_dir(exe_dir):
            candidates.append(game_root)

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
        for hint in folder_hints:
            cand = base / hint
            if cand.is_dir() and not is_link_or_junction(cand):
                _push(cand)

    return game_root, search_dirs


def locate_game_cache_from_window(
    api_profile: ApiProfileConfig,
    *,
    window_provider: WindowProvider | None = None,
    local_appdata_roots: Sequence[Path] | None = None,
    current_project_root: Path | None = None,
) -> GameWindowLocateResult | None:
    """检测运行中的《白银之城》游戏窗口并自动定位游戏目录与 WebView/日志缓存文件。

    全程仅调用系统顶层窗口枚举与只读 WMI 查询，绝不打开游戏进程句柄、绝不读取进程内存。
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

    if not scored:
        return None

    scored.sort(key=lambda item: item[0], reverse=True)
    best_win = scored[0][1]
    if best_win.executable_path is None:
        return None

    game_root, search_dirs = _infer_game_root_and_search_dirs(
        best_win.executable_path,
        process_keywords=process_keywords,
        local_appdata_roots=local_appdata_roots,
    )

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

    all_files.sort(key=lambda item: item.mtime, reverse=True)

    if all_files:
        newest_owner = file_owner_dir.get(all_files[0].path.resolve(), game_root)
        cache_target = newest_owner
    else:
        cache_target = game_root

    return GameWindowLocateResult(
        window_title=best_win.title,
        pid=best_win.pid,
        executable_path=best_win.executable_path,
        game_root=game_root,
        cache_target_path=cache_target,
        cache_files=tuple(all_files),
        searched_dirs=tuple(search_dirs),
    )
