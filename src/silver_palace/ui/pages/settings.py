"""设置与数据页（SettingsInterface）：多账号时区、主题与缩放、规则只读表、社区包白名单与热备份。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import cast

from pydantic import ValidationError
from PySide6.QtCore import Qt, QThread, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QScrollArea,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    ComboBox,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    SpinBox,
    TableWidget,
)

from silver_palace import __version__
from silver_palace.config_loader import (
    CommunityPackSecurityError,
    ConfigValidationError,
    import_community_pack,
)
from silver_palace.models.database import BackupValidationError, DatabaseError
from silver_palace.models.migrations import DatabaseMigrationError
from silver_palace.models.schema import ALL_POOL_TYPES, RegionType
from silver_palace.paths import PathSecurityError
from silver_palace.ui.safe_text import SafeInfoBar as InfoBar
from silver_palace.ui.safe_text import ask_plain_question, enforce_plain_text_labels
from silver_palace.ui.scaling import (
    SUPPORTED_SCALE_FACTORS,
    ThemeMode,
    scale_factor_to_label,
)
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.workers import (
    UpdateApplyWorker,
    UpdateCheckWorker,
    safe_shutdown_qthread,
)
from silver_palace.updater import (
    DEFAULT_TRUST_POLICY,
    GITHUB_REPO_URL,
    UpdateApplyResult,
    UpdateCheckResult,
    UpdateSecurityError,
    validate_github_url,
)

COMMON_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("东八区（国服默认）", "Etc/GMT-8"),
    ("上海时间", "Asia/Shanghai"),
    ("东京时间", "Asia/Tokyo"),
    ("美东时间", "America/New_York"),
    ("UTC 标准时", "UTC"),
)
logger = logging.getLogger(__name__)


class SettingsInterface(QScrollArea):
    """v1.0 设置与数据安全管理页面。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("settings_interface")
        self._state = state
        self._syncing = False
        self._update_check_worker: UpdateCheckWorker | None = None
        self._update_apply_worker: UpdateApplyWorker | None = None
        self._active_workers: list[QThread] = []
        self._pending_quit_after_update: bool = False
        self._latest_update_check: UpdateCheckResult | None = None

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(14)

        # 0. 内置 GitHub 版本检测与同步更新卡片
        self.update_card = QFrame()
        self.update_card.setObjectName("VictoriaCard")
        upd_layout = QVBoxLayout(self.update_card)
        upd_layout.setContentsMargins(18, 14, 18, 14)
        upd_layout.setSpacing(10)

        upd_header = QHBoxLayout()
        upd_title = QLabel("软件更新")
        upd_title.setObjectName("SectionTitle")
        self.version_badge_lbl = QLabel(f"当前版本 v{__version__}")
        self.version_badge_lbl.setObjectName("SilverTagBadge")
        upd_header.addWidget(upd_title)
        upd_header.addStretch(1)
        upd_header.addWidget(self.version_badge_lbl)
        upd_layout.addLayout(upd_header)

        self.update_status_lbl = QLabel("点击「检查更新」检测 GitHub 仓库最新版本。")
        self.update_status_lbl.setObjectName("MutedText")
        self.update_status_lbl.setWordWrap(True)
        upd_layout.addWidget(self.update_status_lbl)

        self.update_notes_lbl = QLabel("")
        self.update_notes_lbl.setObjectName("BodyText")
        self.update_notes_lbl.setWordWrap(True)
        self.update_notes_lbl.setVisible(False)
        upd_layout.addWidget(self.update_notes_lbl)

        self.update_progress_bar = QProgressBar()
        self.update_progress_bar.setRange(0, 100)
        self.update_progress_bar.setFixedHeight(8)
        self.update_progress_bar.setTextVisible(False)
        self.update_progress_bar.setVisible(False)
        upd_layout.addWidget(self.update_progress_bar)

        upd_btn_row = QHBoxLayout()
        upd_btn_row.setSpacing(10)
        self.check_update_btn = PrimaryPushButton("检查更新")
        self.check_update_btn.clicked.connect(self.start_update_check)
        self.apply_update_btn = PushButton("立即更新")
        self.apply_update_btn.setEnabled(False)
        self.apply_update_btn.clicked.connect(self._on_apply_update_clicked)
        self.open_github_btn = PushButton("前往 GitHub")
        self.open_github_btn.clicked.connect(self._on_open_github)

        upd_btn_row.addWidget(self.check_update_btn)
        upd_btn_row.addWidget(self.apply_update_btn)
        upd_btn_row.addWidget(self.open_github_btn)
        upd_btn_row.addStretch(1)
        upd_layout.addLayout(upd_btn_row)
        root.addWidget(self.update_card)

        # 1. 多账号与服务器时区管理
        acct_card = QFrame()
        acct_card.setObjectName("VictoriaCard")
        acct_layout = QVBoxLayout(acct_card)
        acct_layout.setContentsMargins(18, 14, 18, 14)
        acct_layout.setSpacing(10)

        acct_title = QLabel("账号管理")
        acct_title.setObjectName("SectionTitle")
        acct_layout.addWidget(acct_title)

        acct_grid = QGridLayout()
        acct_grid.setSpacing(10)

        self.uid_edit = LineEdit()
        self.uid_edit.setMaxLength(64)
        self.uid_edit.setPlaceholderText("输入游戏 UID")
        self.nickname_edit = LineEdit()
        self.nickname_edit.setMaxLength(64)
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

        ui_title = QLabel("外观与缩放")
        ui_title.setObjectName("SectionTitle")
        ui_layout.addWidget(ui_title)

        ui_row = QHBoxLayout()
        ui_row.setSpacing(12)

        self.theme_combo = ComboBox()
        self.theme_combo.addItem("深色模式 · 液银雾都蓝", userData="dark")
        self.theme_combo.addItem("浅色模式 · 白银晨雾白", userData="light")
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)

        self.scale_combo = ComboBox()
        for factor in SUPPORTED_SCALE_FACTORS:
            self.scale_combo.addItem(scale_factor_to_label(factor), userData=factor)
        self.scale_combo.currentIndexChanged.connect(self._on_scale_changed)

        ui_row.addWidget(QLabel("界面主题："))
        ui_row.addWidget(self.theme_combo)
        ui_row.addWidget(QLabel("界面缩放（重启生效）："))
        ui_row.addWidget(self.scale_combo)
        ui_row.addStretch(1)
        ui_layout.addLayout(ui_row)
        root.addWidget(ui_card)

        # 3. 卡池规则只读预览表与社区 .zip 安全白名单导入（P0-03）
        rules_card = QFrame()
        rules_card.setObjectName("VictoriaCard")
        rules_layout = QVBoxLayout(rules_card)
        rules_layout.setContentsMargins(18, 14, 18, 14)
        rules_layout.setSpacing(10)

        rules_header = QHBoxLayout()
        rules_title = QLabel("卡池规则与数据包")
        rules_title.setObjectName("SectionTitle")
        self.import_pack_btn = PrimaryPushButton("导入数据包 (.zip)")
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
            ["卡池", "保底抽数", "保底机制", "UP 占比", "5★ 概率", "卡池说明"]
        )
        self.rules_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.rules_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.rules_table.setFixedHeight(245)
        self.rules_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        rules_layout.addWidget(self.rules_table)
        root.addWidget(rules_card)

        # 4. 数据备份与恢复（P2-SEC-02）
        backup_card = QFrame()
        backup_card.setObjectName("VictoriaCard")
        backup_layout = QVBoxLayout(backup_card)
        backup_layout.setContentsMargins(18, 14, 18, 14)
        backup_layout.setSpacing(10)

        backup_title = QLabel("数据备份与恢复")
        backup_title.setObjectName("SectionTitle")
        backup_layout.addWidget(backup_title)

        backup_row = QHBoxLayout()
        backup_row.setSpacing(10)
        self.keep_backups_spin = SpinBox()
        self.keep_backups_spin.setRange(1, 50)
        self.keep_backups_spin.setValue(10)

        self.backup_now_btn = PrimaryPushButton("立即备份")
        self.backup_now_btn.clicked.connect(self.backup_now_action)
        self.restore_btn = PushButton("恢复备份")
        self.restore_btn.clicked.connect(self._on_restore_backup)

        backup_row.addWidget(QLabel("保留备份份数："))
        backup_row.addWidget(self.keep_backups_spin)
        backup_row.addWidget(self.backup_now_btn)
        backup_row.addWidget(self.restore_btn)
        backup_row.addStretch(1)
        backup_layout.addLayout(backup_row)

        self.backup_status_lbl = QLabel("")
        self.backup_status_lbl.setObjectName("MutedText")
        self.backup_status_lbl.setWordWrap(True)
        self.backup_status_lbl.setVisible(False)
        backup_layout.addWidget(self.backup_status_lbl)
        root.addWidget(backup_card)

        # 5. 关于
        privacy_card = QFrame()
        privacy_card.setObjectName("VictoriaCard")
        privacy_layout = QVBoxLayout(privacy_card)
        privacy_layout.setContentsMargins(18, 14, 18, 14)
        privacy_title = QLabel("关于")
        privacy_title.setObjectName("SectionTitle")
        privacy_body = QLabel("白银之城侦探手账 · 数据仅保存在本机，不会上传您的账号记录。")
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
        enforce_plain_text_labels(self)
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
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再创建或切换账号。",
                parent=self,
            )
            return False
        uid = self.uid_edit.text().strip()
        if not uid:
            InfoBar.warning(title="请输入 UID", content="创建账号时 UID 不能为空。", parent=self)
            return False
        nickname = self.nickname_edit.text().strip() or "白银侦探"
        region = cast(RegionType, self.region_combo.currentData())
        tz = str(self.tz_combo.currentData())
        try:
            acct = self._state.db.create_or_get_account(
                uid, region=region, nickname=nickname, server_timezone=tz
            )
        except (ValidationError, DatabaseError, ValueError) as exc:
            InfoBar.error(title="创建账号失败", content=str(exc), parent=self, duration=4500)
            return False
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
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再删除账号。",
                parent=self,
            )
            return
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        if not ask_plain_question(
            self,
            "确认删除当前账号",
            (
                f"确定要永久删除本地账号「{acct.nickname}」（UID {acct.uid} · "
                f"{acct.region.upper()}）吗？\n\n"
                "此操作将级联删除该账号的全部抽卡记录、撤销快照、图鉴补录与体力日程，"
                "建议删除前先在下方点击「立即备份」。"
            ),
            default_yes=False,
        ):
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
        cur = rules.currency
        self.rules_meta_lbl.setText(
            f"单抽消耗：{cur.per_pull} {cur.name}"
            f"（限时角色：{cur.ticket_name_for('limited_drama')} / "
            f"限时动机：{cur.ticket_name_for('limited_monologue')} / "
            f"常驻：{cur.ticket_name_for('standard_drama')}）  ·  "
            "4★ 基础 6%（综合 13%，10 抽保底 / 20 抽必出 UP）  ·  角色池与武器池 4★/5★ 互不串池"
        )
        self.rules_table.setRowCount(len(ALL_POOL_TYPES))
        for row_idx, pt in enumerate(ALL_POOL_TYPES):
            r = rules.pools[pt]
            share_txt = (
                "无 UP" if r.rate_up_share_5star is None else f"{r.rate_up_share_5star * 100:.0f}%"
            )
            reset_txt = (
                "无小保·必出 UP" if r.hard_pity_resets_on == "rate_up_5star" else "任意 5★ 重置"
            )
            rate_txt = (
                f"{r.base_rate_5star * 100:.1f}%（综合 {r.comprehensive_rate_5star * 100:.1f}%）"
                if r.comprehensive_rate_5star is not None
                else f"{r.base_rate_5star * 100:.1f}%"
            )
            limit_txt = r.pool_scope_note or (
                f"限 {r.max_pulls} 抽·不继承"
                if r.max_pulls is not None
                else ("跨期继承" if r.hard_pity_carries_over else "不继承")
            )
            ticket_txt = cur.ticket_name_for(pt)
            cells = [
                r.display_name,
                f"{r.hard_pity} 抽",
                reset_txt,
                share_txt,
                rate_txt,
                f"{ticket_txt} · {limit_txt}",
            ]
            for col_idx, txt in enumerate(cells):
                self.rules_table.setItem(row_idx, col_idx, QTableWidgetItem(txt))

    def _on_import_community_pack(self) -> None:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再导入数据包。",
                parent=self,
            )
            return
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
        self.backup_status_lbl.setText(f"已备份至：{path.name}")
        self.backup_status_lbl.setVisible(True)
        InfoBar.success(
            title="备份成功",
            content=f"已保存备份：{path.name}",
            parent=self,
            duration=3000,
        )
        return path

    def _on_restore_backup(self) -> None:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再恢复备份，以防数据写入冲突。",
                parent=self,
            )
            return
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
        except (BackupValidationError, DatabaseMigrationError, DatabaseError) as exc:
            InfoBar.error(title="安全恢复已拒绝", content=str(exc), parent=self, duration=5000)
            return
        self._state.refresh_accounts_and_data()
        self.backup_status_lbl.setText(f"已恢复备份（原数据备份：{pre_snap.name}）")
        self.backup_status_lbl.setVisible(True)
        InfoBar.success(
            title="恢复成功",
            content="记录已恢复，原数据已自动留存备份。",
            parent=self,
            duration=3500,
        )

    def shutdown_workers(self) -> None:
        """窗口关闭前安全中止并回收全部更新检测/下载线程（C3：严禁析构运行中 QThread）。"""
        workers = list(self._active_workers)
        self._active_workers.clear()
        self._update_check_worker = None
        self._update_apply_worker = None
        for worker in workers:
            safe_shutdown_qthread(worker)

    def _is_update_busy(self) -> bool:
        return (
            self._update_check_worker is not None and self._update_check_worker.isRunning()
        ) or (self._update_apply_worker is not None and self._update_apply_worker.isRunning())

    def start_update_check(self) -> None:
        """异步检查 GitHub 最新版本。"""
        if self._is_update_busy():
            return
        self.check_update_btn.setEnabled(False)
        self.apply_update_btn.setEnabled(False)
        self.update_progress_bar.setVisible(False)
        self.update_status_lbl.setText("正在连接 GitHub 检查最新版本…")

        worker = UpdateCheckWorker(project_root=self._state.paths.project_root, parent=self)
        worker.finished_check.connect(self.apply_update_check_result)
        worker.failed.connect(self._on_update_check_failed)
        worker.finished.connect(lambda w=worker: self._on_check_worker_thread_done(w))
        self._update_check_worker = worker
        self._active_workers.append(worker)
        worker.start()

    def _on_check_worker_thread_done(self, worker: UpdateCheckWorker) -> None:
        if self._update_check_worker is worker:
            self._update_check_worker = None
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()

    def apply_update_check_result(self, result_obj: object) -> None:
        """将 GitHub 更新检测结果渲染到卡片（支持后台回调与无头单元测试）。"""
        self.check_update_btn.setEnabled(True)
        if not isinstance(result_obj, UpdateCheckResult):
            return

        self._latest_update_check = result_obj
        self.update_status_lbl.setText(result_obj.summary_text)
        notes = result_obj.release_notes.strip()
        if notes:
            preview = notes if len(notes) <= 220 else notes[:217] + "…"
            self.update_notes_lbl.setText(preview)
            self.update_notes_lbl.setVisible(True)
        else:
            self.update_notes_lbl.setVisible(False)

        can_apply = result_obj.has_update and (
            result_obj.update_channel == "git_main"
            or result_obj.installer_asset is not None
            or result_obj.portable_asset is not None
        )
        self.apply_update_btn.setEnabled(can_apply)
        if result_obj.update_channel == "git_main":
            self.apply_update_btn.setText("同步最新代码")
        elif result_obj.has_update:
            self.apply_update_btn.setText(f"立即升级 {result_obj.latest_version}")
        else:
            self.apply_update_btn.setText("已是最新")

        if result_obj.has_update:
            InfoBar.success(
                title="发现新版本",
                content=result_obj.summary_text,
                parent=self,
                duration=4000,
            )
        else:
            InfoBar.info(
                title="检查完成",
                content=result_obj.summary_text,
                parent=self,
                duration=3000,
            )

    def _on_update_check_failed(self, reason: str) -> None:
        self.check_update_btn.setEnabled(True)
        self.update_status_lbl.setText(f"检查更新失败：{reason}")
        InfoBar.error(title="检查更新失败", content=reason, parent=self, duration=4500)

    def _on_apply_update_clicked(self) -> None:
        res = self._latest_update_check
        if res is None or not res.has_update or self._is_update_busy():
            return
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请先停止或等待当前记录同步完成，再执行软件更新。",
                parent=self,
            )
            return

        if res.update_channel == "git_main":
            mode_hint = (
                "将调用本机 git 执行快进同步（git pull --ff-only origin main，依赖本机 Git 配置），"
                "不会修改您的抽卡数据库；如需更强隔离建议下载官方 Release 安装包。"
            )
        elif res.signature_asset is not None:
            mode_hint = (
                "将下载官方安装包并执行独立签名（Ed25519）与 SHA-256 双重校验，"
                "升级前会自动备份本地数据库。"
            )
        elif DEFAULT_TRUST_POLICY.require_detached_signature:
            InfoBar.error(
                title="缺少独立签名文件",
                content=(
                    f"安全策略要求 {res.latest_version} 附带 SHA256SUMS.txt.sig 独立离线签名，"
                    "当前 Release 尚未上传签名文件，已阻止自动升级。"
                ),
                parent=self,
                duration=5500,
            )
            return
        else:
            mode_hint = (
                "将下载安装包并通过 SHA-256 完整性校验，升级前会自动备份本地数据库。\n"
                "安全提示：当前 Release 尚未附带独立离线签名文件，请确认该发布来源可信后再继续。"
            )
        if not ask_plain_question(
            self,
            "确认同步最新版本",
            f"即将更新至 {res.latest_version}。\n\n{mode_hint}\n是否立即开始？",
            default_yes=True,
        ):
            return

        # 更新前自动执行一次数据库热备份，确保玩家数据万无一失
        try:
            self._state.db.backup_database(self._state.paths.backups_dir, keep_last=10)
        except (DatabaseError, OSError, PathSecurityError) as exc:
            logger.warning("更新前自动热备份跳过：%s", exc)

        self._pending_quit_after_update = False
        self.check_update_btn.setEnabled(False)
        self.apply_update_btn.setEnabled(False)
        self.update_progress_bar.setValue(0)
        self.update_progress_bar.setVisible(res.update_channel == "release")
        self.update_status_lbl.setText(
            "正在同步 GitHub 最新代码…"
            if res.update_channel == "git_main"
            else f"正在下载并校验 {res.latest_version} 更新包…"
        )

        worker = UpdateApplyWorker(check_result=res, paths=self._state.paths, parent=self)
        worker.progress.connect(self._on_update_download_progress)
        worker.finished_apply.connect(self._on_update_applied)
        worker.failed.connect(self._on_update_apply_failed)
        worker.finished.connect(lambda w=worker: self._on_apply_worker_thread_done(w))
        self._update_apply_worker = worker
        self._active_workers.append(worker)
        worker.start()

    def _on_apply_worker_thread_done(self, worker: UpdateApplyWorker) -> None:
        if self._update_apply_worker is worker:
            self._update_apply_worker = None
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()
        # C3：仅在 QThread 完全退出（finished 信号触发）后再安全请求应用退出，避免主进程 SIGABRT
        if self._pending_quit_after_update:
            self._pending_quit_after_update = False
            app = QApplication.instance()
            if app is not None:
                QTimer.singleShot(0, app.quit)

    def _on_update_download_progress(self, downloaded: int, total: int) -> None:
        if total > 0:
            pct = max(0, min(100, int(downloaded * 100 / total)))
            self.update_progress_bar.setValue(pct)
            self.update_status_lbl.setText(
                f"正在下载更新包：{downloaded / (1024 * 1024):.1f} MB / "
                f"{total / (1024 * 1024):.1f} MB ({pct}%)"
            )
        else:
            self.update_status_lbl.setText(f"正在下载更新包：{downloaded / (1024 * 1024):.1f} MB…")

    def _on_update_applied(self, applied_obj: object) -> None:
        self.check_update_btn.setEnabled(True)
        self.update_progress_bar.setValue(100)
        if not isinstance(applied_obj, UpdateApplyResult):
            return

        self.update_status_lbl.setText(applied_obj.message)
        InfoBar.success(
            title="更新准备就绪",
            content=applied_obj.message,
            parent=self,
            duration=4500,
        )
        if applied_obj.mode in ("installer_launched", "portable_staged"):
            if self._update_apply_worker is not None and self._update_apply_worker.isRunning():
                self._pending_quit_after_update = True
            else:
                app = QApplication.instance()
                if app is not None:
                    QTimer.singleShot(0, app.quit)

    def _on_update_apply_failed(self, reason: str) -> None:
        self._pending_quit_after_update = False
        self.check_update_btn.setEnabled(True)
        self.apply_update_btn.setEnabled(
            self._latest_update_check is not None and self._latest_update_check.has_update
        )
        self.update_progress_bar.setVisible(False)
        self.update_status_lbl.setText(f"更新失败：{reason}")
        InfoBar.error(title="更新失败", content=reason, parent=self, duration=5000)

    def _on_open_github(self) -> None:
        target = (
            self._latest_update_check.release_url
            if self._latest_update_check is not None
            else GITHUB_REPO_URL
        )
        try:
            safe_url = validate_github_url(target)
        except UpdateSecurityError:
            safe_url = GITHUB_REPO_URL
        QDesktopServices.openUrl(QUrl(safe_url))
