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
from silver_palace.gacha.collectors.cache_extractor import (
    CacheExtractionError,
    discover_candidate_cache_files,
)
from silver_palace.gacha.collectors.file_io import (
    FileIOError,
    export_csv,
    export_spgf_json,
    import_csv,
    import_spgf_json,
)
from silver_palace.gacha.collectors.window_locator import (
    GameWindowLocateResult,
    WindowProvider,
    locate_game_cache_from_window,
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
from silver_palace.ui.workers import CacheSyncWorker, HttpCollectWorker


class CollectorInterface(QScrollArea):
    """v1.0 记录同步页面（离线文件/手动/演示 + 本地游戏缓存只读提取 + 粘贴 URL；绝无内存读取）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("collector_interface")
        self._state = state
        self._http_worker: HttpCollectWorker | None = None
        self._cache_worker: CacheSyncWorker | None = None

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

        # 1. 第一种获取方式：HTTP/URL 链接同步与本地游戏缓存提取（P0-02：默认关闭，绝无内存读取）
        self.http_sync_card = QFrame()
        self.http_sync_card.setObjectName("VictoriaCard")
        reserved_layout = QVBoxLayout(self.http_sync_card)
        reserved_layout.setContentsMargins(18, 14, 18, 14)
        reserved_layout.setSpacing(10)

        res_title = QLabel("通过链接或游戏缓存同步")
        res_title.setObjectName("SectionTitle")

        self.reserved_status_lbl = QLabel("")
        self.reserved_status_lbl.setWordWrap(True)

        # 1a. 粘贴官方 HTTPS 授权 URL 拉取（排在最前）
        url_row = QHBoxLayout()
        url_row.setSpacing(10)
        self.auth_url_edit = LineEdit()
        self.auth_url_edit.setPlaceholderText("粘贴抽卡记录链接 (HTTP/HTTPS URL)")
        self.auth_url_edit.setEchoMode(LineEdit.EchoMode.Password)
        self.fetch_url_btn = PrimaryPushButton("通过链接同步")
        self.fetch_url_btn.clicked.connect(self._on_fetch_manual_url)
        url_row.addWidget(self.auth_url_edit, 1)
        url_row.addWidget(self.fetch_url_btn)

        # 1b. 自动定位运行中的游戏窗口 + 本地游戏缓存路径选择与检测
        cache_input_row = QHBoxLayout()
        cache_input_row.setSpacing(8)
        self.cache_path_edit = LineEdit()
        self.cache_path_edit.setPlaceholderText(
            "自动定位运行中的游戏窗口，或手动选择游戏目录/缓存文件"
        )
        self.auto_locate_btn = PushButton("自动定位游戏窗口")
        self.auto_locate_btn.clicked.connect(lambda: self.auto_locate_game_action())
        cache_input_row.addWidget(self.cache_path_edit, 1)
        cache_input_row.addWidget(self.auto_locate_btn)

        cache_btn_row = QHBoxLayout()
        cache_btn_row.setSpacing(8)
        self.browse_cache_dir_btn = PushButton("选择游戏目录")
        self.browse_cache_dir_btn.clicked.connect(self._on_browse_cache_dir)
        self.browse_cache_file_btn = PushButton("选择缓存文件")
        self.browse_cache_file_btn.clicked.connect(self._on_browse_cache_file)
        self.probe_cache_btn = PushButton("检测缓存")
        self.probe_cache_btn.clicked.connect(self.probe_cache_path_action)
        self.sync_cache_btn = PushButton("从缓存获取抽卡历史")
        self.sync_cache_btn.clicked.connect(self._on_sync_from_cache)

        cache_btn_row.addWidget(self.browse_cache_dir_btn)
        cache_btn_row.addWidget(self.browse_cache_file_btn)
        cache_btn_row.addWidget(self.probe_cache_btn)
        cache_btn_row.addWidget(self.sync_cache_btn)
        cache_btn_row.addStretch(1)

        self.progress_lbl = QLabel("")
        self.progress_lbl.setObjectName("MutedText")
        self.progress_lbl.setWordWrap(True)
        self.progress_lbl.setVisible(False)

        reserved_layout.addWidget(res_title)
        reserved_layout.addWidget(self.reserved_status_lbl)
        reserved_layout.addLayout(url_row)
        reserved_layout.addLayout(cache_input_row)
        reserved_layout.addLayout(cache_btn_row)
        reserved_layout.addWidget(self.progress_lbl)
        root.addWidget(self.http_sync_card)

        # 2. 第二种获取方式：手动补录卡片（带词典自动补全与自动规范化 item_id）
        self.manual_card = QFrame()
        self.manual_card.setObjectName("VictoriaCard")
        manual_layout = QVBoxLayout(self.manual_card)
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
        self.item_name_edit.setPlaceholderText("输入角色或武器名称")
        self._refresh_completer()

        self.rarity_combo = ComboBox()
        self.rarity_combo.addItem("5★ 五星", userData=5)
        self.rarity_combo.addItem("4★ 四星", userData=4)
        self.rarity_combo.addItem("3★ 三星", userData=3)

        self.time_edit = LineEdit()
        self.time_edit.setText(utc_now_iso8601())
        self.time_edit.setPlaceholderText("抽卡时间（如 2026-12-14 12:00:00）")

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
        root.addWidget(self.manual_card)

        # 3. 第三种获取方式：导入与导出 JSON / CSV 记录文件
        self.file_io_card = QFrame()
        self.file_io_card.setObjectName("VictoriaCard")
        io_layout = QVBoxLayout(self.file_io_card)
        io_layout.setContentsMargins(18, 14, 18, 14)
        io_layout.setSpacing(10)

        io_title = QLabel("导入与导出记录文件")
        io_title.setObjectName("SectionTitle")

        io_btns = QHBoxLayout()
        io_btns.setSpacing(10)
        self.import_spgf_btn = PrimaryPushButton("导入 JSON")
        self.import_spgf_btn.clicked.connect(self._on_import_spgf)
        self.export_spgf_btn = PushButton("导出 JSON")
        self.export_spgf_btn.clicked.connect(self._on_export_spgf)
        self.import_csv_btn = PushButton("导入 CSV")
        self.import_csv_btn.clicked.connect(self._on_import_csv)
        self.export_csv_btn = PushButton("导出 CSV")
        self.export_csv_btn.clicked.connect(self._on_export_csv)
        self.demo_btn = PushButton("载入演示数据")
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
        io_layout.addLayout(io_btns)
        root.addWidget(self.file_io_card)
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
        self.sync_cache_btn.setEnabled(enabled)
        self.auth_url_edit.setEnabled(enabled)
        self.fetch_url_btn.setEnabled(enabled)
        pal = self._state.palette
        if enabled:
            self.reserved_status_lbl.setText(
                "已开启在线同步，可直接粘贴链接或选择游戏目录自动提取。"
            )
            self.reserved_status_lbl.setStyleSheet(f"color: {pal.emerald}; font-size: 12px;")
        else:
            self.reserved_status_lbl.setText(
                "在线同步暂未开启（等待公测后开放），可先使用下方手动补录或文件导入。"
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
        for worker in (self._http_worker, self._cache_worker):
            if worker is not None and worker.isRunning():
                worker.requestInterruption()
                worker.wait(3000)
        self._http_worker = None
        self._cache_worker = None

    def _is_any_sync_running(self) -> bool:
        return (self._http_worker is not None and self._http_worker.isRunning()) or (
            self._cache_worker is not None and self._cache_worker.isRunning()
        )

    def _on_browse_cache_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择《白银之城》游戏安装或缓存目录", str(self._state.paths.project_root)
        )
        if chosen:
            self.cache_path_edit.setText(chosen)

    def _on_browse_cache_file(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "选择 WebView 缓存文件 (data_2) 或游戏日志 (.log)",
            str(self._state.paths.project_root),
            "缓存与日志文件 (data_* *.log);;所有文件 (*.*)",
        )
        if chosen:
            self.cache_path_edit.setText(chosen)

    def auto_locate_game_action(
        self,
        *,
        window_provider: WindowProvider | None = None,
    ) -> GameWindowLocateResult | None:
        """检测运行中的《白银之城》游戏窗口并自动填充游戏目录与缓存位置（纯只读）。"""
        result = locate_game_cache_from_window(
            self._state.bundle.api_profile,
            window_provider=window_provider,
            current_project_root=self._state.paths.project_root,
        )
        if result is None:
            self.progress_lbl.setText(
                "未检测到运行中的《白银之城》游戏窗口，请先启动游戏后再试，或手动选择目录。"
            )
            self.progress_lbl.setVisible(True)
            InfoBar.warning(
                title="未检测到游戏窗口",
                content="请先启动《白银之城》并在游戏内打开一次抽卡记录页后再试。",
                parent=self,
                duration=4000,
            )
            return None

        self.cache_path_edit.setText(str(result.cache_target_path))
        if result.cache_files:
            newest = result.cache_files[0]
            self.progress_lbl.setText(
                f"已定位游戏窗口「{result.window_title}」，"
                f"发现 {len(result.cache_files)} 个缓存文件（最新：{newest.relative_label}）。"
            )
            self.progress_lbl.setVisible(True)
            InfoBar.success(
                title="已自动定位游戏缓存",
                content=(
                    f"已识别「{result.window_title}」并定位 {len(result.cache_files)} 个缓存文件。"
                ),
                parent=self,
                duration=3500,
            )
        else:
            self.progress_lbl.setText(
                f"已定位游戏窗口「{result.window_title}」目录，但暂未发现缓存文件，"
                "请先在游戏内打开一次抽卡记录页后再点「检测缓存」。"
            )
            self.progress_lbl.setVisible(True)
            InfoBar.warning(
                title="已定位游戏目录",
                content="暂未发现抽卡缓存，建议先在游戏内打开一次抽卡历史页后再检测。",
                parent=self,
                duration=4000,
            )
        return result

    def probe_cache_path_action(self) -> int:
        """纯离线探测所选目录/文件下的候选缓存与日志文件（零网络外联、零读取凭据）。"""
        raw = self.cache_path_edit.text().strip()
        if not raw:
            InfoBar.warning(
                title="请先选择目录或文件",
                content="请先选择《白银之城》游戏安装目录或 WebView 缓存文件。",
                parent=self,
            )
            return 0
        try:
            found = discover_candidate_cache_files(
                Path(raw), self._state.bundle.api_profile, include_heuristics=True
            )
        except (CacheExtractionError, PathSecurityError, OSError) as exc:
            self.progress_lbl.setText(f"缓存检测失败：{exc}")
            self.progress_lbl.setVisible(True)
            InfoBar.error(title="缓存检测失败", content=str(exc), parent=self, duration=4500)
            return 0

        if not found:
            self.progress_lbl.setText("未发现缓存文件，请先在游戏内打开抽卡记录页后再试。")
            self.progress_lbl.setVisible(True)
            InfoBar.warning(
                title="未找到缓存文件",
                content="建议在游戏内先打开一次「破幕历史记录」页面后再试。",
                parent=self,
                duration=4000,
            )
            return 0

        self.progress_lbl.setText(
            f"已检测到 {len(found)} 个缓存文件（最新：{found[0].relative_label}）。"
        )
        self.progress_lbl.setVisible(True)
        InfoBar.success(
            title="已找到缓存文件",
            content=f"检测到 {len(found)} 个缓存文件。",
            parent=self,
            duration=3000,
        )
        return len(found)

    def _on_sync_from_cache(self) -> None:
        if self._is_any_sync_running():
            InfoBar.warning(
                title="同步进行中",
                content="已有在线拉取任务在运行，请等待当前任务完成。",
                parent=self,
            )
            return
        if not self._state.bundle.api_profile.enabled:
            InfoBar.warning(
                title="缓存同步默认关闭",
                content=(
                    "当前 api_profile.json enabled=false，待 12/14 公测实机核验官方域名后启用。"
                ),
                parent=self,
            )
            return

        raw_path = self.cache_path_edit.text().strip()
        if not raw_path:
            InfoBar.warning(
                title="请先选择游戏或缓存目录",
                content="请先指定《白银之城》安装目录或 WebView 缓存文件。",
                parent=self,
            )
            return

        acct = self._state.current_account
        if acct is None or acct.id is None:
            acct = self._state.db.create_or_get_account("100000000", nickname="缓存同步侦探")
            self._state.refresh_accounts_and_data(preferred_account_id=acct.id)
        if acct.id is None:
            return

        existing_remotes = [
            r.remote_id for r in self._state.db.list_records(acct.id) if r.remote_id is not None
        ]
        self.sync_cache_btn.setEnabled(False)
        self.fetch_url_btn.setEnabled(False)
        self.progress_lbl.setText("正在读取缓存并同步记录…")
        self.progress_lbl.setVisible(True)

        worker = CacheSyncWorker(
            api_profile=self._state.bundle.api_profile,
            game_root=Path(raw_path),
            temp_root=self._state.paths.temp_dir,
            items_config=self._state.bundle.items,
            server_timezone=acct.server_timezone,
            uid=acct.uid,
            region=acct.region,
            existing_remote_ids=existing_remotes,
            parent=self,
        )
        worker.source_matched.connect(self._on_cache_source_matched)
        worker.progress.connect(self._on_http_progress)
        worker.finished_records.connect(lambda recs, aid=acct.id: self._on_http_finished(aid, recs))
        worker.failed.connect(self._on_http_failed)
        self._cache_worker = worker
        worker.start()

    def _on_cache_source_matched(self, source_label: str, redacted_url: str) -> None:
        self.progress_lbl.setText(
            f"已从本地缓存 [{source_label}] 提取授权链接（已脱敏：{redacted_url[:64]}…），开始拉取…"
        )

    def _on_fetch_manual_url(self) -> None:
        if self._is_any_sync_running():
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
        self.sync_cache_btn.setEnabled(False)
        self.fetch_url_btn.setEnabled(False)
        self.progress_lbl.setText("正在同步抽卡记录，请稍候…")
        self.progress_lbl.setVisible(True)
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
        self._cache_worker = None
        enabled = self._state.bundle.api_profile.enabled
        self.sync_cache_btn.setEnabled(enabled)
        self.fetch_url_btn.setEnabled(enabled)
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
            title="抽卡记录同步完成",
            content=f"新增 {res.inserted_count} 条，跳过重复 {res.skipped_count} 条。",
            parent=self,
        )

    def _on_http_failed(self, reason: str) -> None:
        self._http_worker = None
        self._cache_worker = None
        enabled = self._state.bundle.api_profile.enabled
        self.sync_cache_btn.setEnabled(enabled)
        self.fetch_url_btn.setEnabled(enabled)
        self.progress_lbl.setText(f"拉取失败（已脱敏）：{reason}")
        InfoBar.error(title="拉取失败", content=reason, parent=self, duration=4500)
