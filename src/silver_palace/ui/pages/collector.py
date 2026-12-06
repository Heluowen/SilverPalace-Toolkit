"""记录同步页（CollectorInterface）：SPGF/CSV 互通、手动补录、演示数据与默认关闭预留采集区。"""

from __future__ import annotations

from pathlib import Path
from typing import cast

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCompleter,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import ComboBox, InfoBar, LineEdit, PrimaryPushButton, PushButton

from silver_palace.gacha.collectors.base import CollectorProgress
from silver_palace.gacha.collectors.file_io import (
    FileIOError,
    export_csv,
    export_spgf_json,
    import_csv,
    import_spgf_json,
)
from silver_palace.models.database import DatabaseError
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    GachaRecordInput,
    PoolType,
    local_time_to_utc_iso8601,
    normalize_utc_iso8601,
    redact_sensitive_text,
    utc_now_iso8601,
)
from silver_palace.paths import PathSecurityError
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import PreviewNoticeBanner
from silver_palace.ui.workers import HttpCollectWorker


class CollectorInterface(QScrollArea):
    """v1.0 记录同步页面（默认启用离线文件/手动/演示；缓存与 HTTP 默认关闭；绝无内存读取）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("collector_interface")
        self._state = state
        self._http_worker: HttpCollectWorker | None = None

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

        # 1. 主推荐区：离线文件互通（SPGF v1 / UTF-8-BOM CSV / 演示数据）
        io_card = QFrame()
        io_card.setObjectName("VictoriaCard")
        io_layout = QVBoxLayout(io_card)
        io_layout.setContentsMargins(18, 14, 18, 14)
        io_layout.setSpacing(10)

        io_title = QLabel("离线记录导入与导出（v1.0 推荐主通道）")
        io_title.setObjectName("SectionTitle")
        io_desc = QLabel(
            "支持 SPGF v1 开放互通 JSON（参考 UIGF v4，支持多账号与跨时区）及 UTF-8-BOM CSV"
            "（自动中和 = + - @ 等公式注入前缀）。纯本地离线运行，零网络外联。"
        )
        io_desc.setObjectName("MutedText")
        io_desc.setWordWrap(True)

        io_btns = QHBoxLayout()
        io_btns.setSpacing(10)
        self.import_spgf_btn = PrimaryPushButton("导入 SPGF v1 JSON")
        self.import_spgf_btn.clicked.connect(self._on_import_spgf)
        self.export_spgf_btn = PushButton("导出 SPGF v1 JSON")
        self.export_spgf_btn.clicked.connect(self._on_export_spgf)
        self.import_csv_btn = PushButton("导入 CSV")
        self.import_csv_btn.clicked.connect(self._on_import_csv)
        self.export_csv_btn = PushButton("导出安全 CSV")
        self.export_csv_btn.clicked.connect(self._on_export_csv)
        self.demo_btn = PushButton("一键载入演示数据")
        self.demo_btn.clicked.connect(self._on_import_demo)

        for btn in (
            self.import_spgf_btn,
            self.export_spgf_btn,
            self.import_csv_btn,
            self.export_csv_btn,
            self.demo_btn,
        ):
            io_btns.addWidget(btn)
        io_btns.addStretch(1)

        io_layout.addWidget(io_title)
        io_layout.addWidget(io_desc)
        io_layout.addLayout(io_btns)
        root.addWidget(io_card)

        # 2. 手动补录卡片（带词典自动补全与自动规范化 item_id）
        manual_card = QFrame()
        manual_card.setObjectName("VictoriaCard")
        manual_layout = QVBoxLayout(manual_card)
        manual_layout.setContentsMargins(18, 14, 18, 14)
        manual_layout.setSpacing(10)

        manual_title = QLabel("手动补录破幕记录")
        manual_title.setObjectName("SectionTitle")
        manual_layout.addWidget(manual_title)

        form = QGridLayout()
        form.setSpacing(10)

        self.pool_combo = ComboBox()
        for pt in ALL_POOL_TYPES:
            self.pool_combo.addItem(self._state.bundle.rules.pools[pt].display_name, userData=pt)

        self.item_name_edit = LineEdit()
        self.item_name_edit.setPlaceholderText("输入角色或动机卡名称（支持中英文别名自动关联）")
        self._refresh_completer()

        self.rarity_combo = ComboBox()
        self.rarity_combo.addItem("5★ 五星", userData=5)
        self.rarity_combo.addItem("4★ 四星", userData=4)
        self.rarity_combo.addItem("3★ 三星", userData=3)

        self.time_edit = LineEdit()
        self.time_edit.setText(utc_now_iso8601())
        self.time_edit.setPlaceholderText("UTC (YYYY-MM-DDTHH:MM:SSZ) 或服务器本地时间")

        self.add_manual_btn = PrimaryPushButton("录入至当前账号")
        self.add_manual_btn.clicked.connect(self.submit_manual_record)

        form.addWidget(QLabel("所属卡池："), 0, 0)
        form.addWidget(self.pool_combo, 0, 1)
        form.addWidget(QLabel("物品名称："), 0, 2)
        form.addWidget(self.item_name_edit, 0, 3)
        form.addWidget(QLabel("星级："), 1, 0)
        form.addWidget(self.rarity_combo, 1, 1)
        form.addWidget(QLabel("抽卡时间："), 1, 2)
        form.addWidget(self.time_edit, 1, 3)
        form.addWidget(self.add_manual_btn, 2, 3)

        manual_layout.addLayout(form)
        root.addWidget(manual_card)

        # 3. 预留采集通道区（默认关闭，P0-02：无内存读取入口）
        reserved_card = QFrame()
        reserved_card.setObjectName("VictoriaCard")
        reserved_layout = QVBoxLayout(reserved_card)
        reserved_layout.setContentsMargins(18, 14, 18, 14)
        reserved_layout.setSpacing(10)

        res_title = QLabel("预留自动采集通道（缓存提取 / 授权 URL 分页拉取）")
        res_title.setObjectName("SectionTitle")

        self.reserved_status_lbl = QLabel("")
        self.reserved_status_lbl.setWordWrap(True)

        url_row = QHBoxLayout()
        url_row.setSpacing(10)
        self.auth_url_edit = LineEdit()
        self.auth_url_edit.setPlaceholderText("仅在官方 HTTPS 白名单激活后，由用户主动粘贴授权 URL")
        self.auth_url_edit.setEchoMode(LineEdit.EchoMode.Password)
        self.fetch_url_btn = PushButton("使用粘贴 URL 拉取")
        self.fetch_url_btn.clicked.connect(self._on_fetch_manual_url)
        url_row.addWidget(self.auth_url_edit, 1)
        url_row.addWidget(self.fetch_url_btn)

        self.progress_lbl = QLabel(
            "备选采集指引：公测后如支持本地临时只读抓包或剪贴板复制官方抽卡记录 URL，"
            "可通过上方粘贴入口在纯内存中完成受限分页拉取（凭据绝不落盘、绝不经第三方转发）。"
        )
        self.progress_lbl.setObjectName("MutedText")
        self.progress_lbl.setWordWrap(True)

        reserved_layout.addWidget(res_title)
        reserved_layout.addWidget(self.reserved_status_lbl)
        reserved_layout.addLayout(url_row)
        reserved_layout.addWidget(self.progress_lbl)
        root.addWidget(reserved_card)
        root.addStretch(1)

        self._state.config_reloaded.connect(self._refresh_config_state)
        self._state.theme_changed.connect(self._apply_theme)

        self._apply_theme()
        self._refresh_config_state()

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self._preview_banner.set_preview_visible(self._state.bundle.has_preview_data, pal)
        self._refresh_config_state()

    def _refresh_completer(self) -> None:
        suggestions: list[str] = []
        for item in self._state.bundle.items.items:
            suggestions.append(item.name)
            suggestions.extend(item.aliases)
        completer = QCompleter(sorted(set(suggestions)), self.item_name_edit)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.item_name_edit.setCompleter(completer)

    def _refresh_config_state(self) -> None:
        self._refresh_completer()
        api_cfg = self._state.bundle.api_profile
        enabled = api_cfg.enabled
        self.auth_url_edit.setEnabled(enabled)
        self.fetch_url_btn.setEnabled(enabled)
        pal = self._state.palette
        if enabled:
            self.reserved_status_lbl.setText(
                f"✓ 已启用受限 HTTPS 采集（白名单域名：{', '.join(api_cfg.allowed_hosts)}）。"
            )
            self.reserved_status_lbl.setStyleSheet(f"color: {pal.emerald}; font-size: 12px;")
        else:
            self.reserved_status_lbl.setText(
                "⏸ 当前默认关闭（configs/api_profile.json enabled=false）："
                "待 2026-12-14 公测实机确认接口来源与合规性后通过配置激活；"
                "v1.0 绝不包含任何游戏进程内存扫描或 OpenProcess 调用。"
            )
            self.reserved_status_lbl.setStyleSheet(f"color: {pal.muted}; font-size: 12px;")

    def _on_import_demo(self) -> None:
        summary = self._state.import_demo_records()
        InfoBar.success(
            title="演示数据导入完成",
            content=f"新增 {summary.inserted_count} 条，跳过重复 {summary.skipped_count} 条。",
            parent=self,
            duration=2500,
        )

    def _on_import_spgf(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, "选择 SPGF v1 JSON 文件", str(self._state.paths.data_dir), "JSON 文件 (*.json)"
        )
        if not file_path:
            return
        try:
            res = import_spgf_json(
                self._state.db, Path(file_path), items_config=self._state.bundle.items
            )
        except (FileIOError, ValueError) as exc:
            InfoBar.error(title="SPGF 导入失败", content=str(exc), parent=self, duration=4500)
            return
        self._state.refresh_accounts_and_data()
        InfoBar.success(
            title="SPGF 导入成功",
            content=(
                f"处理 {res.accounts_touched} 个账号，"
                f"新增 {res.inserted_count} 条，跳过 {res.skipped_count} 条。"
            ),
            parent=self,
            duration=3500,
        )

    def _on_export_spgf(self) -> None:
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "导出 SPGF v1 JSON",
            str(self._state.paths.data_dir / "silver_palace_export_spgf.json"),
            "JSON 文件 (*.json)",
        )
        if not file_path:
            return
        try:
            doc = export_spgf_json(self._state.db, Path(file_path))
        except (FileIOError, OSError, PathSecurityError) as exc:
            InfoBar.error(title="SPGF 导出失败", content=str(exc), parent=self, duration=4500)
            return
        InfoBar.success(
            title="SPGF 导出成功",
            content=f"已导出 {len(doc.accounts)} 个账号的破幕记录。",
            parent=self,
            duration=3000,
        )

    def _on_import_csv(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, "选择 CSV 文件", str(self._state.paths.data_dir), "CSV 文件 (*.csv)"
        )
        if not file_path:
            return
        acct = self._state.current_account
        default_uid = acct.uid if acct is not None else "manual_default"
        default_tz = acct.server_timezone if acct is not None else "Etc/GMT-8"
        try:
            res = import_csv(
                self._state.db,
                Path(file_path),
                items_config=self._state.bundle.items,
                default_uid=default_uid,
                default_timezone=default_tz,
            )
        except (FileIOError, ValueError) as exc:
            InfoBar.error(title="CSV 导入失败", content=str(exc), parent=self, duration=4500)
            return
        self._state.refresh_accounts_and_data()
        InfoBar.success(
            title="CSV 导入成功",
            content=f"新增 {res.inserted_count} 条，跳过 {res.skipped_count} 条。",
            parent=self,
            duration=3000,
        )

    def _on_export_csv(self) -> None:
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "导出防公式注入 CSV（UTF-8-BOM）",
            str(self._state.paths.data_dir / "silver_palace_export.csv"),
            "CSV 文件 (*.csv)",
        )
        if not file_path:
            return
        try:
            written = export_csv(self._state.db, Path(file_path))
        except (FileIOError, OSError, PathSecurityError) as exc:
            InfoBar.error(title="CSV 导出失败", content=str(exc), parent=self, duration=4500)
            return
        InfoBar.success(
            title="安全 CSV 导出成功",
            content=f"已写出 {written} 条记录（UTF-8 with BOM，公式前缀已全量中和）。",
            parent=self,
            duration=3000,
        )

    def submit_manual_record(self) -> bool:
        """提交手动补录记录；若尚未创建账号则自动创建默认本地侦探账号。"""
        acct = self._state.current_account
        if acct is None or acct.id is None:
            acct = self._state.db.create_or_get_account("100000000", nickname="本地白银侦探")
            self._state.refresh_accounts_and_data(preferred_account_id=acct.id)
        if acct.id is None:
            return False

        item_name = self.item_name_edit.text().strip()
        if not item_name:
            InfoBar.warning(
                title="请输入物品名称", content="角色或动机卡名称不能为空。", parent=self
            )
            return False

        pool_type = cast(PoolType, self.pool_combo.currentData())
        rarity = int(self.rarity_combo.currentData())
        raw_time = self.time_edit.text().strip() or utc_now_iso8601()
        try:
            pulled_utc = normalize_utc_iso8601(raw_time)
        except ValueError:
            try:
                pulled_utc = local_time_to_utc_iso8601(raw_time, acct.server_timezone)
            except ValueError as exc:
                InfoBar.error(title="时间格式错误", content=str(exc), parent=self)
                return False

        try:
            rec = self._state.db.add_manual_record(
                acct.id,
                pool_type=pool_type,
                item_name=item_name,
                rarity=rarity,
                pulled_at=pulled_utc,
                items_config=self._state.bundle.items,
            )
        except (DatabaseError, ValueError) as exc:
            InfoBar.error(title="补录失败", content=str(exc), parent=self)
            return False

        self.item_name_edit.clear()
        self.time_edit.setText(utc_now_iso8601())
        self._state.refresh_current_data()
        InfoBar.success(
            title="手动补录成功",
            content=f"已录入 {rec.item_name}（{rec.rarity}★，可在「破幕明细」一步撤销）。",
            parent=self,
            duration=2500,
        )
        return True

    def shutdown_workers(self) -> None:
        """窗口关闭前安全等待后台采集线程结束，防止 QThread 悬空崩溃。"""
        worker = self._http_worker
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            worker.wait(3000)
        self._http_worker = None

    def _on_fetch_manual_url(self) -> None:
        if self._http_worker is not None and self._http_worker.isRunning():
            InfoBar.warning(
                title="拉取进行中",
                content="已有在线拉取任务在运行，请等待当前任务完成。",
                parent=self,
            )
            return
        if not self._state.bundle.api_profile.enabled:
            InfoBar.warning(
                title="采集通道默认关闭",
                content="当前 api_profile.json enabled=false，请待 12/14 公测实机核验后启用。",
                parent=self,
            )
            return

        url = self.auth_url_edit.text().strip()
        if not url:
            InfoBar.warning(title="请先粘贴授权 URL", content="授权链接不能为空。", parent=self)
            return

        acct = self._state.current_account
        if acct is None or acct.id is None:
            acct = self._state.db.create_or_get_account("100000000", nickname="在线同步侦探")
            self._state.refresh_accounts_and_data(preferred_account_id=acct.id)
        if acct.id is None:
            return

        existing_remotes = [
            r.remote_id for r in self._state.db.list_records(acct.id) if r.remote_id is not None
        ]
        self.fetch_url_btn.setEnabled(False)
        self.progress_lbl.setText("正在受限 HTTPS 白名单通道内拉取，请稍候…")
        # 立即清空输入框，防止明文凭据长时间滞留控件内存
        self.auth_url_edit.clear()

        worker = HttpCollectWorker(
            api_profile=self._state.bundle.api_profile,
            auth_url=url,
            items_config=self._state.bundle.items,
            server_timezone=acct.server_timezone,
            uid=acct.uid,
            region=acct.region,
            existing_remote_ids=existing_remotes,
            parent=self,
        )
        worker.progress.connect(self._on_http_progress)
        worker.finished_records.connect(lambda recs, aid=acct.id: self._on_http_finished(aid, recs))
        worker.failed.connect(self._on_http_failed)
        self._http_worker = worker
        worker.start()

    def _on_http_progress(self, event: object) -> None:
        if isinstance(event, CollectorProgress):
            self.progress_lbl.setText(f"{event.message}（已获取 {event.fetched_count} 条）")

    def _on_http_finished(self, account_id: int, records_obj: object) -> None:
        self._http_worker = None
        self.fetch_url_btn.setEnabled(self._state.bundle.api_profile.enabled)
        records = cast(list[GachaRecordInput], records_obj)
        try:
            res = self._state.db.insert_records(account_id, records)
        except (DatabaseError, ValueError) as exc:
            reason = redact_sensitive_text(str(exc))
            self.progress_lbl.setText(f"入库失败：{reason}")
            InfoBar.error(title="记录入库失败", content=reason, parent=self, duration=4500)
            return
        self._state.refresh_current_data()
        self.progress_lbl.setText(
            f"同步完成：新增 {res.inserted_count} 条，跳过重复 {res.skipped_count} 条。"
        )
        InfoBar.success(
            title="HTTP 同步完成",
            content=f"新增 {res.inserted_count} 条，跳过重复 {res.skipped_count} 条。",
            parent=self,
        )

    def _on_http_failed(self, reason: str) -> None:
        self._http_worker = None
        self.fetch_url_btn.setEnabled(self._state.bundle.api_profile.enabled)
        self.progress_lbl.setText(f"拉取失败（已脱敏）：{reason}")
        InfoBar.error(title="拉取失败", content=reason, parent=self, duration=4500)
