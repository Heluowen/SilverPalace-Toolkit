"""体力与日程页（ScheduleInterface）：双体力池实时推算、跨时区重置倒计时与日周清账清单。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import cast

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CheckBox, ComboBox, LineEdit, PrimaryPushButton, PushButton, SpinBox

from silver_palace.config_loader import StaminaPoolRule
from silver_palace.models.database import DatabaseError
from silver_palace.models.schema import ChecklistCategory, StaminaPoolState
from silver_palace.schedule.stamina_engine import (
    EvaluatedChecklistItem,
    ServerCycleSnapshot,
    StaminaProjection,
    adjust_stamina_value,
    compute_server_cycles,
    compute_stamina_projection,
    evaluate_checklist,
    format_duration_cn,
)
from silver_palace.ui.safe_text import SafeInfoBar as InfoBar
from silver_palace.ui.safe_text import enforce_plain_text_labels, make_plain_label
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import VictoriaPalette, build_page_qss
from silver_palace.ui.widgets.cards import _SmoothProgressBar


class _StaminaPoolCard(QFrame):
    """单个体力池（活力 / 闲暇时间）的维多利亚液银风格实时推算与快捷校准卡片。"""

    def __init__(
        self,
        rule: StaminaPoolRule,
        *,
        on_set_value: Callable[[str, int], bool],
        on_adjust_delta: Callable[[str, int], bool],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("StaminaCard")
        self.pool_key = rule.pool_key
        self._rule = rule
        self._on_set_value = on_set_value
        self._on_adjust_delta = on_adjust_delta
        self._last_style_key: tuple[str, str, str] | None = None
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        head = QHBoxLayout()
        self.title_lbl = make_plain_label(rule.display_name)
        self.title_lbl.setObjectName("SectionTitle")
        self.rate_badge_lbl = make_plain_label(
            f"每 {rule.regen_minutes} 分钟 +1 · 上限 {rule.max_value}"
        )
        self.rate_badge_lbl.setObjectName("SilverTagBadge")
        head.addWidget(self.title_lbl)
        head.addStretch(1)
        head.addWidget(self.rate_badge_lbl)
        root.addLayout(head)

        # 大字数值与剩余可刷次数
        val_row = QHBoxLayout()
        val_row.setSpacing(6)
        self.value_lbl = make_plain_label("0")
        self.max_lbl = make_plain_label(f"/ {rule.max_value}")
        self.max_lbl.setObjectName("MutedText")
        self.stage_lbl = make_plain_label(f"可刷 0 次（{rule.stage_cost}/次）")
        self.stage_lbl.setObjectName("SilverTagBadge")
        val_row.addWidget(self.value_lbl)
        val_row.addWidget(self.max_lbl, 0, Qt.AlignmentFlag.AlignBottom)
        val_row.addStretch(1)
        val_row.addWidget(self.stage_lbl)
        root.addLayout(val_row)

        self.progress_bar = _SmoothProgressBar()
        self.progress_bar.setFixedHeight(10)
        root.addWidget(self.progress_bar)

        # 独立倒计时状态条
        self.status_strip = QFrame()
        self.status_strip.setObjectName("StaminaStatusStrip")
        strip_layout = QVBoxLayout(self.status_strip)
        strip_layout.setContentsMargins(12, 8, 12, 8)
        strip_layout.setSpacing(2)
        self.countdown_lbl = make_plain_label("尚未校准（请在下方输入游戏内当前数值）")
        self.countdown_lbl.setObjectName("BodyText")
        self.countdown_lbl.setWordWrap(True)
        self.desc_lbl = make_plain_label(rule.description)
        self.desc_lbl.setObjectName("MutedText")
        self.desc_lbl.setWordWrap(True)
        strip_layout.addWidget(self.countdown_lbl)
        strip_layout.addWidget(self.desc_lbl)
        root.addWidget(self.status_strip)

        # 校准行
        ctrl_row_top = QHBoxLayout()
        ctrl_row_top.setSpacing(8)
        lbl_curr = make_plain_label("当前数值")
        lbl_curr.setObjectName("MutedText")
        self.input_spin = SpinBox()
        self.input_spin.setRange(0, 9999)
        self.input_spin.setValue(0)
        self.input_spin.setFixedWidth(120)
        self.calibrate_btn = PrimaryPushButton("校准当前值")
        self.calibrate_btn.clicked.connect(self._emit_set)
        ctrl_row_top.addWidget(lbl_curr)
        ctrl_row_top.addWidget(self.input_spin)
        ctrl_row_top.addWidget(self.calibrate_btn)
        ctrl_row_top.addStretch(1)
        root.addLayout(ctrl_row_top)

        # 快捷消耗 / 补给行
        ctrl_row_quick = QHBoxLayout()
        ctrl_row_quick.setSpacing(8)
        self.sub_one_btn = PushButton(f"-{rule.stage_cost}")
        self.sub_one_btn.clicked.connect(partial(self._emit_delta, -rule.stage_cost))
        self.sub_two_btn = PushButton(f"-{rule.stage_cost * 2}")
        self.sub_two_btn.clicked.connect(partial(self._emit_delta, -(rule.stage_cost * 2)))
        safe_refill_name = rule.refill_item_name.strip().replace("&", "&&")
        refill_label = (
            f"+{rule.refill_item_amount} {safe_refill_name}"
            if safe_refill_name
            else f"+{rule.refill_item_amount}"
        )
        self.refill_btn = PushButton(refill_label)
        self.refill_btn.clicked.connect(partial(self._emit_delta, rule.refill_item_amount))

        ctrl_row_quick.addWidget(self.sub_one_btn)
        ctrl_row_quick.addWidget(self.sub_two_btn)
        ctrl_row_quick.addWidget(self.refill_btn)
        ctrl_row_quick.addStretch(1)
        root.addLayout(ctrl_row_quick)

        enforce_plain_text_labels(self)

    def _emit_set(self, _checked: bool = False) -> None:
        self._on_set_value(self.pool_key, int(self.input_spin.value()))

    def _emit_delta(self, delta: int, _checked: bool = False) -> None:
        self._on_adjust_delta(self.pool_key, delta)

    def update_projection(
        self,
        proj: StaminaProjection,
        palette: VictoriaPalette,
        *,
        sync_spin: bool = False,
        enabled: bool = True,
    ) -> None:
        accent_color = (
            palette.crimson
            if proj.overflow_warning
            else (palette.gold if proj.pool_key == "vitality" else palette.accent)
        )
        status_kind = (
            "uninit"
            if not proj.has_anchor
            else ("capped" if proj.is_capped else ("warn" if proj.overflow_warning else "normal"))
        )
        style_key = (palette.mode, accent_color, status_kind)
        if style_key != self._last_style_key:
            self._last_style_key = style_key
            card_rgba = (
                "rgba(18, 28, 45, 222)" if palette.mode == "dark" else "rgba(255, 255, 255, 232)"
            )
            strip_bg = (
                "rgba(12, 20, 34, 170)" if palette.mode == "dark" else "rgba(241, 246, 252, 220)"
            )
            self.setStyleSheet(
                f"QFrame#StaminaCard {{"
                f" background-color: {card_rgba};"
                f" border: 1px solid {palette.border};"
                f" border-top: 2px solid {accent_color};"
                f" border-radius: 12px;"
                f"}}"
                f"QFrame#StaminaStatusStrip {{"
                f" background-color: {strip_bg};"
                f" border: 1px solid {palette.border};"
                f" border-radius: 8px;"
                f"}}"
            )
            self.value_lbl.setStyleSheet(
                f"color: {accent_color}; background: transparent; border: none; "
                "font-size: 28px; font-weight: 700;"
            )
            if status_kind == "uninit":
                self.countdown_lbl.setStyleSheet(
                    f"color: {palette.muted}; background: transparent; border: none; "
                    "font-size: 12px;"
                )
            elif status_kind == "capped":
                self.countdown_lbl.setStyleSheet(
                    f"color: {palette.crimson}; background: transparent; border: none; "
                    "font-size: 12px; font-weight: 700;"
                )
            else:
                txt_color = palette.crimson if proj.overflow_warning else palette.silver
                self.countdown_lbl.setStyleSheet(
                    f"color: {txt_color}; background: transparent; border: none; "
                    "font-size: 12px; font-weight: 600;"
                )

        self.value_lbl.setText(str(proj.current_value))
        self.max_lbl.setText(f"/ {proj.max_value}")
        self.stage_lbl.setText(f"可刷 {proj.remaining_stages} 次（{proj.stage_cost}/次）")

        ratio = min(1.0, proj.current_value / max(1, proj.max_value))
        self.progress_bar.set_progress(ratio, accent_color, palette)

        if not proj.has_anchor:
            self.countdown_lbl.setText(proj.full_at_server_str)
        elif proj.is_capped:
            self.countdown_lbl.setText(f"已达上限 · {proj.full_at_server_str}（请尽快消耗防溢出）")
        else:
            next_s = format_duration_cn(proj.seconds_to_next_point)
            full_s = format_duration_cn(proj.seconds_to_full)
            prefix = "即将满溢 · " if proj.overflow_warning else ""
            self.countdown_lbl.setText(
                f"{prefix}下 1 点 {next_s} · 距回满 {full_s}（{proj.full_at_server_str}）"
            )

        if sync_spin and not self.input_spin.hasFocus():
            self.input_spin.setValue(proj.current_value)

        self.input_spin.setEnabled(enabled)
        for btn in (self.calibrate_btn, self.sub_one_btn, self.sub_two_btn, self.refill_btn):
            btn.setEnabled(enabled)


class ScheduleInterface(QScrollArea):
    """v1.1 体力推算与日周清账页面（按账号 server_timezone 自动跨日/跨周重置，零内存读取）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("schedule_interface")
        self._state = state
        self._pool_cards: dict[str, _StaminaPoolCard] = {}
        self._projections: dict[str, StaminaProjection] = {}
        self._stamina_states_cache: dict[str, StaminaPoolState] = {}
        self._cycle_snapshot: ServerCycleSnapshot | None = None
        self._window_minimized: bool = False
        self._suppress_external_schedule_refresh: bool = False

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(20, 16, 20, 20)
        root.setSpacing(14)

        # 1. 顶部服务器时钟与双重置倒计时 Hero 横幅
        clock_card = QFrame()
        clock_card.setObjectName("HeroBanner")
        clock_row = QHBoxLayout(clock_card)
        clock_row.setContentsMargins(20, 14, 20, 14)
        clock_row.setSpacing(16)

        clock_left = QVBoxLayout()
        clock_left.setSpacing(5)
        clock_top = QHBoxLayout()
        clock_top.setSpacing(8)
        self.clock_title_lbl = make_plain_label("服务器时钟")
        self.clock_title_lbl.setObjectName("MutedText")
        self.tz_badge_lbl = make_plain_label("时区 Etc/GMT-8")
        self.tz_badge_lbl.setObjectName("SilverTagBadge")
        clock_top.addWidget(self.clock_title_lbl)
        clock_top.addWidget(self.tz_badge_lbl)
        clock_top.addStretch(1)

        self.server_clock_lbl = make_plain_label("--")
        self.server_clock_lbl.setObjectName("GoldHeading")
        clock_left.addLayout(clock_top)
        clock_left.addWidget(self.server_clock_lbl)

        # 右侧双重置倒计时小卡片
        self._daily_pill = QFrame()
        self._daily_pill.setObjectName("ResetPill")
        d_pill_l = QVBoxLayout(self._daily_pill)
        d_pill_l.setContentsMargins(14, 8, 14, 8)
        d_pill_l.setSpacing(2)
        self.daily_reset_head_lbl = make_plain_label("每日重置")
        self.daily_reset_head_lbl.setObjectName("MutedText")
        self.daily_reset_val_lbl = make_plain_label("--")
        self.daily_reset_val_lbl.setObjectName("SectionTitle")
        d_pill_l.addWidget(self.daily_reset_head_lbl)
        d_pill_l.addWidget(self.daily_reset_val_lbl)

        self._weekly_pill = QFrame()
        self._weekly_pill.setObjectName("ResetPill")
        w_pill_l = QVBoxLayout(self._weekly_pill)
        w_pill_l.setContentsMargins(14, 8, 14, 8)
        w_pill_l.setSpacing(2)
        self.weekly_reset_head_lbl = make_plain_label("周本重置")
        self.weekly_reset_head_lbl.setObjectName("MutedText")
        self.weekly_reset_val_lbl = make_plain_label("--")
        self.weekly_reset_val_lbl.setObjectName("SectionTitle")
        w_pill_l.addWidget(self.weekly_reset_head_lbl)
        w_pill_l.addWidget(self.weekly_reset_val_lbl)

        clock_row.addLayout(clock_left, 1)
        clock_row.addWidget(self._daily_pill)
        clock_row.addWidget(self._weekly_pill)
        root.addWidget(clock_card)

        # 2. 双体力池实时追踪行
        self._pools_row = QHBoxLayout()
        self._pools_row.setSpacing(14)
        root.addLayout(self._pools_row)

        # 3. 每日必做 & 每周清账双栏清单
        lists_row = QHBoxLayout()
        lists_row.setSpacing(14)

        self._daily_card = QFrame()
        self._daily_card.setObjectName("VictoriaCard")
        daily_outer = QVBoxLayout(self._daily_card)
        daily_outer.setContentsMargins(16, 14, 16, 14)
        daily_outer.setSpacing(8)
        daily_head = QHBoxLayout()
        daily_title = make_plain_label("每日必做清单")
        daily_title.setObjectName("SectionTitle")
        self.daily_progress_lbl = make_plain_label("0 / 0")
        self.daily_progress_lbl.setObjectName("SilverTagBadge")
        daily_head.addWidget(daily_title)
        daily_head.addStretch(1)
        daily_head.addWidget(self.daily_progress_lbl)
        daily_outer.addLayout(daily_head)
        self._daily_items_layout = QVBoxLayout()
        self._daily_items_layout.setSpacing(6)
        daily_outer.addLayout(self._daily_items_layout)
        daily_outer.addStretch(1)

        self._weekly_card = QFrame()
        self._weekly_card.setObjectName("VictoriaCard")
        weekly_outer = QVBoxLayout(self._weekly_card)
        weekly_outer.setContentsMargins(16, 14, 16, 14)
        weekly_outer.setSpacing(8)
        weekly_head = QHBoxLayout()
        weekly_title = make_plain_label("每周周本与商店清账")
        weekly_title.setObjectName("SectionTitle")
        self.weekly_progress_lbl = make_plain_label("0 / 0")
        self.weekly_progress_lbl.setObjectName("SilverTagBadge")
        weekly_head.addWidget(weekly_title)
        weekly_head.addStretch(1)
        weekly_head.addWidget(self.weekly_progress_lbl)
        weekly_outer.addLayout(weekly_head)
        self._weekly_items_layout = QVBoxLayout()
        self._weekly_items_layout.setSpacing(6)
        weekly_outer.addLayout(self._weekly_items_layout)
        weekly_outer.addStretch(1)

        lists_row.addWidget(self._daily_card, 1)
        lists_row.addWidget(self._weekly_card, 1)
        root.addLayout(lists_row)

        # 4. 添加自定义清账项卡片
        add_card = QFrame()
        add_card.setObjectName("VictoriaCard")
        add_layout = QHBoxLayout(add_card)
        add_layout.setContentsMargins(14, 10, 14, 10)
        add_layout.setSpacing(8)

        self.custom_cat_combo = ComboBox()
        self.custom_cat_combo.addItem("每日任务", userData="daily")
        self.custom_cat_combo.addItem("每周任务", userData="weekly")

        self.custom_title_edit = LineEdit()
        self.custom_title_edit.setMaxLength(120)
        self.custom_title_edit.setPlaceholderText(
            "添加自定义清账项（如：刷灰姑娘突破本 / 买周常强化素材）"
        )
        self.custom_title_edit.returnPressed.connect(self.add_custom_task_action)

        self.add_custom_btn = PrimaryPushButton("添加到清单")
        self.add_custom_btn.clicked.connect(self.add_custom_task_action)

        add_layout.addWidget(self.custom_cat_combo)
        add_layout.addWidget(self.custom_title_edit, 1)
        add_layout.addWidget(self.add_custom_btn)
        root.addWidget(add_card)

        self.footer_hint_lbl = make_plain_label(
            "纯本地按账号服务器时区离线推算（零内存读取、零后台外联）；"
            "体力与周本规则来源于公测实机核验，支持通过社区数据包随时更新 schedule.json。"
        )
        self.footer_hint_lbl.setObjectName("MutedText")
        self.footer_hint_lbl.setWordWrap(True)
        root.addWidget(self.footer_hint_lbl)
        root.addStretch(1)

        # 1 秒轻量计时器（绑定 self 随窗口销毁，仅页面可见时刷新倒计时）
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start()

        self._state.data_refreshed.connect(self.refresh_view)
        self._state.schedule_changed.connect(self._on_external_schedule_changed)
        # L10：reload_config_bundle 会紧接发射 data_refreshed，此处仅重建卡片骨架防双刷
        self._state.config_reloaded.connect(self._rebuild_pool_cards)
        self._state.theme_changed.connect(self.apply_theme)
        self._state.sync_busy_changed.connect(self._on_sync_busy_changed)

        self._rebuild_pool_cards()
        self._apply_theme_styles_only()
        self.refresh_view()
        enforce_plain_text_labels(self)

    def set_window_minimized(self, minimized: bool) -> None:
        """响应主窗口最小化状态，暂停/恢复 1 秒计时器杜绝后台空转。"""
        self._window_minimized = bool(minimized)
        if self._window_minimized:
            if self._tick_timer.isActive():
                self._tick_timer.stop()
        else:
            if not self._tick_timer.isActive():
                self._tick_timer.start()
            if self.isVisible():
                self._on_tick()

    def _on_sync_busy_changed(self, _busy: bool) -> None:
        self._refresh_stamina_only(sync_spin=False)
        self._render_checklists()
        acct = self._state.current_account
        can_edit = acct is not None and acct.id is not None and not self._state.is_sync_busy
        self.add_custom_btn.setEnabled(can_edit)

    def _on_external_schedule_changed(self) -> None:
        if self._suppress_external_schedule_refresh:
            return
        self.refresh_view()

    def _reload_stamina_cache(self) -> None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            self._stamina_states_cache = {}
            return
        try:
            self._stamina_states_cache = self._state.db.list_stamina_states(acct.id)
        except DatabaseError:
            self._stamina_states_cache = {}

    def _rebuild_pool_cards(self) -> None:
        while self._pools_row.count():
            child = self._pools_row.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._pool_cards.clear()

        for rule in self._state.bundle.schedule.stamina_pools:
            card = _StaminaPoolCard(
                rule,
                on_set_value=self.calibrate_stamina_pool,
                on_adjust_delta=self.adjust_stamina_pool,
                parent=self._container,
            )
            self._pools_row.addWidget(card, 1)
            self._pool_cards[rule.pool_key] = card

    def _apply_theme_styles_only(self) -> None:
        pal = self._state.palette
        sub_bg = "rgba(12, 20, 34, 170)" if pal.mode == "dark" else "rgba(241, 246, 252, 220)"
        self.setStyleSheet(
            build_page_qss(pal)
            + f"""
            QFrame#ResetPill,
            QFrame#ChecklistRow {{
                background-color: {sub_bg};
                border: 1px solid {pal.border};
                border-radius: 10px;
            }}
            """
        )

    def apply_theme(self, *_: object) -> None:
        self._apply_theme_styles_only()
        self._refresh_stamina_only(sync_spin=False)

    def _on_tick(self) -> None:
        if self._window_minimized or not self.isVisible():
            return
        win = self.window()
        if win is not None and win.isMinimized():
            return
        prev_daily = self._cycle_snapshot.daily_cycle_key if self._cycle_snapshot else None
        prev_weekly = self._cycle_snapshot.weekly_cycle_key if self._cycle_snapshot else None
        # 纯内存时钟与体力倒计时推算，每秒零 SQLite 查询
        self._refresh_clock_and_stamina(sync_spin=False)
        if self._cycle_snapshot is not None and (
            self._cycle_snapshot.daily_cycle_key != prev_daily
            or self._cycle_snapshot.weekly_cycle_key != prev_weekly
        ):
            self._render_checklists()

    def _effective_timezone(self) -> str:
        acct = self._state.current_account
        return acct.server_timezone if acct is not None else "Etc/GMT-8"

    def _refresh_clock_and_stamina(self, *, sync_spin: bool) -> None:
        now_utc = datetime.now(tz=UTC)
        tz_name = self._effective_timezone()
        sched = self._state.bundle.schedule
        cycle = compute_server_cycles(now_utc, tz_name, sched.reset_rules)
        self._cycle_snapshot = cycle

        acct = self._state.current_account
        acct_label = (
            f"{acct.nickname} ({acct.region.upper()})"
            if acct is not None
            else "未创建账号（默认国服）"
        )
        self.clock_title_lbl.setText(f"服务器时钟 · {acct_label}")
        self.tz_badge_lbl.setText(f"时区 {cycle.server_timezone}")
        self.server_clock_lbl.setText(cycle.server_now_str)
        self.daily_reset_head_lbl.setText(f"每日重置（{cycle.next_daily_reset_str}）")
        self.daily_reset_val_lbl.setText(format_duration_cn(cycle.seconds_to_daily_reset))
        self.weekly_reset_head_lbl.setText(f"周本重置（{cycle.next_weekly_reset_str}）")
        self.weekly_reset_val_lbl.setText(format_duration_cn(cycle.seconds_to_weekly_reset))
        self._refresh_stamina_only(sync_spin=sync_spin, now_utc=now_utc)

    def _refresh_stamina_only(
        self,
        *,
        sync_spin: bool,
        now_utc: datetime | None = None,
    ) -> None:
        now = now_utc or datetime.now(tz=UTC)
        acct = self._state.current_account
        can_edit = acct is not None and acct.id is not None and not self._state.is_sync_busy
        tz_name = self._effective_timezone()
        states = self._stamina_states_cache if (acct is not None and acct.id is not None) else {}

        pal = self._state.palette
        self._projections.clear()
        for rule in self._state.bundle.schedule.stamina_pools:
            proj = compute_stamina_projection(
                rule,
                states.get(rule.pool_key),
                now_utc=now,
                server_timezone=tz_name,
            )
            self._projections[rule.pool_key] = proj
            card = self._pool_cards.get(rule.pool_key)
            if card is not None:
                card.update_projection(proj, pal, sync_spin=sync_spin, enabled=can_edit)

    def refresh_view(self) -> None:
        acct = self._state.current_account
        can_edit = acct is not None and acct.id is not None and not self._state.is_sync_busy
        self.add_custom_btn.setEnabled(can_edit)
        self._reload_stamina_cache()
        self._refresh_clock_and_stamina(sync_spin=True)
        self._render_checklists()

    def _render_checklists(self) -> None:
        for layout in (self._daily_items_layout, self._weekly_items_layout):
            while layout.count():
                item = layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()

        cycle = self._cycle_snapshot
        if cycle is None:
            return
        acct = self._state.current_account
        has_acct = acct is not None and acct.id is not None
        can_edit = has_acct and not self._state.is_sync_busy
        try:
            stored = (
                self._state.db.list_checklist_items(acct.id)
                if (has_acct and acct is not None and acct.id is not None)
                else []
            )
        except DatabaseError:
            stored = []
        evaluated = evaluate_checklist(
            self._state.bundle.schedule.default_tasks,
            stored,
            daily_cycle_key=cycle.daily_cycle_key,
            weekly_cycle_key=cycle.weekly_cycle_key,
        )

        daily_items = [x for x in evaluated if x.category == "daily"]
        weekly_items = [x for x in evaluated if x.category == "weekly"]
        daily_done = sum(1 for x in daily_items if x.completed)
        weekly_done = sum(1 for x in weekly_items if x.completed)
        self.daily_progress_lbl.setText(
            f"{daily_done} / {len(daily_items)} · {cycle.daily_cycle_key}"
        )
        self.weekly_progress_lbl.setText(
            f"{weekly_done} / {len(weekly_items)} · {cycle.weekly_cycle_key}"
        )

        for target_layout, items in (
            (self._daily_items_layout, daily_items),
            (self._weekly_items_layout, weekly_items),
        ):
            for entry in items:
                row_widget = self._build_checklist_row(entry, enabled=can_edit)
                target_layout.addWidget(row_widget)
        enforce_plain_text_labels(self)

    def _build_checklist_row(
        self,
        entry: EvaluatedChecklistItem,
        *,
        enabled: bool,
    ) -> QWidget:
        row_frame = QFrame()
        row_frame.setObjectName("ChecklistRow")
        row_layout = QHBoxLayout(row_frame)
        row_layout.setContentsMargins(12, 8, 10, 8)
        row_layout.setSpacing(8)

        cb = CheckBox(entry.title.replace("&", "&&"))
        cb.setChecked(entry.completed)
        cb.setEnabled(enabled)
        cb.stateChanged.connect(partial(self._on_checkbox_state_changed, entry))

        text_col = QVBoxLayout()
        text_col.setSpacing(3)
        text_col.addWidget(cb)
        if entry.description:
            desc = make_plain_label(entry.description)
            desc.setObjectName("MutedText")
            desc.setWordWrap(True)
            desc.setContentsMargins(28, 0, 0, 0)
            text_col.addWidget(desc)
        row_layout.addLayout(text_col, 1)

        if entry.is_custom:
            del_btn = PushButton("删除")
            del_btn.setEnabled(enabled)
            del_btn.clicked.connect(
                partial(self._on_delete_custom_task, entry.task_key, entry.title)
            )
            row_layout.addWidget(del_btn)
        return row_frame

    def _on_checkbox_state_changed(self, item: EvaluatedChecklistItem, state_int: int) -> None:
        self._on_toggle_task(item, state_int == Qt.CheckState.Checked.value)

    def shutdown_workers(self) -> None:
        """停止后台倒计时定时器（窗口关闭时由 MainWindow 统一调用）。"""
        if self._tick_timer.isActive():
            self._tick_timer.stop()

    def _emit_schedule_changed_locally(self) -> None:
        self._suppress_external_schedule_refresh = True
        try:
            self._state.notify_schedule_changed()
        finally:
            self._suppress_external_schedule_refresh = False

    def calibrate_stamina_pool(self, pool_key: str, value: int) -> bool:
        """手动校准指定体力池当前数值并即时落库。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再校准体力。",
                parent=self,
            )
            return False
        acct = self._state.current_account
        if acct is None or acct.id is None:
            InfoBar.warning(
                title="尚未创建账号",
                content="请先在「记录同步」创建或同步账号后再记录体力。",
                parent=self,
                duration=3500,
            )
            return False
        try:
            updated = self._state.db.upsert_stamina_state(acct.id, pool_key, recorded_value=value)
        except (DatabaseError, ValueError) as exc:
            InfoBar.error(title="校准失败", content=str(exc), parent=self, duration=4000)
            return False
        self._stamina_states_cache[pool_key] = updated
        self._refresh_stamina_only(sync_spin=True)
        self._emit_schedule_changed_locally()
        return True

    def adjust_stamina_pool(self, pool_key: str, delta: int) -> bool:
        """在当前实时推算值基础上增减体力（如刷本 -30 / 稳定剂 +60）并立即落库。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再调整体力。",
                parent=self,
            )
            return False
        proj = self._projections.get(pool_key)
        if proj is None:
            return False
        next_val = adjust_stamina_value(proj, delta)
        return self.calibrate_stamina_pool(pool_key, next_val)

    def _on_toggle_task(self, item: EvaluatedChecklistItem, checked: bool) -> None:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再修改清账清单。",
                parent=self,
            )
            self._render_checklists()
            return
        acct = self._state.current_account
        cycle = self._cycle_snapshot
        if acct is None or acct.id is None or cycle is None:
            return
        active_key = cycle.daily_cycle_key if item.category == "daily" else cycle.weekly_cycle_key
        try:
            self._state.db.set_checklist_completion(
                acct.id,
                item.task_key,
                title=item.title,
                category=item.category,
                completed_cycle_key=active_key if checked else None,
                is_custom=item.is_custom,
                sort_order=item.sort_order,
            )
        except (DatabaseError, ValueError) as exc:
            InfoBar.error(title="更新清单失败", content=str(exc), parent=self, duration=4000)
            self._render_checklists()
            return
        # 仅局部刷新清单，不触发 sync_spin 覆盖正在输入的体力数值
        self._render_checklists()
        self._emit_schedule_changed_locally()

    def add_custom_task_action(self) -> bool:
        """新增一条用户自定义日常或周常清账条目。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再添加自定义清账项。",
                parent=self,
            )
            return False
        acct = self._state.current_account
        if acct is None or acct.id is None:
            InfoBar.warning(
                title="尚未创建账号",
                content="请先同步或创建账号后再添加自定义清账项。",
                parent=self,
                duration=3500,
            )
            return False
        title = self.custom_title_edit.text().strip()
        if not title:
            InfoBar.warning(title="任务名称不能为空", content="请输入自定义任务名称。", parent=self)
            return False
        category = cast(ChecklistCategory, self.custom_cat_combo.currentData() or "daily")
        try:
            self._state.db.add_custom_checklist_item(acct.id, title=title, category=category)
        except (DatabaseError, ValueError) as exc:
            InfoBar.error(title="添加失败", content=str(exc), parent=self, duration=4000)
            return False
        self.custom_title_edit.clear()
        self._render_checklists()
        self._emit_schedule_changed_locally()
        return True

    def _on_delete_custom_task(self, task_key: str, title: str, _checked: bool = False) -> None:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再删除自定义清账项。",
                parent=self,
            )
            return
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        try:
            removed = self._state.db.delete_custom_checklist_item(acct.id, task_key)
        except DatabaseError as exc:
            InfoBar.error(title="删除失败", content=str(exc), parent=self, duration=4000)
            return
        if removed:
            self._render_checklists()
            self._emit_schedule_changed_locally()
            InfoBar.success(
                title="已删除自定义项",
                content=f"已移除「{title}」。",
                parent=self,
                duration=2200,
            )
