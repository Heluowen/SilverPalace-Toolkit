"""v1.0 FluentWindow 主窗口：承载维多利亚银金双主题与六大独立基础页面（零 v1.1/v1.2 依赖）。"""

from __future__ import annotations

from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import QWidget
from qfluentwidgets import FluentIcon, FluentWindow, NavigationItemPosition

from silver_palace import APP_NAME, __version__
from silver_palace.ui.pages.analytics import GachaAnalyticsInterface
from silver_palace.ui.pages.collector import CollectorInterface
from silver_palace.ui.pages.dashboard import DashboardInterface
from silver_palace.ui.pages.history import HistoryInterface
from silver_palace.ui.pages.luck_report import LuckReportInterface
from silver_palace.ui.pages.settings import SettingsInterface
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import DARK_PALETTE, LIGHT_PALETTE


class MainWindow(FluentWindow):  # type: ignore[misc]
    """《白银之城》侦探手账 v1.0 主窗口。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state

        self.setWindowTitle(f"{APP_NAME} v{__version__} — 白银之城侦探手账")
        self.resize(1160, 760)
        self.setMinimumSize(900, 620)
        # 锁定维多利亚雾都曜石深色 (#0D1017) 与羊皮纸浅色 (#F6F4EF) 底色，避免非 Mica 环境发白
        self.setMicaEffectEnabled(False)
        self.setCustomBackgroundColor(QColor(LIGHT_PALETTE.bg), QColor(DARK_PALETTE.bg))

        # v1.0 六大独立功能页面（不挂载任何 v1.1/v1.2 占位或依赖）
        self.dashboard_page = DashboardInterface(state, self)
        self.analytics_page = GachaAnalyticsInterface(state, self)
        self.luck_page = LuckReportInterface(state, self)
        self.collector_page = CollectorInterface(state, self)
        self.history_page = HistoryInterface(state, self)
        self.settings_page = SettingsInterface(state, self)

        self._pages: dict[str, QWidget] = {
            "dashboard": self.dashboard_page,
            "analytics": self.analytics_page,
            "luck": self.luck_page,
            "collector": self.collector_page,
            "history": self.history_page,
            "settings": self.settings_page,
        }

        self.addSubInterface(self.dashboard_page, FluentIcon.HOME, "总览手账")
        self.addSubInterface(self.analytics_page, FluentIcon.PIE_SINGLE, "破幕分析")
        self.addSubInterface(self.luck_page, FluentIcon.CERTIFICATE, "欧非档案")
        self.addSubInterface(self.collector_page, FluentIcon.SYNC, "记录同步")
        self.addSubInterface(self.history_page, FluentIcon.HISTORY, "破幕明细")
        self.addSubInterface(
            self.settings_page,
            FluentIcon.SETTING,
            "设置与数据",
            position=NavigationItemPosition.BOTTOM,
        )

        self.navigationInterface.setExpandWidth(200)
        self.state.navigate_requested.connect(self.navigate_to)
        self.state.theme_changed.connect(self._on_theme_changed)
        self._on_theme_changed()

    def _on_theme_changed(self, *_: object) -> None:
        self.setCustomBackgroundColor(QColor(LIGHT_PALETTE.bg), QColor(DARK_PALETTE.bg))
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

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self.collector_page.shutdown_workers()
        self.state.db.close()
        super().closeEvent(event)
