"""破幕明细页（HistoryInterface）：多条件筛选、多选批量修正、一键重算期数与原子一步撤销。"""

from __future__ import annotations

from typing import Any, cast

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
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
    InfoBar,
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
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import PreviewNoticeBanner


class _BatchEditDialog(QDialog):
    """批量修改选中破幕记录属性弹窗（自动保护手工覆盖标记）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("批量修正选中记录（将标记手工覆盖保护）")
        self.setMinimumWidth(380)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.pool_combo = ComboBox()
        self.pool_combo.addItem("（保持原卡池）", userData=None)
        for pt in ALL_POOL_TYPES:
            self.pool_combo.addItem(state.bundle.rules.pools[pt].display_name, userData=pt)

        self.rarity_combo = ComboBox()
        self.rarity_combo.addItem("（保持原星级）", userData=None)
        self.rarity_combo.addItem("5★", userData=5)
        self.rarity_combo.addItem("4★", userData=4)
        self.rarity_combo.addItem("3★", userData=3)

        self.up_combo = ComboBox()
        self.up_combo.addItem("（保持原 UP 状态）", userData="KEEP")
        self.up_combo.addItem("是（UP 定向）", userData=True)
        self.up_combo.addItem("否（非 UP / 常驻）", userData=False)
        self.up_combo.addItem("清除（未标注）", userData=None)

        self.item_name_edit = LineEdit()
        self.item_name_edit.setPlaceholderText("留空保持原名称")

        form.addRow("卡池类型：", self.pool_combo)
        form.addRow("物品名称：", self.item_name_edit)
        form.addRow("稀有度：", self.rarity_combo)
        form.addRow("是否 UP：", self.up_combo)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def build_updates(self, state: AppState) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        pool_val = self.pool_combo.currentData()
        if pool_val is not None:
            updates["pool_type"] = pool_val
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
    """v1.0 破幕明细页面：多维筛选、多选批量编辑/删除、期数幂等重算与原子一步撤销。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("history_interface")
        self._state = state
        self._visible_records: list[GachaRecord] = []

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(12)

        self._preview_banner = PreviewNoticeBanner()
        root.addWidget(self._preview_banner)

        # 筛选栏卡片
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

        self.unknown_only_chk = CheckBox("仅看未映射 (unknown)")
        self.unknown_only_chk.stateChanged.connect(self.refresh_table)

        filter_layout.addWidget(self.pool_filter)
        filter_layout.addWidget(self.rarity_filter)
        filter_layout.addWidget(self.source_filter)
        filter_layout.addWidget(self.unknown_only_chk)
        filter_layout.addStretch(1)
        root.addWidget(filter_card)

        # 批量操作与原子撤销工具栏
        action_row = QHBoxLayout()
        action_row.setSpacing(10)

        self.batch_edit_btn = PushButton("批量修正选中项")
        self.batch_edit_btn.clicked.connect(self._on_batch_edit)

        self.batch_delete_btn = PushButton("删除选中项")
        self.batch_delete_btn.clicked.connect(self._on_batch_delete)

        self.recalc_btn = PrimaryPushButton("一键重算卡池期数")
        self.recalc_btn.clicked.connect(self.recalculate_banners_action)

        self.undo_btn = PushButton("原子一步撤销")
        self.undo_btn.clicked.connect(self.undo_last_action)

        self.count_lbl = QLabel("共 0 条记录")
        self.count_lbl.setObjectName("MutedText")

        action_row.addWidget(self.batch_edit_btn)
        action_row.addWidget(self.batch_delete_btn)
        action_row.addWidget(self.recalc_btn)
        action_row.addWidget(self.undo_btn)
        action_row.addStretch(1)
        action_row.addWidget(self.count_lbl)
        root.addLayout(action_row)

        # 明细数据表格
        self.table = TableWidget()
        self.table.setColumnCount(9)
        self.table.setHorizontalHeaderLabels(
            ["ID", "服务器时间", "卡池", "物品名称", "规范 ID", "星级", "UP", "手工保护", "来源"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(420)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)

        self._state.data_refreshed.connect(self.refresh_table)
        self._state.config_reloaded.connect(self.refresh_table)
        self._state.theme_changed.connect(self._apply_theme)

        self._apply_theme()
        self.refresh_table()

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self._preview_banner.set_preview_visible(self._state.bundle.has_preview_data, pal)

    def _selected_record_ids(self) -> list[int]:
        model = self.table.selectionModel()
        if model is None:
            return []
        ids: list[int] = []
        for idx in model.selectedRows():
            row = idx.row()
            if 0 <= row < len(self._visible_records):
                ids.append(self._visible_records[row].id)
        return ids

    def refresh_table(self, *_: object) -> None:
        self._preview_banner.set_preview_visible(
            self._state.bundle.has_preview_data, self._state.palette
        )
        acct = self._state.current_account
        if acct is None or acct.id is None:
            self._visible_records = []
            self.table.setRowCount(0)
            self.count_lbl.setText("暂无选中账号")
            return

        pool_val = cast(PoolType | None, self.pool_filter.currentData())
        rarity_val = cast(int | None, self.rarity_filter.currentData())
        source_val = cast(RecordSourceType | None, self.source_filter.currentData())
        only_unknown = self.unknown_only_chk.isChecked()

        records = self._state.db.list_records(
            acct.id,
            pool_type=pool_val,
            rarity=rarity_val,
            source=source_val,
            only_unknown=only_unknown,
        )
        # 页面最新记录排最前便于查阅
        self._visible_records = list(reversed(records))
        self.table.setRowCount(len(self._visible_records))
        self.count_lbl.setText(
            f"共 {len(self._visible_records)} 条（时区：{acct.server_timezone}）"
        )

        for row_idx, rec in enumerate(self._visible_records):
            pool_label = self._state.bundle.rules.pools[rec.pool_type].display_name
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
            for col_idx, txt in enumerate(values):
                self.table.setItem(row_idx, col_idx, QTableWidgetItem(txt))

    def _on_batch_edit(self) -> None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        ids = self._selected_record_ids()
        if not ids:
            InfoBar.warning(title="未选择记录", content="请在表格中选择至少一行记录。", parent=self)
            return

        dlg = _BatchEditDialog(self._state, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        updates = dlg.build_updates(self._state)
        if not updates:
            return
        try:
            changed = self._state.db.batch_update_records(acct.id, ids, updates=updates)
        except DatabaseError as exc:
            InfoBar.error(title="批量修正失败", content=str(exc), parent=self)
            return
        self._state.refresh_current_data()
        InfoBar.success(
            title="批量修正成功",
            content=f"已修改 {changed} 条记录（自动标记手工覆盖保护，支持一步撤销）。",
            parent=self,
        )

    def _on_batch_delete(self) -> None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        ids = self._selected_record_ids()
        if not ids:
            InfoBar.warning(title="未选择记录", content="请在表格中选择要删除的记录。", parent=self)
            return
        deleted = self._state.db.batch_delete_records(acct.id, ids)
        self._state.refresh_current_data()
        InfoBar.success(
            title="已删除选中记录",
            content=f"删除 {deleted} 条记录，点击「原子一步撤销」可完整还原。",
            parent=self,
        )

    def recalculate_banners_action(self) -> int:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return 0
        changed = recalculate_account_banners(self._state.db, acct.id, self._state.bundle.banners)
        self._state.refresh_current_data()
        InfoBar.success(
            title="卡池期数重算完成",
            content=f"回填更新 {changed} 条记录（已严格跳过手工覆盖项）。",
            parent=self,
            duration=2500,
        )
        return changed

    def undo_last_action(self) -> bool:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return False
        undone = self._state.db.undo_last_edit(acct.id)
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
