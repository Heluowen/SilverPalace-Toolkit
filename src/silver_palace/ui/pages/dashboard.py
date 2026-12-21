"""总览手账页（DashboardInterface）：破幕 KPI、五池保底进度、快速账号切换与演示数据入口。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import ComboBox, PrimaryPushButton, PushButton

from silver_palace.gacha.collectors.file_io import FileIOError
from silver_palace.gacha.debut_backfill import build_debut_pool_notice
from silver_palace.models.database import DatabaseError
from silver_palace.models.schema import ALL_POOL_TYPES, PoolType
from silver_palace.ui.safe_text import SafeInfoBar as InfoBar
from silver_palace.ui.safe_text import enforce_plain_text_labels
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import (
    DebutPoolNoticeBanner,
    KpiCard,
    PoolProgressCard,
)


class DashboardInterface(QScrollArea):
    """v1.0 总览手账页面。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dashboard_interface")
        self._state = state
        self._syncing_combo = False

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(16)

        # 顶部新手池抽满隐藏预警横幅
        self._debut_notice_banner = DebutPoolNoticeBanner()
        root.addWidget(self._debut_notice_banner)

        # 《白银之城》液银侦探档案专属 Hero 横幅（上下两排防溢出，100%~200% DPI 均宽松优雅）
        header_card = QFrame()
        header_card.setObjectName("HeroBanner")
        header_vbox = QVBoxLayout(header_card)
        header_vbox.setContentsMargins(20, 16, 20, 14)
        header_vbox.setSpacing(12)

        top_brand_row = QHBoxLayout()
        top_brand_row.setSpacing(14)

        self._crest_lbl = QLabel()
        self._crest_lbl.setFixedSize(52, 52)
        self._crest_lbl.setStyleSheet("background: transparent; border: none;")
        app_icon_path = self._state.paths.bundled_icons_dir / "app_icon.png"
        if app_icon_path.is_file():
            crest_px = QPixmap(str(app_icon_path)).scaled(
                52,
                52,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._crest_lbl.setPixmap(crest_px)

        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        self._heading = QLabel("白银之城 · 侦探手账")
        self._heading.setObjectName("GoldHeading")
        self._wax_badge = QLabel("菲莉亚娜 3 年")
        self._wax_badge.setObjectName("WaxSealBadge")
        title_row.addWidget(self._heading)
        title_row.addWidget(self._wax_badge)
        title_row.addStretch(1)

        self._subtitle = QLabel("白银城破幕记录与保底档案")
        self._subtitle.setObjectName("MutedText")
        title_col.addLayout(title_row)
        title_col.addWidget(self._subtitle)

        top_brand_row.addWidget(self._crest_lbl)
        top_brand_row.addLayout(title_col, 1)

        action_bar = QHBoxLayout()
        action_bar.setSpacing(10)
        self.account_combo = ComboBox()
        self.account_combo.setMinimumWidth(240)
        self.account_combo.currentIndexChanged.connect(self._on_account_combo_changed)

        self.demo_btn = PrimaryPushButton("一键导入演示数据")
        self.demo_btn.clicked.connect(self._on_import_demo)

        self.goto_sync_btn = PushButton("前往记录同步")
        self.goto_sync_btn.clicked.connect(lambda: self._state.navigate_requested.emit("collector"))

        action_bar.addWidget(self.account_combo)
        action_bar.addWidget(self.demo_btn)
        action_bar.addWidget(self.goto_sync_btn)
        action_bar.addStretch(1)

        header_vbox.addLayout(top_brand_row)
        header_vbox.addLayout(action_bar)
        root.addWidget(header_card)

        # 6 枚核心破幕 KPI 卡（3x2 网格：总抽数/总五星/晶体/评级 + 限定角色金/限定武器金专项统计）
        kpi_grid = QGridLayout()
        kpi_grid.setSpacing(12)
        per_pull = self._state.bundle.rules.currency.per_pull
        self._kpi_pulls = KpiCard("累计破幕总抽数", "0", "全五池合并统计", accent="accent")
        self._kpi_five = KpiCard("五星总出货数", "0", "综合出金率 --", accent="gold")
        self._kpi_currency = KpiCard(
            "折合反应釜晶体", "0", f"每抽 {per_pull} 晶体", accent="purple"
        )
        self._kpi_luck = KpiCard("血统评级", "--", "点击欧非档案查看", accent="emerald")
        self._kpi_limited_char = KpiCard(
            "限定角色金（限时剧目）", "0 金", "暂无限定角色 · 垫 0/100", accent="gold"
        )
        self._kpi_limited_weapon = KpiCard(
            "限定武器金（限时独白）", "0 金", "暂无限定武器 · 垫 0/80", accent="accent"
        )

        kpi_grid.addWidget(self._kpi_pulls, 0, 0)
        kpi_grid.addWidget(self._kpi_five, 0, 1)
        kpi_grid.addWidget(self._kpi_currency, 1, 0)
        kpi_grid.addWidget(self._kpi_luck, 1, 1)
        kpi_grid.addWidget(self._kpi_limited_char, 2, 0)
        kpi_grid.addWidget(self._kpi_limited_weapon, 2, 1)
        root.addLayout(kpi_grid)

        # 五大卡池核心保底进度卡片网格
        pools_heading = QLabel("五大破幕卡池保底进度")
        pools_heading.setObjectName("SectionTitle")
        root.addWidget(pools_heading)

        pools_grid = QGridLayout()
        pools_grid.setSpacing(12)
        self._pool_cards: dict[PoolType, PoolProgressCard] = {}
        for idx, pool_type in enumerate(ALL_POOL_TYPES):
            rule = self._state.bundle.rules.pools[pool_type]
            card = PoolProgressCard(rule.display_name)
            self._pool_cards[pool_type] = card
            pools_grid.addWidget(card, idx // 2, idx % 2)
        root.addLayout(pools_grid)
        root.addStretch(1)

        # reload_config_bundle 会紧接触发 data_refreshed，无需重复绑定 config_reloaded（L10）
        self._state.accounts_changed.connect(self._refresh_accounts)
        self._state.current_account_changed.connect(self._sync_account_combo_selection)
        self._state.data_refreshed.connect(self._refresh_view)
        self._state.luck_updated.connect(self._refresh_luck_kpi)
        self._state.theme_changed.connect(self._apply_theme)
        self._state.sync_busy_changed.connect(self._on_sync_busy_changed)

        self._apply_theme()
        enforce_plain_text_labels(self)
        self._refresh_accounts()
        self._refresh_view()

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        for card in (
            self._kpi_pulls,
            self._kpi_five,
            self._kpi_currency,
            self._kpi_luck,
            self._kpi_limited_char,
            self._kpi_limited_weapon,
        ):
            card.apply_palette(pal)
        self._refresh_view()

    def _refresh_accounts(self) -> None:
        self._syncing_combo = True
        try:
            self.account_combo.clear()
            accounts = self._state.list_accounts()
            current_id = self._state.current_account.id if self._state.current_account else None
            selected_idx = -1
            for idx, acct in enumerate(accounts):
                label = f"{acct.nickname} ({acct.region.upper()} · {acct.uid})"
                self.account_combo.addItem(label, userData=acct.id)
                if acct.id == current_id:
                    selected_idx = idx
            if not accounts:
                self.account_combo.addItem("暂无账号（可导入演示数据）", userData=None)
                self.account_combo.setCurrentIndex(0)
            elif selected_idx >= 0:
                self.account_combo.setCurrentIndex(selected_idx)
        finally:
            self._syncing_combo = False

    def _sync_account_combo_selection(self, *_: object) -> None:
        current_id = self._state.current_account.id if self._state.current_account else None
        self._syncing_combo = True
        try:
            for idx in range(self.account_combo.count()):
                if self.account_combo.itemData(idx) == current_id:
                    self.account_combo.setCurrentIndex(idx)
                    break
        finally:
            self._syncing_combo = False

    def _refresh_luck_kpi(self, *_: object) -> None:
        luck = self._state.current_luck
        if luck is not None:
            self._kpi_luck.set_content(f"{luck.grade} · {luck.composite_score:.1f}", luck.title)

    def _on_sync_busy_changed(self, busy: bool) -> None:
        # M16：数据同步进行期间暂时锁定账号切换与演示导入，防止跨账号写库竞态
        self.account_combo.setEnabled(not busy)
        self.demo_btn.setEnabled(not busy)

    def _on_account_combo_changed(self, index: int) -> None:
        if self._syncing_combo or index < 0:
            return
        if self._state.is_sync_busy:
            self._sync_account_combo_selection()
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再切换账号。",
                parent=self,
            )
            return
        acct_id = self.account_combo.itemData(index)
        if isinstance(acct_id, int):
            self._state.select_account(acct_id)

    def _on_import_demo(self) -> None:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再导入演示数据。",
                parent=self,
            )
            return
        try:
            res = self._state.import_demo_records()
        except (FileIOError, DatabaseError, ValueError, OSError) as exc:
            InfoBar.error(title="导入演示数据失败", content=str(exc), parent=self, duration=4500)
            return
        InfoBar.success(
            title="演示数据已就绪",
            content=f"新增 {res.inserted_count} 条记录（跳过重复 {res.skipped_count} 条）。",
            parent=self,
            duration=2500,
        )

    def _refresh_view(self, *_: object) -> None:
        pal = self._state.palette
        summary = self._state.current_summary
        debut_rule = self._state.bundle.rules.pools["debut_drama"]
        debut_max = debut_rule.max_pulls or debut_rule.hard_pity
        debut_msg = build_debut_pool_notice(
            summary.pools["debut_drama"].total_pulls,
            max_pulls=debut_max,
        )
        self._debut_notice_banner.update_notice(debut_msg, pal)

        self._kpi_pulls.set_content(
            f"{summary.total_pulls:,}",
            f"4★ {summary.total_4star} · 3★ {summary.total_3star}",
        )
        rate_str = (
            f"综合出金率 {(summary.total_5star / summary.total_pulls) * 100:.2f}%"
            if summary.total_pulls > 0
            else "尚无破幕记录"
        )
        self._kpi_five.set_content(f"{summary.total_5star}", rate_str)
        self._kpi_currency.set_content(
            f"{summary.estimated_currency_spent:,}",
            f"{summary.currency_name}（{summary.currency_per_pull}/抽）",
        )

        luck = self._state.current_luck
        if luck is not None:
            self._kpi_luck.set_content(f"{luck.grade} · {luck.composite_score:.1f}", luck.title)
        elif summary.total_pulls > 0:
            # H17：由欧非页后台 LuckWorker 异步评估后经 luck_updated 信号回填，杜绝主线程同步阻塞
            self._kpi_luck.set_content("评估中…", "后台计算血统评级")
        else:
            self._kpi_luck.set_content("--", "导入记录后自动评定")

        limited_kpi_specs: tuple[tuple[KpiCard, PoolType, str], ...] = (
            (self._kpi_limited_char, "limited_drama", "限定角色"),
            (self._kpi_limited_weapon, "limited_monologue", "限定武器"),
        )
        for kpi_card, pool_key, label in limited_kpi_specs:
            ps = summary.pools[pool_key]
            if ps.rate_up_5star_count > 0 and ps.avg_pulls_per_rate_up_5star is not None:
                off_note = (
                    f" · 歪常驻 {ps.off_banner_5star_count}"
                    if ps.off_banner_5star_count > 0
                    else ""
                )
                sub = (
                    f"均抽 {ps.avg_pulls_per_rate_up_5star:.1f} 抽{off_note} · "
                    f"垫 {ps.pity_5star_current}/{ps.hard_pity}"
                )
            elif ps.off_banner_5star_count > 0:
                sub = (
                    f"歪常驻 {ps.off_banner_5star_count}（不重置大保底）· "
                    f"垫 {ps.pity_5star_current}/{ps.hard_pity}"
                )
            else:
                sub = f"暂无{label} · 垫 {ps.pity_5star_current}/{ps.hard_pity}"
            kpi_card.set_content(f"{ps.rate_up_5star_count} 金", sub)

        for pool_type, card in self._pool_cards.items():
            card.update_stats(summary.pools[pool_type], pal)
