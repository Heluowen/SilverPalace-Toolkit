"""Windows 任务栏 AppUserModelID 注册与多尺寸 HICON (WM_SETICON) 绑定工具。"""

from __future__ import annotations

import ctypes
import sys
from typing import Final

from PySide6.QtGui import QIcon, QPixmap

from silver_palace.paths import AppPaths

WINDOWS_APP_USER_MODEL_ID: Final[str] = "SilverPalace.Toolkit.Desktop.1"

_IMAGE_ICON: Final[int] = 1
_LR_LOADFROMFILE: Final[int] = 0x00000010
_WM_SETICON: Final[int] = 0x0080
_ICON_SMALL: Final[int] = 0
_ICON_BIG: Final[int] = 1
_SM_CXICON: Final[int] = 11
_SM_CYICON: Final[int] = 12
_SM_CXSMICON: Final[int] = 49
_SM_CYSMICON: Final[int] = 50


def configure_windows_app_user_model_id(
    app_id: str = WINDOWS_APP_USER_MODEL_ID,
) -> bool:
    """在创建 QApplication 前声明独立 AppUserModelID，防止 Windows 任务栏归并显示 pythonw 图标。"""
    if sys.platform != "win32":
        return False
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        hr = int(shell32.SetCurrentProcessExplicitAppUserModelID(app_id))
        return hr >= 0
    except (AttributeError, OSError):
        return False


def load_app_qicon(paths: AppPaths) -> QIcon:
    """加载多尺寸《白银之城》应用图标（优先多帧 .ico，并补充 256px PNG 以适配高 DPI）。"""
    ico_path = paths.bundled_assets_dir / "app_icon.ico"
    png_path = paths.bundled_icons_dir / "app_icon.png"

    icon = QIcon()
    if ico_path.is_file():
        icon = QIcon(str(ico_path))
    if png_path.is_file():
        pm = QPixmap(str(png_path))
        if not pm.isNull():
            icon.addPixmap(pm)
    return icon


def apply_windows_taskbar_icon(hwnd: int, paths: AppPaths) -> tuple[int, int]:
    """向 Windows 原生窗口句柄显式下发 ICON_BIG / ICON_SMALL，修复无边框窗口任务栏无图标问题。

    返回 `(hicon_big, hicon_small)`；调用方应在窗口销毁时调用 `destroy_windows_icons` 释放句柄。
    """
    if sys.platform != "win32" or hwnd <= 0:
        return (0, 0)

    ico_path = paths.bundled_assets_dir / "app_icon.ico"
    if not ico_path.is_file():
        return (0, 0)

    try:
        user32 = ctypes.windll.user32
        user32.IsWindow.argtypes = [ctypes.c_void_p]
        user32.IsWindow.restype = ctypes.c_int
        if not user32.IsWindow(ctypes.c_void_p(hwnd)):
            return (0, 0)
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t

        cx_big = max(32, int(user32.GetSystemMetrics(_SM_CXICON)))
        cy_big = max(32, int(user32.GetSystemMetrics(_SM_CYICON)))
        cx_sm = max(16, int(user32.GetSystemMetrics(_SM_CXSMICON)))
        cy_sm = max(16, int(user32.GetSystemMetrics(_SM_CYSMICON)))

        h_big = int(
            user32.LoadImageW(None, str(ico_path), _IMAGE_ICON, cx_big, cy_big, _LR_LOADFROMFILE)
            or 0
        )
        h_small = int(
            user32.LoadImageW(None, str(ico_path), _IMAGE_ICON, cx_sm, cy_sm, _LR_LOADFROMFILE) or 0
        )

        if h_big:
            user32.SendMessageW(
                ctypes.c_void_p(hwnd), _WM_SETICON, _ICON_BIG, ctypes.c_void_p(h_big)
            )
        if h_small:
            user32.SendMessageW(
                ctypes.c_void_p(hwnd), _WM_SETICON, _ICON_SMALL, ctypes.c_void_p(h_small)
            )
        return (h_big, h_small)
    except (AttributeError, OSError):
        return (0, 0)


def destroy_windows_icons(handles: tuple[int, int]) -> None:
    """释放由 `apply_windows_taskbar_icon` 创建的原生 Win32 HICON 句柄。"""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        user32.DestroyIcon.argtypes = [ctypes.c_void_p]
        user32.DestroyIcon.restype = ctypes.c_int
        for handle in handles:
            if handle:
                user32.DestroyIcon(ctypes.c_void_p(handle))
    except (AttributeError, OSError):
        return
