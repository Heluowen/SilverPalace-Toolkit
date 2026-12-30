"""FluentWindow 主窗口：承载《白银之城》液银双主题、快捷主题切换与八大功能页面。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QColor, QResizeEvent, QShowEvent
from PySide6.QtWidgets import QScrollArea, QWidget
from qfluentwidgets import FluentIcon, FluentWindow, NavigationItemPosition

from silver_palace import APP_NAME, __version__
from silver_palace.ui.pages.analytics import GachaAnalyticsInterface
from silver_palace.ui.pages.codex import CodexInterface
from silver_palace.ui.pages.collector import CollectorInterface
from silver_palace.ui.pages.dashboard import DashboardInterface
from silver_palace.ui.pages.history import HistoryInterface
from silver_palace.ui.pages.luck_report import LuckReportInterface
from silver_palace.ui.pages.schedule import ScheduleInterface
from silver_palace.ui.pages.settings import SettingsInterface
from silver_palace.ui.safe_text import enforce_plain_text_labels
from silver_palace.ui.scaling import ThemeMode
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import DARK_PALETTE, LIGHT_PALETTE
from silver_palace.ui.widgets.ambient_bg import SilverMistBackdrop
from silver_palace.ui.win_icon import (
    apply_windows_taskbar_icon,
    destroy_windows_icons,
    load_app_qicon,
)


class MainWindow(FluentWindow):  # type: ignore[misc]
    """《白银之城》侦探手账主窗口。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state

        self.setWindowTitle(f"{APP_NAME} v{__version__} — 白银之城侦探手账")
        self.resize(1160, 760)
        self.setMinimumSize(900, 620)
        self._win32_icon_handles: tuple[int, int] = (0, 0)
        self._closing: bool = False

        # 加载多尺寸《白银之城》液银火漆应用图标（.ico + .png 双重覆盖）
        app_icon = load_app_qicon(state.paths)
        if not app_icon.isNull():
            self.setWindowIcon(app_icon)

        # 锁定《白银之城》液银雾都蓝 (#0B111C) 与白银晨雾白 (#F1F5FA) 底色，避免非 Mica 泛白
        self.setMicaEffectEnabled(False)
        self.setCustomBackgroundColor(QColor(LIGHT_PALETTE.bg), QColor(DARK_PALETTE.bg))

        # 挂载底层《白银之城》动态氛围背景（缓转维多利亚银齿轮 + 液态白银星尘 + 呼吸雾光）
        self.ambient_bg = SilverMistBackdrop(palette=state.palette, parent=self)
        self.ambient_bg.setGeometry(self.rect())
        self.ambient_bg.lower()
        self.stackedWidget.setAutoFillBackground(False)
        self.stackedWidget.setStyleSheet("QFrame, QStackedWidget { background: transparent; }")

        # 八大独立功能页面（含 v1.1 图鉴百科与体力日程）
        self.dashboard_page = DashboardInterface(state, self)
        self.analytics_page = GachaAnalyticsInterface(state, self)
        self.luck_page = LuckReportInterface(state, self)
        self.collector_page = CollectorInterface(state, self)
        self.history_page = HistoryInterface(state, self)
        self.codex_page = CodexInterface(state, self)
        self.schedule_page = ScheduleInterface(state, self)
        self.settings_page = SettingsInterface(state, self)

        self._pages: dict[str, QWidget] = {
            "dashboard": self.dashboard_page,
            "analytics": self.analytics_page,
            "luck": self.luck_page,
            "collector": self.collector_page,
            "history": self.history_page,
            "codex": self.codex_page,
            "schedule": self.schedule_page,
            "settings": self.settings_page,
        }
        for page in self._pages.values():
            if isinstance(page, QScrollArea):
                page.viewport().setAutoFillBackground(False)

        self.addSubInterface(self.dashboard_page, FluentIcon.HOME, "总览手账")
        self.addSubInterface(self.analytics_page, FluentIcon.PIE_SINGLE, "破幕分析")
        self.addSubInterface(self.luck_page, FluentIcon.CERTIFICATE, "欧非档案")
        self.addSubInterface(self.collector_page, FluentIcon.SYNC, "记录同步")
        self.addSubInterface(self.history_page, FluentIcon.HISTORY, "破幕明细")
        self.addSubInterface(self.codex_page, FluentIcon.BOOK_SHELF, "图鉴百科")
        self.addSubInterface(self.schedule_page, FluentIcon.CALENDAR, "体力日程")

        # 底部区域：在「设置与数据」正上方新增一键黑白主题切换快捷按钮
        self.theme_toggle_item = self.navigationInterface.addItem(
            routeKey="theme_toggle_shortcut",
            icon=FluentIcon.BRIGHTNESS,
            text="切换浅色模式",
            onClick=self.toggle_theme,
            selectable=False,
            position=NavigationItemPosition.BOTTOM,
        )
        self.addSubInterface(
            self.settings_page,
            FluentIcon.SETTING,
            "设置与数据",
            position=NavigationItemPosition.BOTTOM,
        )

        self.navigationInterface.setExpandWidth(205)
        enforce_plain_text_labels(self)
        self.state.navigate_requested.connect(self.navigate_to)
        self.state.theme_changed.connect(self._on_theme_changed)
        self._on_theme_changed()

    def toggle_theme(self) -> None:
        """一键在雾都深色模式与白银浅色模式间切换。"""
        next_mode: ThemeMode = "light" if self.state.theme_mode == "dark" else "dark"
        self.state.set_theme(next_mode)

    def _on_theme_changed(self, *_: object) -> None:
        self.setCustomBackgroundColor(QColor(LIGHT_PALETTE.bg), QColor(DARK_PALETTE.bg))
        if hasattr(self, "backgroundColorAni"):
            self.backgroundColorAni.stop()
        target_bg = QColor(
            LIGHT_PALETTE.bg if self.state.theme_mode == "light" else DARK_PALETTE.bg
        )
        if hasattr(self, "setBackgroundColor"):
            self.setBackgroundColor(target_bg)
        self.ambient_bg.set_palette(self.state.palette)
        self.ambient_bg.lower()
        if self.state.theme_mode == "dark":
            self.theme_toggle_item.setIcon(FluentIcon.BRIGHTNESS)
            self.theme_toggle_item.setText("切换浅色模式")
        else:
            self.theme_toggle_item.setIcon(FluentIcon.CONSTRACT)
            self.theme_toggle_item.setText("切换深色模式")
        self.update()

    @property
    def page_keys(self) -> tuple[str, ...]:
        """返回已注册的页面路由键元组（用于冒烟与导航一致性校验）。"""
        return tuple(self._pages.keys())

    def navigate_to(self, route_key: str) -> None:
        """切换至指定页面路由。"""
        page = self._pages.get(route_key)
        if page is not None:
            self.switchTo(page)

    def _sync_windows_taskbar_icon(self) -> None:
        # L9：窗口已进入关闭流程或尚未显示时不再分配新的 Win32 HICON，杜绝竞态句柄泄漏
        if self._closing or not self.isVisible():
            return
        if self._win32_icon_handles != (0, 0):
            destroy_windows_icons(self._win32_icon_handles)
        self._win32_icon_handles = apply_windows_taskbar_icon(int(self.winId()), self.state.paths)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        # L10：顶层窗口最小化状态主动转发给底层动态背景与日程定时器，真正停止后台空转
        if event.type() == QEvent.Type.WindowStateChange:
            is_minimized = bool(self.windowState() & Qt.WindowState.WindowMinimized)
            if hasattr(self, "ambient_bg"):
                self.ambient_bg.set_window_minimized(is_minimized)
            if hasattr(self, "schedule_page"):
                self.schedule_page.set_window_minimized(is_minimized)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "ambient_bg"):
            self.ambient_bg.setGeometry(self.rect())
            self.ambient_bg.lower()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if hasattr(self, "ambient_bg"):
            self.ambient_bg.setGeometry(self.rect())
            self.ambient_bg.lower()
        if not self._closing and self._win32_icon_handles == (0, 0):
            self._sync_windows_taskbar_icon()
            # 下一事件循环帧补稳一次，防止无边框窗口初始化覆盖任务栏 HICON
            QTimer.singleShot(0, self._sync_windows_taskbar_icon)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self._closing = True
        self.ambient_bg.stop_animation()
        self.luck_page.shutdown_workers()
        self.collector_page.shutdown_workers()
        self.codex_page.shutdown_workers()
        self.schedule_page.shutdown_workers()
        self.settings_page.shutdown_workers()
        destroy_windows_icons(self._win32_icon_handles)
        self._win32_icon_handles = (0, 0)
        self.state.db.close()
        super().closeEvent(event)
