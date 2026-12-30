"""破幕明细页（HistoryInterface）：多条件筛选、勾选多选批量修改/删除、期数重算与原子撤销。"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Sequence
from typing import Any, cast

from PIL import Image, ImageDraw
from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCompleter,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QScrollArea,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CheckBox,
    ComboBox,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    TableWidget,
)

from silver_palace.gacha.stats import recalculate_account_banners
from silver_palace.models.database import DatabaseError
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    GachaRecord,
    PoolType,
    RecordSourceType,
    format_in_server_timezone,
)
from silver_palace.sharing.item_icons import IconRegistry
from silver_palace.ui.safe_text import SafeInfoBar as InfoBar
from silver_palace.ui.safe_text import ask_plain_question, enforce_plain_text_labels
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import pil_to_qpixmap


class _BatchEditDialog(QDialog):
    """批量修改选中破幕记录弹窗（支持卡池/期数/物品/星级/UP 任意组合，自动标记手工保护）。"""

    def __init__(
        self,
        state: AppState,
        selected_count: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"批量修改 {selected_count} 条破幕记录")
        self.setMinimumWidth(440)
        pal = state.palette
        self.setStyleSheet(
            f"QDialog {{ background-color: {pal.surface}; color: {pal.silver}; }}"
            f"QLabel {{ color: {pal.silver}; font-size: 13px; }}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        hint = QLabel(f"已选 {selected_count} 条记录，留空或保持原值的项不会被改动。")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {pal.muted}; font-size: 12px;")
        layout.addWidget(hint)

        form = QFormLayout()
        form.setSpacing(10)

        self.pool_combo = ComboBox()
        self.pool_combo.addItem("（保持原卡池）", userData=None)
        for pt in ALL_POOL_TYPES:
            self.pool_combo.addItem(state.bundle.rules.pools[pt].display_name, userData=pt)

        self.banner_combo = ComboBox()
        self.banner_combo.addItem("（保持原卡池期数）", userData="KEEP")
        for b in state.bundle.banners.banners:
            self.banner_combo.addItem(f"{b.name} ({b.banner_id})", userData=b.banner_id)
        self.banner_combo.addItem("清除期数标注 (null)", userData=None)

        self.item_name_edit = LineEdit()
        self.item_name_edit.setMaxLength(128)
        self.item_name_edit.setPlaceholderText("留空保持原名称")
        suggestions: list[str] = []
        for item in state.bundle.items.items:
            suggestions.append(item.name)
            suggestions.extend(item.aliases)
        completer = QCompleter(sorted(set(suggestions)), self.item_name_edit)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.item_name_edit.setCompleter(completer)

        self.rarity_combo = ComboBox()
        self.rarity_combo.addItem("（保持原星级）", userData=None)
        self.rarity_combo.addItem("5★ 五星", userData=5)
        self.rarity_combo.addItem("4★ 四星", userData=4)
        self.rarity_combo.addItem("3★ 三星", userData=3)

        self.up_combo = ComboBox()
        self.up_combo.addItem("（保持原 UP 状态）", userData="KEEP")
        self.up_combo.addItem("是（UP 定向）", userData=True)
        self.up_combo.addItem("否（非 UP / 常驻）", userData=False)
        self.up_combo.addItem("清除（未标注）", userData=None)

        form.addRow("卡池类型：", self.pool_combo)
        form.addRow("卡池期数：", self.banner_combo)
        form.addRow("物品名称：", self.item_name_edit)
        form.addRow("稀有度：", self.rarity_combo)
        form.addRow("是否 UP：", self.up_combo)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        cancel_btn = PushButton("取消")
        ok_btn = PrimaryPushButton("应用批量修改")
        cancel_btn.clicked.connect(self.reject)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)
        enforce_plain_text_labels(self)

    def build_updates(self, state: AppState) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        pool_val = self.pool_combo.currentData()
        if pool_val is not None:
            updates["pool_type"] = pool_val
        banner_val = self.banner_combo.currentData()
        if banner_val != "KEEP":
            updates["banner_id"] = banner_val
        rarity_val = self.rarity_combo.currentData()
        if rarity_val is not None:
            updates["rarity"] = int(rarity_val)
        up_val = self.up_combo.currentData()
        if up_val != "KEEP":
            updates["is_rate_up"] = up_val
        new_name = self.item_name_edit.text().strip()
        if new_name:
            updates["item_name"] = new_name
            matched = state.bundle.items.resolve_item(item_name=new_name)
            if matched is not None:
                updates["item_id"] = matched.item_id
                updates["item_type"] = matched.item_type
            else:
                updates["item_id"] = None
                updates["item_type"] = "unknown"
        return updates


class HistoryInterface(QScrollArea):
    """v1.0 破幕明细页面：筛选搜索、复选框多选批量修改/删除、期数重算与原子一步撤销。"""

    _COL_CHECK = 0
    _COL_ID = 1
    _COL_TIME = 2
    _COL_POOL = 3
    _COL_NAME = 4
    _COL_ITEM_ID = 5
    _COL_RARITY = 6
    _COL_UP = 7
    _COL_OVERRIDE = 8
    _COL_SOURCE = 9
    _PAGE_SIZE = 200

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("history_interface")
        self._state = state
        self._all_filtered_records: list[GachaRecord] = []
        self._visible_records: list[GachaRecord] = []
        self._checked_ids: set[int] = set()
        self._current_page: int = 1
        self._populating_table = False
        self._pending_user_search_edit = False
        self._icon_registry = IconRegistry(state.paths)
        self._icon_cache: dict[tuple[str | None, int], QIcon] = {}
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self.refresh_table)

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(12)

        # 1. 多维筛选与关键词搜索栏卡片
        filter_card = QFrame()
        filter_card.setObjectName("VictoriaCard")
        filter_layout = QHBoxLayout(filter_card)
        filter_layout.setContentsMargins(16, 12, 16, 12)
        filter_layout.setSpacing(10)

        self.pool_filter = ComboBox()
        self.pool_filter.addItem("全部卡池", userData=None)
        for pt in ALL_POOL_TYPES:
            self.pool_filter.addItem(self._state.bundle.rules.pools[pt].display_name, userData=pt)
        self.pool_filter.currentIndexChanged.connect(self.refresh_table)

        self.rarity_filter = ComboBox()
        self.rarity_filter.addItem("全部星级", userData=None)
        self.rarity_filter.addItem("5★ 五星", userData=5)
        self.rarity_filter.addItem("4★ 四星", userData=4)
        self.rarity_filter.addItem("3★ 三星", userData=3)
        self.rarity_filter.currentIndexChanged.connect(self.refresh_table)

        self.source_filter = ComboBox()
        self.source_filter.addItem("全部来源", userData=None)
        for src_label, src_val in (
            ("文件导入", "import"),
            ("手动补录", "manual"),
            ("演示数据", "demo"),
            ("缓存采集", "http_cache"),
            ("URL 采集", "http_manual_url"),
        ):
            self.source_filter.addItem(src_label, userData=src_val)
        self.source_filter.currentIndexChanged.connect(self.refresh_table)

        self.search_edit = LineEdit()
        self.search_edit.setMaxLength(128)
        self.search_edit.setPlaceholderText("搜索角色、武器或卡池…")
        self.search_edit.setMinimumWidth(180)
        self.search_edit.textEdited.connect(self._on_search_text_edited)
        self.search_edit.textChanged.connect(self._on_search_text_changed)

        self.unknown_only_chk = CheckBox("仅看未识别")
        self.unknown_only_chk.stateChanged.connect(self.refresh_table)

        filter_layout.addWidget(self.pool_filter)
        filter_layout.addWidget(self.rarity_filter)
        filter_layout.addWidget(self.source_filter)
        filter_layout.addWidget(self.search_edit, 1)
        filter_layout.addWidget(self.unknown_only_chk)
        root.addWidget(filter_card)

        # 2. 多选勾选与批量修改/删除工具栏卡片
        batch_card = QFrame()
        batch_card.setObjectName("VictoriaCard")
        batch_vbox = QVBoxLayout(batch_card)
        batch_vbox.setContentsMargins(16, 10, 16, 10)
        batch_vbox.setSpacing(8)

        select_row = QHBoxLayout()
        select_row.setSpacing(8)

        self.select_all_btn = PushButton("全选当前筛选")
        self.select_all_btn.clicked.connect(self.select_all_visible)

        self.invert_select_btn = PushButton("反选")
        self.invert_select_btn.clicked.connect(self.invert_visible_selection)

        self.clear_select_btn = PushButton("清空勾选")
        self.clear_select_btn.clicked.connect(self.clear_selection)

        self.selected_badge_lbl = QLabel("已勾选 0 条")
        self.selected_badge_lbl.setObjectName("SilverTagBadge")

        self.count_lbl = QLabel("共 0 条记录")
        self.count_lbl.setObjectName("MutedText")

        select_row.addWidget(self.select_all_btn)
        select_row.addWidget(self.invert_select_btn)
        select_row.addWidget(self.clear_select_btn)
        select_row.addWidget(self.selected_badge_lbl)
        select_row.addStretch(1)
        select_row.addWidget(self.count_lbl)

        action_row = QHBoxLayout()
        action_row.setSpacing(10)

        self.batch_edit_btn = PrimaryPushButton("批量修改选中项")
        self.batch_edit_btn.clicked.connect(self._on_batch_edit)

        self.batch_delete_btn = PushButton("批量删除选中项")
        self.batch_delete_btn.clicked.connect(self._on_batch_delete)

        self.recalc_btn = PushButton("重新匹配卡池")
        self.recalc_btn.clicked.connect(self.recalculate_banners_action)

        self.undo_btn = PushButton("撤销上一步")
        self.undo_btn.clicked.connect(self.undo_last_action)

        action_row.addWidget(self.batch_edit_btn)
        action_row.addWidget(self.batch_delete_btn)
        action_row.addWidget(self.recalc_btn)
        action_row.addWidget(self.undo_btn)
        action_row.addStretch(1)

        batch_vbox.addLayout(select_row)
        batch_vbox.addLayout(action_row)
        root.addWidget(batch_card)

        # 3. 带独立勾选框列的多选明细表格
        self.table = TableWidget()
        self.table.setColumnCount(10)
        self.table.setHorizontalHeaderLabels(
            [
                "选择",
                "ID",
                "服务器时间",
                "卡池",
                "物品名称",
                "规范 ID",
                "星级",
                "UP",
                "手工保护",
                "来源",
            ]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setIconSize(QSize(34, 34))
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.setMinimumHeight(420)
        header = self.table.horizontalHeader()
        # H16：禁用全表 O(N) ResizeToContents 布局扫描，改用固定/交互列宽 + 分页视图
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(self._COL_CHECK, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(self._COL_CHECK, 48)
        self.table.setColumnWidth(self._COL_ID, 68)
        self.table.setColumnWidth(self._COL_TIME, 156)
        self.table.setColumnWidth(self._COL_POOL, 96)
        self.table.setColumnWidth(self._COL_ITEM_ID, 136)
        self.table.setColumnWidth(self._COL_RARITY, 58)
        self.table.setColumnWidth(self._COL_UP, 64)
        self.table.setColumnWidth(self._COL_OVERRIDE, 76)
        self.table.setColumnWidth(self._COL_SOURCE, 102)
        header.setSectionResizeMode(self._COL_NAME, QHeaderView.ResizeMode.Stretch)

        self.table.itemChanged.connect(self._on_table_item_changed)
        self.table.itemSelectionChanged.connect(self._update_selection_indicators)
        root.addWidget(self.table, 1)

        # 4. 分页导航栏（每页最多渲染 200 行，5 万+ 记录亦毫秒响应，H16）
        pager_row = QHBoxLayout()
        pager_row.setSpacing(10)
        self.prev_page_btn = PushButton("上一页")
        self.prev_page_btn.clicked.connect(self._on_prev_page)
        self.page_info_lbl = QLabel("第 1 / 1 页")
        self.page_info_lbl.setObjectName("MutedText")
        self.next_page_btn = PushButton("下一页")
        self.next_page_btn.clicked.connect(self._on_next_page)
        pager_row.addStretch(1)
        pager_row.addWidget(self.prev_page_btn)
        pager_row.addWidget(self.page_info_lbl)
        pager_row.addWidget(self.next_page_btn)
        pager_row.addStretch(1)
        root.addLayout(pager_row)

        self._state.data_refreshed.connect(self.refresh_table)
        self._state.config_reloaded.connect(self._on_config_reloaded)
        self._state.theme_changed.connect(self._apply_theme)

        self._apply_theme()
        enforce_plain_text_labels(self)

    def _on_config_reloaded(self, *_: object) -> None:
        # reload_config_bundle 会紧接发射 data_refreshed，这里仅清空图标缓存避免双重刷表（L10）
        self._icon_cache.clear()

    def _on_search_text_edited(self, _text: str) -> None:
        self._pending_user_search_edit = True
        self._current_page = 1
        self._search_timer.start()

    def _on_search_text_changed(self, _text: str) -> None:
        if self._pending_user_search_edit:
            self._pending_user_search_edit = False
            return
        self._search_timer.stop()
        self._current_page = 1
        self.refresh_table()

    def _on_prev_page(self) -> None:
        if self._current_page > 1:
            self._current_page -= 1
            self._render_current_page()

    def _on_next_page(self) -> None:
        total_pages = max(1, math.ceil(len(self._all_filtered_records) / self._PAGE_SIZE))
        if self._current_page < total_pages:
            self._current_page += 1
            self._render_current_page()

    def _get_record_icon(self, rec: GachaRecord) -> QIcon:
        """解析并缓存记录对应的角色/武器圆角缩略图标（含星级描边与缺失优雅占位降级）。"""
        resolved = self._state.bundle.items.resolve_item(
            item_id=rec.item_id, item_name=rec.item_name
        )
        icon_id = resolved.icon_id if resolved is not None else None
        cache_key = (
            icon_id if icon_id is not None else f"raw:{rec.item_name}",
            int(rec.rarity),
        )
        cached = self._icon_cache.get(cache_key)
        if cached is not None:
            return cached

        # 2x 超采样圆角裁剪 + 星级主题色描边，保证高分屏下清晰锐利
        size = 68
        raw_img, _ = self._icon_registry.load_icon(
            icon_id, label=rec.item_name, rarity=int(rec.rarity), size=size
        )
        rgba = raw_img.convert("RGBA")
        radius = 14
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
        framed = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        framed.paste(rgba, (0, 0), mask)

        border_rgba = (
            (232, 208, 162, 235)
            if rec.rarity == 5
            else ((169, 146, 235, 220) if rec.rarity == 4 else (116, 152, 192, 180))
        )
        ImageDraw.Draw(framed).rounded_rectangle(
            (1, 1, size - 2, size - 2),
            radius=radius,
            outline=border_rgba,
            width=3,
        )

        qicon = QIcon(pil_to_qpixmap(framed))
        self._icon_cache[cache_key] = qicon
        return qicon

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self._update_selection_indicators()
        self._render_current_page()

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_table:
            return
        if item.column() == self._COL_CHECK:
            row = item.row()
            if 0 <= row < len(self._visible_records):
                rec_id = self._visible_records[row].id
                if item.checkState() == Qt.CheckState.Checked:
                    self._checked_ids.add(rec_id)
                else:
                    self._checked_ids.discard(rec_id)
            self._update_selection_indicators()

    def set_row_checked(self, row: int, checked: bool) -> None:
        """勾选或取消勾选指定表格行（同步维护跨页勾选集合）。"""
        if not (0 <= row < self.table.rowCount()):
            return
        if 0 <= row < len(self._visible_records):
            rec_id = self._visible_records[row].id
            if checked:
                self._checked_ids.add(rec_id)
            else:
                self._checked_ids.discard(rec_id)
        chk_item = self.table.item(row, self._COL_CHECK)
        if chk_item is not None:
            chk_item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)

    def select_all_visible(self) -> int:
        """一键勾选当前筛选出的全部记录（含分页外条目），返回勾选数量。"""
        self._checked_ids = {rec.id for rec in self._all_filtered_records}
        self._populating_table = True
        try:
            for row in range(self.table.rowCount()):
                chk_item = self.table.item(row, self._COL_CHECK)
                if chk_item is not None:
                    chk_item.setCheckState(Qt.CheckState.Checked)
        finally:
            self._populating_table = False
        self._update_selection_indicators()
        return len(self.checked_record_ids())

    def invert_visible_selection(self) -> int:
        """一键反选当前筛选出的全部记录（含分页外条目），返回反选后勾选数量。"""
        all_ids = {rec.id for rec in self._all_filtered_records}
        self._checked_ids = all_ids - self._checked_ids
        self._populating_table = True
        try:
            for row, rec in enumerate(self._visible_records):
                chk_item = self.table.item(row, self._COL_CHECK)
                if chk_item is not None:
                    chk_item.setCheckState(
                        Qt.CheckState.Checked
                        if rec.id in self._checked_ids
                        else Qt.CheckState.Unchecked
                    )
        finally:
            self._populating_table = False
        self._update_selection_indicators()
        return len(self.checked_record_ids())

    def clear_selection(self) -> None:
        """清空所有复选框勾选与行高亮选中状态。"""
        self._checked_ids.clear()
        self._populating_table = True
        try:
            for row in range(self.table.rowCount()):
                chk_item = self.table.item(row, self._COL_CHECK)
                if chk_item is not None:
                    chk_item.setCheckState(Qt.CheckState.Unchecked)
            self.table.clearSelection()
        finally:
            self._populating_table = False
        self._update_selection_indicators()

    def checked_record_ids(self) -> list[int]:
        """返回所有已勾选复选框对应的记录 ID 列表（跨页稳定顺序）。"""
        return [rec.id for rec in self._all_filtered_records if rec.id in self._checked_ids]

    def _selected_record_ids(self) -> list[int]:
        """优先返回复选框勾选的记录 ID；若未勾选复选框则回退兼容 Ctrl/Shift 高亮多选行。"""
        checked = self.checked_record_ids()
        if checked:
            return checked
        model = self.table.selectionModel()
        if model is None:
            return []
        ids: list[int] = []
        for idx in model.selectedRows():
            row = idx.row()
            if 0 <= row < len(self._visible_records):
                ids.append(self._visible_records[row].id)
        return ids

    def _update_selection_indicators(self) -> None:
        checked_cnt = len(self.checked_record_ids())
        effective_cnt = checked_cnt if checked_cnt > 0 else len(self._selected_record_ids())
        if checked_cnt > 0:
            self.selected_badge_lbl.setText(f"已勾选 {checked_cnt} 条")
        elif effective_cnt > 0:
            self.selected_badge_lbl.setText(f"已高亮 {effective_cnt} 条")
        else:
            self.selected_badge_lbl.setText("已勾选 0 条")

        if effective_cnt > 0:
            self.batch_edit_btn.setText(f"批量修改 ({effective_cnt})")
            self.batch_delete_btn.setText(f"批量删除 ({effective_cnt})")
        else:
            self.batch_edit_btn.setText("批量修改选中项")
            self.batch_delete_btn.setText("批量删除选中项")

        pal = self._state.palette
        if effective_cnt > 0:
            self.batch_delete_btn.setStyleSheet(
                f"PushButton {{ color: {pal.crimson}; background-color: {pal.surface_alt}; "
                f"border: 1px solid {pal.crimson}; border-radius: 6px; "
                "padding: 5px 14px; font-weight: 600; }"
            )
        else:
            self.batch_delete_btn.setStyleSheet(
                f"PushButton {{ color: {pal.silver}; background-color: {pal.surface}; "
                f"border: 1px solid {pal.border}; border-radius: 6px; "
                "padding: 5px 14px; }"
            )

    def refresh_table(self, *_: object) -> None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            self._all_filtered_records = []
            self._visible_records = []
            self._checked_ids.clear()
            self._current_page = 1
            self._populating_table = True
            try:
                self.table.setRowCount(0)
            finally:
                self._populating_table = False
            self.count_lbl.setText("暂无选中账号")
            self.page_info_lbl.setText("第 1 / 1 页")
            self.prev_page_btn.setEnabled(False)
            self.next_page_btn.setEnabled(False)
            self._update_selection_indicators()
            return

        pool_val = cast(PoolType | None, self.pool_filter.currentData())
        rarity_val = cast(int | None, self.rarity_filter.currentData())
        source_val = cast(RecordSourceType | None, self.source_filter.currentData())
        only_unknown = self.unknown_only_chk.isChecked()
        keyword = self.search_edit.text().strip().lower()

        # 直接对 AppState 内存中的 current_records 执行 O(N) 纯内存过滤，避免每次筛查重扫 SQLite
        records = [
            r
            for r in self._state.current_records
            if (pool_val is None or r.pool_type == pool_val)
            and (rarity_val is None or int(r.rarity) == rarity_val)
            and (source_val is None or r.source == source_val)
            and (not only_unknown or r.item_id is None or r.item_type == "unknown")
        ]
        if keyword:
            records = [
                r
                for r in records
                if keyword in r.item_name.lower()
                or (r.item_id is not None and keyword in r.item_id.lower())
                or (r.banner_id is not None and keyword in r.banner_id.lower())
            ]

        # 页面最新记录排最前便于查阅；保留仍在结果集中的已勾选 ID
        self._all_filtered_records = list(reversed(records))
        valid_ids = {rec.id for rec in self._all_filtered_records}
        self._checked_ids.intersection_update(valid_ids)
        self._render_current_page()

    def _render_current_page(self) -> None:
        acct = self._state.current_account
        if acct is None:
            return
        total_count = len(self._all_filtered_records)
        total_pages = max(1, math.ceil(total_count / self._PAGE_SIZE))
        self._current_page = max(1, min(self._current_page, total_pages))
        start_idx = (self._current_page - 1) * self._PAGE_SIZE
        end_idx = start_idx + self._PAGE_SIZE
        self._visible_records = self._all_filtered_records[start_idx:end_idx]

        self.count_lbl.setText(f"共 {total_count} 条")
        self.page_info_lbl.setText(
            f"第 {self._current_page} / {total_pages} 页（每页 {self._PAGE_SIZE} 条）"
        )
        self.prev_page_btn.setEnabled(self._current_page > 1)
        self.next_page_btn.setEnabled(self._current_page < total_pages)

        self._populating_table = True
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(self._visible_records))
            pal = self._state.palette
            gold_brush = QBrush(QColor(pal.gold))
            purple_brush = QBrush(QColor(pal.purple))
            pool_names = {
                pt: rule.display_name for pt, rule in self._state.bundle.rules.pools.items()
            }

            for row_idx, rec in enumerate(self._visible_records):
                self.table.setRowHeight(row_idx, 44)
                chk_item = QTableWidgetItem()
                chk_item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsSelectable
                )
                chk_item.setCheckState(
                    Qt.CheckState.Checked
                    if rec.id in self._checked_ids
                    else Qt.CheckState.Unchecked
                )
                self.table.setItem(row_idx, self._COL_CHECK, chk_item)

                pool_label = pool_names[rec.pool_type]
                display_time = format_in_server_timezone(rec.pulled_at, acct.server_timezone)
                up_str = "--" if rec.is_rate_up is None else ("UP" if rec.is_rate_up else "常驻")
                values = [
                    str(rec.id),
                    display_time,
                    pool_label,
                    rec.item_name,
                    rec.item_id or "unknown",
                    f"{rec.rarity}★",
                    up_str,
                    "已锁定" if rec.is_manual_override else "-",
                    rec.source,
                ]
                rarity_brush: QBrush | None = (
                    gold_brush if rec.rarity == 5 else (purple_brush if rec.rarity == 4 else None)
                )

                for offset, txt in enumerate(values, start=1):
                    cell = QTableWidgetItem(txt)
                    if offset == self._COL_NAME:
                        cell.setIcon(self._get_record_icon(rec))
                        if rarity_brush is not None:
                            cell.setForeground(rarity_brush)
                    elif offset == self._COL_RARITY and rarity_brush is not None:
                        cell.setForeground(rarity_brush)
                    self.table.setItem(row_idx, offset, cell)
        finally:
            self.table.setUpdatesEnabled(True)
            self._populating_table = False

        self._update_selection_indicators()

    def apply_batch_edit(
        self,
        record_ids: Sequence[int],
        updates: dict[str, Any],
    ) -> int:
        """事务化批量修改指定记录（自动标记手工覆盖保护与操作撤销快照）并全局刷新。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再批量修改记录。",
                parent=self,
            )
            return 0
        acct = self._state.current_account
        if acct is None or acct.id is None or not record_ids or not updates:
            return 0
        try:
            changed = self._state.db.batch_update_records(acct.id, record_ids, updates=updates)
        except (DatabaseError, ValueError) as exc:
            InfoBar.error(title="批量修改失败", content=str(exc), parent=self, duration=4500)
            return 0
        self.clear_selection()
        self._state.refresh_current_data()
        InfoBar.success(
            title="批量修改成功",
            content=f"已修改 {changed} 条记录（已自动开启手工覆盖保护，支持一步撤销）。",
            parent=self,
            duration=3000,
        )
        return changed

    def apply_batch_delete(self, record_ids: Sequence[int]) -> int:
        """事务化批量删除指定记录（自动保存撤销快照）并全局刷新。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再批量删除记录。",
                parent=self,
            )
            return 0
        acct = self._state.current_account
        if acct is None or acct.id is None or not record_ids:
            return 0
        try:
            deleted = self._state.db.batch_delete_records(acct.id, record_ids)
        except DatabaseError as exc:
            InfoBar.error(title="批量删除失败", content=str(exc), parent=self, duration=4500)
            return 0
        self.clear_selection()
        self._state.refresh_current_data()
        InfoBar.success(
            title="已批量删除记录",
            content=f"已删除 {deleted} 条记录，点击「原子一步撤销」可完整还原。",
            parent=self,
            duration=3500,
        )
        return deleted

    def _on_batch_edit(self) -> None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        ids = self._selected_record_ids()
        if not ids:
            InfoBar.warning(
                title="请先勾选或选择记录",
                content="请勾选表格左侧复选框（或按住 Ctrl/Shift 多选行）后再批量修改。",
                parent=self,
            )
            return

        dlg = _BatchEditDialog(self._state, len(ids), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        updates = dlg.build_updates(self._state)
        if not updates:
            InfoBar.info(
                title="未变更任何字段",
                content="所有属性均保持原值，未执行修改。",
                parent=self,
            )
            return
        self.apply_batch_edit(ids, updates)

    def _on_batch_delete(self) -> None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        ids = self._selected_record_ids()
        if not ids:
            InfoBar.warning(
                title="请先勾选或选择记录",
                content="请勾选表格左侧复选框（或按住 Ctrl/Shift 多选行）后再批量删除。",
                parent=self,
            )
            return

        id_set = set(ids)
        preview_names = [r.item_name for r in self._all_filtered_records if r.id in id_set][:3]
        preview_str = "、".join(preview_names)
        if len(ids) > 3:
            preview_str += f" 等 {len(ids)} 条"
        if not ask_plain_question(
            self,
            "确认批量删除破幕记录",
            (
                f"确定要删除已选中的 {len(ids)} 条破幕记录吗？（{preview_str}）\n\n"
                "提示：删除操作将写入撤销快照，如误删可立即点击「撤销上一步」完整还原。"
            ),
            default_yes=False,
        ):
            return
        self.apply_batch_delete(ids)

    def recalculate_banners_action(self) -> int:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再重算卡池期数。",
                parent=self,
            )
            return 0
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return 0
        try:
            changed = recalculate_account_banners(
                self._state.db,
                acct.id,
                self._state.bundle.banners,
                items_config=self._state.bundle.items,
            )
        except (DatabaseError, sqlite3.Error, ValueError) as exc:
            InfoBar.error(title="期数重算失败", content=str(exc), parent=self, duration=4500)
            return 0
        self._state.refresh_current_data()
        InfoBar.success(
            title="卡池期数重算完成",
            content=f"回填更新 {changed} 条记录（已严格跳过手工覆盖项）。",
            parent=self,
            duration=2500,
        )
        return changed

    def undo_last_action(self) -> bool:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再执行撤销操作。",
                parent=self,
            )
            return False
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return False
        try:
            undone = self._state.db.undo_last_edit(acct.id)
        except (DatabaseError, sqlite3.Error, ValueError) as exc:
            # H10：撤销快照若因后续同步新增同 ID/指纹记录冲突，提供跳过该条失效日志的逃生出口
            should_discard = ask_plain_question(
                self,
                "撤销记录存在数据冲突",
                (
                    f"无法回滚最近一次编辑记录：{exc}\n\n"
                    "这通常发生在删除记录后又通过同步重新拉回了同一条记录。\n"
                    "是否跳过并清除这条冲突的撤销日志，以便继续撤销更早的操作？"
                ),
                default_yes=False,
            )
            if should_discard:
                self._state.db.discard_last_edit(acct.id)
                InfoBar.warning(
                    title="已跳过冲突撤销记录",
                    content="已移除该条失效的撤销日志，您的当前数据库记录保持完整。",
                    parent=self,
                    duration=3500,
                )
            else:
                InfoBar.error(title="撤销失败", content=str(exc), parent=self, duration=4500)
            return False
        if undone is None:
            InfoBar.info(
                title="无可撤销操作", content="当前账号没有可撤销的最近编辑记录。", parent=self
            )
            return False
        self._state.refresh_current_data()
        InfoBar.success(
            title="撤销成功",
            content=(
                f"已原子回滚上一次 {undone.operation_type} 操作"
                f"（涉及 {undone.affected_count} 条）。"
            ),
            parent=self,
            duration=2500,
        )
        return True
