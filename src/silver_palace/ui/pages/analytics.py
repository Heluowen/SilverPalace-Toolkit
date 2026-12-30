"""破幕分析页（GachaAnalyticsInterface）：五池 Pivot、头像墙、出金条、QPainter 图表与离线规划器。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CheckBox, Pivot, PrimaryPushButton, SpinBox

from silver_palace.gacha.stats import plan_pulls
from silver_palace.models.schema import ALL_POOL_TYPES, PoolType
from silver_palace.ui.safe_text import enforce_plain_text_labels
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import (
    PoolProgressCard,
    PullSequenceBar,
    RosterWallWidget,
)
from silver_palace.ui.widgets.charts import PityHistogramChart, RarityPieChart


class GachaAnalyticsInterface(QScrollArea):
    """v1.0 破幕分析页面（零 matplotlib，原生 QPainter 图表 + 离线晶体规划器）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("analytics_interface")
        self._state = state
        self._selected_pool: PoolType = "limited_drama"

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(14)

        # 五大卡池 Pivot 导航栏
        self.pool_pivot = Pivot()
        for pool_type in ALL_POOL_TYPES:
            rule = self._state.bundle.rules.pools[pool_type]
            self.pool_pivot.addItem(
                routeKey=pool_type,
                text=rule.display_name.replace("&", "&&"),
                onClick=lambda _checked=False, pt=pool_type: self.select_pool(pt),
            )
        self.pool_pivot.setCurrentItem(self._selected_pool)
        root.addWidget(self.pool_pivot)

        # 选中池核心保底进度卡与完整性提示
        self._pool_card = PoolProgressCard("限时剧目")
        root.addWidget(self._pool_card)

        # 限定池（限时剧目 / 限时独白）专属：限定金真实消耗统计与「仅看限定 UP 金」筛选
        self._limited_stats_card = QFrame()
        self._limited_stats_card.setObjectName("VictoriaCard")
        lim_layout = QVBoxLayout(self._limited_stats_card)
        lim_layout.setContentsMargins(16, 12, 16, 12)
        lim_layout.setSpacing(6)
        lim_header = QHBoxLayout()
        self._limited_title_lbl = QLabel("限定金专项统计（按大保底真实消耗）")
        self._limited_title_lbl.setObjectName("SectionTitle")
        self.only_rate_up_chk = CheckBox("仅看限定 UP 金")
        self.only_rate_up_chk.setChecked(False)
        self.only_rate_up_chk.stateChanged.connect(self._refresh_view)
        lim_header.addWidget(self._limited_title_lbl)
        lim_header.addStretch(1)
        lim_header.addWidget(self.only_rate_up_chk)
        self.limited_summary_lbl = QLabel("")
        self.limited_summary_lbl.setObjectName("BodyText")
        self.limited_summary_lbl.setWordWrap(True)
        lim_layout.addLayout(lim_header)
        lim_layout.addWidget(self.limited_summary_lbl)
        root.addWidget(self._limited_stats_card)

        self._notes_label = QLabel("")
        self._notes_label.setObjectName("DangerText")
        self._notes_label.setWordWrap(True)
        self._notes_label.setVisible(False)
        root.addWidget(self._notes_label)

        # 双图并排：原生 QPainter 环形饼图 + 五星出金分布柱状图
        charts_row = QHBoxLayout()
        charts_row.setSpacing(12)
        self.pie_chart = RarityPieChart(palette=self._state.palette)
        self.hist_chart = PityHistogramChart(palette=self._state.palette)
        charts_row.addWidget(self.pie_chart, 1)
        charts_row.addWidget(self.hist_chart, 1)
        root.addLayout(charts_row)

        # 五星头像持有墙 + 彩色出金间隔序列条
        self._roster_wall = RosterWallWidget()
        self._sequence_bar = PullSequenceBar()
        root.addWidget(self._roster_wall)
        root.addWidget(self._sequence_bar)

        # 可折叠离线反应釜晶体抽数规划器
        planner_card = QFrame()
        planner_card.setObjectName("VictoriaCard")
        planner_layout = QVBoxLayout(planner_card)
        planner_layout.setContentsMargins(16, 14, 16, 14)
        planner_layout.setSpacing(10)

        planner_header = QHBoxLayout()
        planner_title = QLabel("抽数与晶体规划")
        planner_title.setObjectName("SectionTitle")
        self.planner_toggle = CheckBox("展开规划器")
        self.planner_toggle.setChecked(True)
        self.planner_toggle.stateChanged.connect(self._on_toggle_planner)
        planner_header.addWidget(planner_title)
        planner_header.addStretch(1)
        planner_header.addWidget(self.planner_toggle)
        planner_layout.addLayout(planner_header)

        self._planner_body = QWidget()
        body_layout = QVBoxLayout(self._planner_body)
        body_layout.setContentsMargins(0, 4, 0, 0)
        body_layout.setSpacing(10)

        form_grid = QGridLayout()
        form_grid.setSpacing(10)

        per_pull = self._state.bundle.rules.currency.per_pull
        self.currency_spin = SpinBox()
        self.currency_spin.setRange(0, 2_000_000)
        self.currency_spin.setSingleStep(per_pull)
        self.currency_spin.setValue(per_pull * 50)

        self.tickets_spin = SpinBox()
        self.tickets_spin.setRange(0, 5_000)
        self.tickets_spin.setValue(10)

        self.target_spin = SpinBox()
        self.target_spin.setRange(1, 10)
        self.target_spin.setValue(1)

        self.guaranteed_chk = CheckBox("已在大保底状态")
        self.calc_btn = PrimaryPushButton("计算抽数规划")
        self.calc_btn.clicked.connect(self.recalculate_plan)

        self._currency_label = QLabel("现有反应釜晶体：")
        self._tickets_label = QLabel("现有审视弹：")
        form_grid.addWidget(self._currency_label, 0, 0)
        form_grid.addWidget(self.currency_spin, 0, 1)
        form_grid.addWidget(self._tickets_label, 0, 2)
        form_grid.addWidget(self.tickets_spin, 0, 3)
        form_grid.addWidget(QLabel("目标五星数量："), 1, 0)
        form_grid.addWidget(self.target_spin, 1, 1)
        form_grid.addWidget(self.guaranteed_chk, 1, 2)
        form_grid.addWidget(self.calc_btn, 1, 3)

        self.plan_result_label = QLabel("点击上方按钮查看所需抽数与出货概率。")
        self.plan_result_label.setObjectName("BodyText")
        self.plan_result_label.setWordWrap(True)

        body_layout.addLayout(form_grid)
        body_layout.addWidget(self.plan_result_label)
        planner_layout.addWidget(self._planner_body)
        root.addWidget(planner_card)
        root.addStretch(1)

        # 绑定全局状态信号（reload_config_bundle 会紧接发射 data_refreshed，避免双重重建，L10）
        self._state.data_refreshed.connect(self._refresh_view)
        self._state.theme_changed.connect(self._apply_theme)

        self._apply_theme(refresh=False)
        enforce_plain_text_labels(self)
        self._refresh_view()

    def select_pool(self, pool_type: PoolType) -> None:
        self._selected_pool = pool_type
        self.pool_pivot.setCurrentItem(pool_type)
        self._refresh_view()

    def _on_toggle_planner(self) -> None:
        self._planner_body.setVisible(self.planner_toggle.isChecked())

    def _apply_theme(self, *_: object, refresh: bool = True) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self.pie_chart.set_palette(pal)
        self.hist_chart.set_palette(pal)
        if refresh:
            self._refresh_view()

    def _refresh_view(self, *_: object) -> None:
        pal = self._state.palette
        currency = self._state.bundle.rules.currency
        self.currency_spin.setSingleStep(currency.per_pull)
        self._currency_label.setText(f"现有{currency.name}：")
        self._tickets_label.setText(f"现有{currency.ticket_name_for(self._selected_pool)}：")
        stats = self._state.current_summary.pools[self._selected_pool]

        self._pool_card.update_stats(stats, pal)
        is_limited_pool = stats.hard_pity_resets_on == "rate_up_5star"
        self._limited_stats_card.setVisible(is_limited_pool)
        only_up = is_limited_pool and self.only_rate_up_chk.isChecked()
        if is_limited_pool:
            kind_name = "限定角色金" if self._selected_pool == "limited_drama" else "限定武器金"
            self._limited_title_lbl.setText(f"{kind_name}专项统计（中途歪常驻不重置大保底）")
            if stats.rate_up_5star_count > 0 and stats.avg_pulls_per_rate_up_5star is not None:
                self.limited_summary_lbl.setText(
                    f"{kind_name}：{stats.rate_up_5star_count} 个 · "
                    f"限定均抽：{stats.avg_pulls_per_rate_up_5star:.1f} 抽 · "
                    f"最欧 / 最非：{stats.best_rate_up_pulls} / {stats.worst_rate_up_pulls} 抽 · "
                    f"中途歪常驻：{stats.off_banner_5star_count} 个 · "
                    f"当前已垫：{stats.pity_5star_current}/{stats.hard_pity}"
                )
            else:
                self.limited_summary_lbl.setText(
                    f"{kind_name}：0 个 · "
                    f"中途歪常驻：{stats.off_banner_5star_count} 个（不重置大保底）· "
                    f"当前大保底已垫：{stats.pity_5star_current}/{stats.hard_pity} 抽"
                )

        if stats.notes:
            self._notes_label.setText(" · ".join(stats.notes))
            self._notes_label.setVisible(True)
        else:
            self._notes_label.setVisible(False)

        self.pie_chart.set_data(stats.count_5star, stats.count_4star, stats.count_3star)
        self.hist_chart.set_events(
            stats.gold_events,
            hard_pity=stats.hard_pity,
            hard_pity_resets_on=stats.hard_pity_resets_on,
            only_rate_up=only_up,
        )
        roster_events = (
            [ev for ev in stats.gold_events if ev.is_rate_up is True]
            if only_up
            else stats.gold_events
        )
        self._roster_wall.set_events(
            roster_events,
            bundle=self._state.bundle,
            paths=self._state.paths,
            palette=pal,
        )
        self._sequence_bar.set_events(
            stats.gold_events,
            hard_pity=stats.hard_pity,
            palette=pal,
            hard_pity_resets_on=stats.hard_pity_resets_on,
            only_rate_up=only_up,
        )
        self.guaranteed_chk.setChecked(stats.guaranteed_up_next)
        self.recalculate_plan()

    def recalculate_plan(self) -> None:
        stats = self._state.current_summary.pools[self._selected_pool]
        plan = plan_pulls(
            self._selected_pool,
            self._state.bundle.rules,
            current_currency=int(self.currency_spin.value()),
            tickets=int(self.tickets_spin.value()),
            current_pity=stats.pity_5star_current,
            target_copies=int(self.target_spin.value()),
            guaranteed_up_next=self.guaranteed_chk.isChecked(),
            already_pulled=stats.total_pulls,
        )
        ticket_name = self._state.bundle.rules.currency.ticket_name_for(self._selected_pool)
        if plan.remaining_pool_cap == 0:
            self.plan_result_label.setText(
                f"【{plan.display_name}】该池已达抽数上限（剩余 0 抽），无法继续抽取 · "
                f"达成概率 {plan.hit_probability * 100:.2f}%"
            )
            return
        cap_note = ""
        if (
            plan.remaining_pool_cap is not None
            and plan.remaining_pool_cap < plan.worst_case_pulls_needed
        ):
            cap_note = f" · 注意：该池剩余上限仅 {plan.remaining_pool_cap} 抽（不足以吃满保底）"
        self.plan_result_label.setText(
            f"【{plan.display_name}】已垫 {plan.current_pity} 抽 · "
            f"现有 {plan.total_available_pulls} 抽"
            f"（含 {plan.available_tickets} 枚{ticket_name}） · "
            f"保底最多需 {plan.worst_case_pulls_needed} 抽"
            f"（还差 {plan.pulls_shortfall_worst_case} 抽 / "
            f"{plan.currency_shortfall_worst_case:,} {plan.currency_name}） · "
            f"预计约 {plan.expected_pulls_needed:.1f} 抽 · "
            f"达成概率 {plan.hit_probability * 100:.2f}%{cap_note}"
        )
