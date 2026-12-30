"""全局桌面应用状态管理与跨页 Qt 信号总线（AppState）。"""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from silver_palace.config_loader import ConfigBundle, load_config_bundle
from silver_palace.gacha.collectors.file_io import FileImportSummary, import_demo_data
from silver_palace.gacha.luck_engine import DEFAULT_SIMULATIONS, LuckReport, evaluate_luck
from silver_palace.gacha.stats import AccountGachaSummary, compute_all_pools_stats
from silver_palace.models.database import Database
from silver_palace.models.schema import Account, GachaRecord
from silver_palace.paths import AppPaths
from silver_palace.ui.scaling import (
    ThemeMode,
    load_bootstrap_settings,
    save_bootstrap_settings,
)
from silver_palace.ui.theme import VictoriaPalette, apply_fluent_theme, get_palette


class AppState(QObject):
    """集中持有路径、配置、数据库连接、当前账号与缓存统计，经信号驱动全部 8 大页面同步。"""

    accounts_changed = Signal()
    current_account_changed = Signal(object)
    data_refreshed = Signal()
    roster_changed = Signal()
    schedule_changed = Signal()
    luck_updated = Signal(object)
    config_reloaded = Signal()
    theme_changed = Signal(str)
    navigate_requested = Signal(str)
    sync_busy_changed = Signal(bool)

    def __init__(
        self,
        *,
        paths: AppPaths,
        db: Database,
        bundle: ConfigBundle,
        theme_mode: ThemeMode = "dark",
        scale_factor: float = 1.0,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.paths = paths
        self.db = db
        self.bundle = bundle
        self._theme_mode: ThemeMode = theme_mode
        self._scale_factor: float = scale_factor
        self._palette: VictoriaPalette = get_palette(theme_mode)

        self._current_account: Account | None = None
        self._current_records: list[GachaRecord] = []
        self._current_summary: AccountGachaSummary = compute_all_pools_stats([], bundle.rules)
        self._current_luck: LuckReport | None = None
        self._sync_busy: bool = False

        # 初始化时尝试恢复上次选中的账号，若无则取首个已有账号
        self._restore_initial_account()

    @property
    def theme_mode(self) -> ThemeMode:
        return self._theme_mode

    @property
    def palette(self) -> VictoriaPalette:
        return self._palette

    @property
    def scale_factor(self) -> float:
        return self._scale_factor

    @property
    def current_account(self) -> Account | None:
        return self._current_account

    @property
    def current_records(self) -> list[GachaRecord]:
        return list(self._current_records)

    @property
    def current_summary(self) -> AccountGachaSummary:
        return self._current_summary

    @property
    def current_luck(self) -> LuckReport | None:
        return self._current_luck

    @property
    def is_sync_busy(self) -> bool:
        """当前是否有正在运行的数据采集/代理停止同步任务（M16 跨页并发保护）。"""
        return self._sync_busy

    def set_sync_busy(self, busy: bool) -> None:
        """设置全局同步忙碌状态并广播给账号切换/恢复备份等敏感入口。"""
        flag = bool(busy)
        if self._sync_busy != flag:
            self._sync_busy = flag
            self.sync_busy_changed.emit(flag)

    def _restore_initial_account(self) -> None:
        accounts = self.db.list_accounts()
        if not accounts:
            self._current_account = None
            self._current_records = []
            self._current_summary = compute_all_pools_stats([], self.bundle.rules)
            self._current_luck = None
            return

        saved_id = self.db.get_setting("last_account_id")
        target = next((a for a in accounts if a.id == saved_id), accounts[0])
        self._set_account_internal(target, emit=False)

    def _set_account_internal(self, account: Account | None, *, emit: bool) -> None:
        self._current_account = account
        if account is not None and account.id is not None:
            self.db.set_setting("last_account_id", account.id)
            self._current_records = self.db.list_records(account.id)
        else:
            self._current_records = []
        self._current_summary = compute_all_pools_stats(self._current_records, self.bundle.rules)
        self._current_luck = None
        if emit:
            self.current_account_changed.emit(self._current_account)
            self.data_refreshed.emit()

    def list_accounts(self) -> list[Account]:
        return self.db.list_accounts()

    def select_account(self, account_id: int | None) -> None:
        if account_id is None:
            self._set_account_internal(None, emit=True)
            return
        acct = self.db.get_account(account_id)
        self._set_account_internal(acct, emit=True)

    def refresh_accounts_and_data(self, *, preferred_account_id: int | None = None) -> None:
        """重新拉取账号列表与当前账号数据并通知所有页面刷新。"""
        accounts = self.db.list_accounts()
        target: Account | None = None
        if preferred_account_id is not None:
            target = next((a for a in accounts if a.id == preferred_account_id), None)
        if target is None and self._current_account is not None:
            target = next((a for a in accounts if a.id == self._current_account.id), None)
        if target is None and accounts:
            target = accounts[0]

        self._set_account_internal(target, emit=False)
        self.accounts_changed.emit()
        self.current_account_changed.emit(self._current_account)
        self.data_refreshed.emit()

    def refresh_current_data(self) -> None:
        """仅刷新当前账号记录、统计与清空旧欧非缓存。"""
        if self._current_account is not None and self._current_account.id is not None:
            self._current_records = self.db.list_records(self._current_account.id)
        else:
            self._current_records = []
        self._current_summary = compute_all_pools_stats(self._current_records, self.bundle.rules)
        self._current_luck = None
        self.data_refreshed.emit()

    def notify_roster_changed(self) -> None:
        """通知图鉴百科等视图刷新非抽卡持有补录状态。"""
        self.roster_changed.emit()

    def notify_schedule_changed(self) -> None:
        """通知体力日程视图刷新体力锚点与清账清单状态。"""
        self.schedule_changed.emit()

    def ensure_luck_report(
        self,
        *,
        simulations: int = DEFAULT_SIMULATIONS,
        force: bool = False,
    ) -> LuckReport | None:
        """返回当前账号缓存的固定种子欧非报告；模拟次数变化或强制刷新时重新计算。"""
        acct = self._current_account
        if acct is None or acct.id is None:
            return None
        if (
            not force
            and self._current_luck is not None
            and self._current_luck.account_id == acct.id
            and self._current_luck.simulations == simulations
        ):
            return self._current_luck
        report = evaluate_luck(
            account_id=acct.id,
            records=self._current_records,
            rules_config=self.bundle.rules,
            rules_hash=self.bundle.rules_hash,
            simulations=simulations,
        )
        self._current_luck = report
        self.luck_updated.emit(report)
        return report

    def set_cached_luck_report(self, report: LuckReport) -> None:
        """接受后台 LuckWorker 算出的最新欧非报告并写入缓存。"""
        self._current_luck = report
        self.luck_updated.emit(report)

    def import_demo_records(self) -> FileImportSummary:
        """一键载入演示数据并自动切换至演示账号。"""
        summary = import_demo_data(self.db, self.paths, items_config=self.bundle.items)
        demo_acct = self.db.get_account_by_uid("100000001", region="cn")
        preferred_id = demo_acct.id if demo_acct is not None else None
        self.refresh_accounts_and_data(preferred_account_id=preferred_id)
        return summary

    def reload_config_bundle(self) -> ConfigBundle:
        """重新加载并校验静态配置包（含社区白名单覆盖）并广播刷新。"""
        self.bundle = load_config_bundle(self.paths, verify_content_hash=True)
        self._current_summary = compute_all_pools_stats(self._current_records, self.bundle.rules)
        self._current_luck = None
        self.config_reloaded.emit()
        self.data_refreshed.emit()
        return self.bundle

    def set_theme(self, mode: ThemeMode) -> None:
        """即时切换深浅维多利亚主题并持久化（同主题重复调用幂等忽略）。"""
        if self._theme_mode == mode:
            return
        self._theme_mode = mode
        self._palette = apply_fluent_theme(mode)
        save_bootstrap_settings(self.paths, theme=mode)
        self.theme_changed.emit(mode)

    def set_scale_factor(self, factor: float) -> float:
        """保存全局缩放档位（下次启动通过 QT_SCALE_FACTOR 生效）。"""
        updated = save_bootstrap_settings(self.paths, scale_factor=factor)
        self._scale_factor = updated.scale_factor
        return updated.scale_factor

    def sync_bootstrap_from_disk(self) -> None:
        cfg = load_bootstrap_settings(self.paths)
        self._scale_factor = cfg.scale_factor
        self._theme_mode = cfg.theme
        self._palette = get_palette(cfg.theme)
