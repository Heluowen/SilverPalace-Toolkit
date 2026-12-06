"""设置与数据页（SettingsInterface）：多账号时区、主题与缩放、规则只读表、社区包白名单与热备份。"""

from __future__ import annotations

from pathlib import Path
from typing import cast

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QScrollArea,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    ComboBox,
    InfoBar,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    SpinBox,
    TableWidget,
)

from silver_palace.config_loader import (
    CommunityPackSecurityError,
    ConfigValidationError,
    import_community_pack,
)
from silver_palace.models.database import BackupValidationError, DatabaseError
from silver_palace.models.schema import ALL_POOL_TYPES, RegionType
from silver_palace.paths import PathSecurityError
from silver_palace.ui.scaling import (
    SUPPORTED_SCALE_FACTORS,
    ThemeMode,
    scale_factor_to_label,
)
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import PreviewNoticeBanner

COMMON_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("国服固定东八区 (Etc/GMT-8)", "Etc/GMT-8"),
    ("上海时间 (Asia/Shanghai)", "Asia/Shanghai"),
    ("东京时间 (Asia/Tokyo)", "Asia/Tokyo"),
    ("美东夏令时 (America/New_York)", "America/New_York"),
    ("协调世界时 (UTC)", "UTC"),
)


class SettingsInterface(QScrollArea):
    """v1.0 设置与数据安全管理页面。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("settings_interface")
        self._state = state
        self._syncing = False

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(14)

        self._preview_banner = PreviewNoticeBanner()
        root.addWidget(self._preview_banner)

        # 1. 多账号与服务器时区管理
        acct_card = QFrame()
        acct_card.setObjectName("VictoriaCard")
        acct_layout = QVBoxLayout(acct_card)
        acct_layout.setContentsMargins(18, 14, 18, 14)
        acct_layout.setSpacing(10)

        acct_title = QLabel("多账号档案与服务器时区隔离")
        acct_title.setObjectName("SectionTitle")
        acct_layout.addWidget(acct_title)

        acct_grid = QGridLayout()
        acct_grid.setSpacing(10)

        self.uid_edit = LineEdit()
        self.uid_edit.setPlaceholderText("输入游戏 UID")
        self.nickname_edit = LineEdit()
        self.nickname_edit.setPlaceholderText("侦探昵称（默认：白银侦探）")
        self.region_combo = ComboBox()
        self.region_combo.addItem("国服 (cn)", userData="cn")
        self.region_combo.addItem("国际服 (global)", userData="global")
        self.tz_combo = ComboBox()
        for label, tz in COMMON_TIMEZONES:
            self.tz_combo.addItem(label, userData=tz)

        self.add_acct_btn = PrimaryPushButton("创建 / 切换账号")
        self.add_acct_btn.clicked.connect(self.create_account_action)
        self.del_acct_btn = PushButton("删除当前账号")
        self.del_acct_btn.clicked.connect(self._on_delete_current_account)

        acct_grid.addWidget(QLabel("UID："), 0, 0)
        acct_grid.addWidget(self.uid_edit, 0, 1)
        acct_grid.addWidget(QLabel("昵称："), 0, 2)
        acct_grid.addWidget(self.nickname_edit, 0, 3)
        acct_grid.addWidget(QLabel("区服："), 1, 0)
        acct_grid.addWidget(self.region_combo, 1, 1)
        acct_grid.addWidget(QLabel("服务器时区："), 1, 2)
        acct_grid.addWidget(self.tz_combo, 1, 3)

        acct_btn_row = QHBoxLayout()
        acct_btn_row.addWidget(self.add_acct_btn)
        acct_btn_row.addWidget(self.del_acct_btn)
        acct_btn_row.addStretch(1)

        acct_layout.addLayout(acct_grid)
        acct_layout.addLayout(acct_btn_row)
        root.addWidget(acct_card)

        # 2. 外观主题与启动前 QT_SCALE_FACTOR 全局缩放（P2-UI-03）
        ui_card = QFrame()
        ui_card.setObjectName("VictoriaCard")
        ui_layout = QVBoxLayout(ui_card)
        ui_layout.setContentsMargins(18, 14, 18, 14)
        ui_layout.setSpacing(10)

        ui_title = QLabel("《白银之城》液银主题与全局 DPI 缩放")
        ui_title.setObjectName("SectionTitle")
        ui_layout.addWidget(ui_title)

        ui_row = QHBoxLayout()
        ui_row.setSpacing(12)

        self.theme_combo = ComboBox()
        self.theme_combo.addItem("深色模式 · 液银雾都午夜蓝（默认）", userData="dark")
        self.theme_combo.addItem("浅色模式 · 白银晨雾白", userData="light")
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)

        self.scale_combo = ComboBox()
        for factor in SUPPORTED_SCALE_FACTORS:
            self.scale_combo.addItem(scale_factor_to_label(factor), userData=factor)
        self.scale_combo.currentIndexChanged.connect(self._on_scale_changed)

        ui_row.addWidget(QLabel("视觉主题："))
        ui_row.addWidget(self.theme_combo)
        ui_row.addWidget(QLabel("全局缩放（重启生效）："))
        ui_row.addWidget(self.scale_combo)
        ui_row.addStretch(1)
        ui_layout.addLayout(ui_row)

        scale_hint = QLabel(
            "缩放档位将在下次启动创建 QApplication 前统一通过 QT_SCALE_FACTOR 生效，"
            "避免与系统 DPI 叠加错位。"
        )
        scale_hint.setObjectName("MutedText")
        scale_hint.setWordWrap(True)
        ui_layout.addWidget(scale_hint)
        root.addWidget(ui_card)

        # 3. 卡池规则只读预览表与社区 .zip 安全白名单导入（P0-03）
        rules_card = QFrame()
        rules_card.setObjectName("VictoriaCard")
        rules_layout = QVBoxLayout(rules_card)
        rules_layout.setContentsMargins(18, 14, 18, 14)
        rules_layout.setSpacing(10)

        rules_header = QHBoxLayout()
        rules_title = QLabel("当前生效卡池规则与社区数据包更新")
        rules_title.setObjectName("SectionTitle")
        self.import_pack_btn = PrimaryPushButton("导入社区静态数据包 (.zip)")
        self.import_pack_btn.clicked.connect(self._on_import_community_pack)
        rules_header.addWidget(rules_title)
        rules_header.addStretch(1)
        rules_header.addWidget(self.import_pack_btn)
        rules_layout.addLayout(rules_header)

        self.rules_meta_lbl = QLabel("")
        self.rules_meta_lbl.setObjectName("MutedText")
        self.rules_meta_lbl.setWordWrap(True)
        rules_layout.addWidget(self.rules_meta_lbl)

        self.rules_table = TableWidget()
        self.rules_table.setColumnCount(6)
        self.rules_table.setHorizontalHeaderLabels(
            ["卡池", "硬保底", "重置条件", "定向占比", "基础 5★ 率", "上限/继承"]
        )
        self.rules_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.rules_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.rules_table.setFixedHeight(210)
        self.rules_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        rules_layout.addWidget(self.rules_table)
        root.addWidget(rules_card)

        # 4. SQLite 官方在线热备份与安全恢复（P2-SEC-02）
        backup_card = QFrame()
        backup_card.setObjectName("VictoriaCard")
        backup_layout = QVBoxLayout(backup_card)
        backup_layout.setContentsMargins(18, 14, 18, 14)
        backup_layout.setSpacing(10)

        backup_title = QLabel("SQLite 官方在线热备份与安全恢复")
        backup_title.setObjectName("SectionTitle")
        backup_layout.addWidget(backup_title)

        backup_row = QHBoxLayout()
        backup_row.setSpacing(10)
        self.keep_backups_spin = SpinBox()
        self.keep_backups_spin.setRange(1, 50)
        self.keep_backups_spin.setValue(10)

        self.backup_now_btn = PrimaryPushButton("立即执行在线热备份")
        self.backup_now_btn.clicked.connect(self.backup_now_action)
        self.restore_btn = PushButton("从备份安全恢复")
        self.restore_btn.clicked.connect(self._on_restore_backup)

        backup_row.addWidget(QLabel("保留最近备份数："))
        backup_row.addWidget(self.keep_backups_spin)
        backup_row.addWidget(self.backup_now_btn)
        backup_row.addWidget(self.restore_btn)
        backup_row.addStretch(1)
        backup_layout.addLayout(backup_row)

        self.backup_status_lbl = QLabel(f"数据目录：{self._state.paths.data_dir}")
        self.backup_status_lbl.setObjectName("MutedText")
        self.backup_status_lbl.setWordWrap(True)
        backup_layout.addWidget(self.backup_status_lbl)
        root.addWidget(backup_card)

        # 5. 安全隐私与免责声明
        privacy_card = QFrame()
        privacy_card.setObjectName("VictoriaCard")
        privacy_layout = QVBoxLayout(privacy_card)
        privacy_layout.setContentsMargins(18, 14, 18, 14)
        privacy_title = QLabel("安全基线与开源免责声明")
        privacy_title.setObjectName("SectionTitle")
        privacy_body = QLabel(
            "1. 本工具（SilverPalace-Toolkit）基于 MIT 协议开源，默认 100% 本地离线运行。\n"
            "2. 严格零内存读取：v1.0 不扫描游戏进程，社区数据包严禁覆盖采集配置与代码。\n"
            "3. 数据目录受 Win32 DACL 权限隔离；分享长图默认隐藏 UID 并清除全部元数据。"
        )
        privacy_body.setObjectName("MutedText")
        privacy_body.setWordWrap(True)
        privacy_layout.addWidget(privacy_title)
        privacy_layout.addWidget(privacy_body)
        root.addWidget(privacy_card)
        root.addStretch(1)

        self._state.config_reloaded.connect(self._refresh_rules_table)
        self._state.theme_changed.connect(self._apply_theme)

        self._sync_ui_controls()
        self._apply_theme()
        self._refresh_rules_table()

    def _sync_ui_controls(self) -> None:
        self._syncing = True
        try:
            t_idx = 1 if self._state.theme_mode == "light" else 0
            self.theme_combo.setCurrentIndex(t_idx)
            for idx, factor in enumerate(SUPPORTED_SCALE_FACTORS):
                if abs(factor - self._state.scale_factor) < 1e-3:
                    self.scale_combo.setCurrentIndex(idx)
                    break
        finally:
            self._syncing = False

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self._preview_banner.set_preview_visible(self._state.bundle.has_preview_data, pal)
        self._sync_ui_controls()

    def _on_theme_changed(self, index: int) -> None:
        if self._syncing or index < 0:
            return
        mode = cast(ThemeMode, self.theme_combo.itemData(index))
        self._state.set_theme(mode)

    def _on_scale_changed(self, index: int) -> None:
        if self._syncing or index < 0:
            return
        factor = float(self.scale_combo.itemData(index))
        saved = self._state.set_scale_factor(factor)
        InfoBar.info(
            title="缩放档位已保存",
            content=(
                f"已设置为 {scale_factor_to_label(saved)}，"
                "重新启动软件后通过 QT_SCALE_FACTOR 生效。"
            ),
            parent=self,
            duration=3500,
        )

    def create_account_action(self) -> bool:
        uid = self.uid_edit.text().strip()
        if not uid:
            InfoBar.warning(title="请输入 UID", content="创建账号时 UID 不能为空。", parent=self)
            return False
        nickname = self.nickname_edit.text().strip() or "白银侦探"
        region = cast(RegionType, self.region_combo.currentData())
        tz = str(self.tz_combo.currentData())
        acct = self._state.db.create_or_get_account(
            uid, region=region, nickname=nickname, server_timezone=tz
        )
        self.uid_edit.clear()
        self.nickname_edit.clear()
        self._state.refresh_accounts_and_data(preferred_account_id=acct.id)
        InfoBar.success(
            title="账号已就绪",
            content=(
                f"当前已切换至 {acct.nickname} ({acct.region.upper()} · {acct.server_timezone})。"
            ),
            parent=self,
        )
        return True

    def _on_delete_current_account(self) -> None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        try:
            self._state.db.delete_account(acct.id)
        except DatabaseError as exc:
            InfoBar.error(title="删除账号失败", content=str(exc), parent=self, duration=4500)
            return
        self._state.refresh_accounts_and_data()
        InfoBar.success(title="账号已删除", content=f"已移除本地档案 UID {acct.uid}。", parent=self)

    def _refresh_rules_table(self) -> None:
        rules = self._state.bundle.rules
        status_label = (
            "预览/待验证 (preview)" if rules.data_status == "preview" else "已核实 (verified)"
        )
        self.rules_meta_lbl.setText(
            f"状态：{status_label} | 来源：{rules.source} | "
            f"货币：{rules.currency.name} ({rules.currency.per_pull}/抽) | "
            f"规则哈希：{self._state.bundle.rules_hash[:22]}…"
        )
        self.rules_table.setRowCount(len(ALL_POOL_TYPES))
        for row_idx, pt in enumerate(ALL_POOL_TYPES):
            r = rules.pools[pt]
            share_txt = (
                "无 UP" if r.rate_up_share_5star is None else f"{r.rate_up_share_5star * 100:.0f}%"
            )
            limit_txt = (
                f"限 {r.max_pulls} 抽·不继承"
                if r.max_pulls is not None
                else ("跨期继承" if r.hard_pity_carries_over else "不继承")
            )
            cells = [
                r.display_name,
                str(r.hard_pity),
                r.hard_pity_resets_on,
                share_txt,
                f"{r.base_rate_5star * 100:.2f}%",
                limit_txt,
            ]
            for col_idx, txt in enumerate(cells):
                self.rules_table.setItem(row_idx, col_idx, QTableWidgetItem(txt))

    def _on_import_community_pack(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择社区静态数据包 (.zip)",
            str(self._state.paths.data_dir),
            "社区数据包 (*.zip)",
        )
        if not file_path:
            return
        try:
            res = import_community_pack(Path(file_path), self._state.paths)
        except (CommunityPackSecurityError, ConfigValidationError, OSError) as exc:
            InfoBar.error(
                title="社区数据包安全拦截",
                content=str(exc),
                parent=self,
                duration=6000,
            )
            return
        self._state.reload_config_bundle()
        InfoBar.success(
            title="社区数据包导入成功",
            content=(
                f"已应用配置 {len(res.applied_json_files)} 份、"
                f"图标 {len(res.applied_icon_files)} 份（已保持可信状态校验）。"
            ),
            parent=self,
            duration=3500,
        )

    def backup_now_action(self) -> Path | None:
        keep_n = int(self.keep_backups_spin.value())
        try:
            path = self._state.db.backup_database(self._state.paths.backups_dir, keep_last=keep_n)
        except (DatabaseError, OSError, PathSecurityError) as exc:
            InfoBar.error(title="在线热备份失败", content=str(exc), parent=self, duration=4500)
            return None
        self.backup_status_lbl.setText(f"最近热备份：{path.name}（目录：{path.parent}）")
        InfoBar.success(
            title="在线热备份成功",
            content=f"已保存一致快照：{path.name}",
            parent=self,
            duration=3000,
        )
        return path

    def _on_restore_backup(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 SQLite 备份文件恢复",
            str(self._state.paths.backups_dir),
            "SQLite 数据库 (*.db)",
        )
        if not file_path:
            return
        try:
            pre_snap = self._state.db.restore_database(
                Path(file_path), pre_restore_backup_dir=self._state.paths.backups_dir
            )
        except (BackupValidationError, DatabaseError) as exc:
            InfoBar.error(title="安全恢复已拒绝", content=str(exc), parent=self, duration=5000)
            return
        self._state.refresh_accounts_and_data()
        self.backup_status_lbl.setText(f"已恢复备份，原库快照已留存于：{pre_snap.name}")
        InfoBar.success(
            title="安全恢复成功",
            content=f"数据库已恢复，并自动备份恢复前状态至 {pre_snap.name}。",
            parent=self,
            duration=3500,
        )
