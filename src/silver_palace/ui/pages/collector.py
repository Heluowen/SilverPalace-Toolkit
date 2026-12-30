"""记录同步页（CollectorInterface）：SPGF/CSV 互通、手动补录、演示数据与默认关闭预留采集区。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import cast

from PySide6.QtCore import QEvent, QObject, Qt, QThread, Signal
from PySide6.QtGui import QGuiApplication, QShowEvent
from PySide6.QtWidgets import (
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CheckBox, ComboBox, LineEdit, PrimaryPushButton, PushButton, SpinBox

from silver_palace.gacha.collectors.base import CollectorProgress
from silver_palace.gacha.collectors.cache_extractor import (
    CacheExtractionError,
    discover_candidate_cache_files,
    extract_authorized_url_from_text,
)
from silver_palace.gacha.collectors.file_io import (
    FileIOError,
    export_csv,
    export_spgf_json,
    import_csv,
    import_spgf_json,
)
from silver_palace.gacha.collectors.proxy_collector import (
    CapturedPoolBatch,
    ProxyCAManager,
    ProxyCaptureSnapshot,
    ProxyCollectorError,
    ProxySessionDiagnostics,
    SilverPalaceProxySession,
    mask_role_id,
)
from silver_palace.gacha.collectors.window_locator import (
    GameWindowLocateResult,
    WindowProvider,
    locate_game_cache_from_window,
)
from silver_palace.gacha.debut_backfill import (
    DEBUT_POOL_MAX_PULLS,
    build_debut_pool_backfill_records,
    build_debut_pool_notice,
    list_debut_five_star_candidates,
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
from silver_palace.ui.safe_text import SafeInfoBar as InfoBar
from silver_palace.ui.safe_text import ask_plain_question, enforce_plain_text_labels
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import DebutPoolNoticeBanner
from silver_palace.ui.workers import (
    CacheSyncWorker,
    HttpCollectWorker,
    ProxyStopWorker,
    safe_shutdown_qthread,
)


class DebutBackfillDialog(QDialog):
    """首演剧目（新手池）抽满隐藏后的快速批量补录对话框。"""

    def __init__(
        self,
        *,
        state: AppState,
        existing_pulls: int,
        existing_five_star: int,
        max_pulls: int = DEBUT_POOL_MAX_PULLS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._state = state
        self._max_pulls = max_pulls
        pal = state.palette
        self.setWindowTitle("新手池（首演剧目）快速补录")
        self.setMinimumWidth(480)
        self.setStyleSheet(
            build_page_qss(pal)
            + f"QDialog {{ background-color: {pal.surface}; color: {pal.silver}; }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        remaining = max(0, max_pulls - existing_pulls)
        if existing_pulls > 0 and remaining > 0:
            intro = (
                f"当前账号首演剧目已记录 {existing_pulls}/{max_pulls} 抽，"
                f"默认填入剩余 {remaining} 抽，补录后可在「破幕明细」一步撤销。"
            )
        elif existing_pulls >= max_pulls:
            intro = (
                f"当前账号首演剧目已记录 {existing_pulls} 抽（达到 {max_pulls} 抽上限），"
                "若仍需补充记录请确认抽数，录入后可在「破幕明细」一步撤销。"
            )
        else:
            intro = (
                f"公测首演剧目抽满 {max_pulls} 抽后游戏内将隐藏查询入口。"
                "填写总抽数与出货 5★ 角色即可一键补齐统计，支持在「破幕明细」一步撤销。"
            )
        intro_lbl = QLabel(intro)
        intro_lbl.setObjectName("MutedText")
        intro_lbl.setWordWrap(True)
        root.addWidget(intro_lbl)

        grid = QGridLayout()
        grid.setSpacing(10)

        default_pulls = remaining if 0 < remaining <= max_pulls else 1
        self.pulls_spin = SpinBox()
        self.pulls_spin.setRange(1, max(1, remaining))
        self.pulls_spin.setValue(default_pulls)
        self.pulls_spin.setEnabled(remaining > 0)

        self.has_five_check = CheckBox("本次补录包含 5★ 角色出货")
        self.has_five_check.setChecked(existing_five_star == 0)

        self.five_combo = ComboBox()
        for name in list_debut_five_star_candidates(state.bundle.items):
            self.five_combo.addItem(name)
        self.five_custom_edit = LineEdit()
        self.five_custom_edit.setMaxLength(128)
        self.five_custom_edit.setPlaceholderText("或手填未收录的新 5★ 角色名（留空用左侧选项）")

        self.five_index_spin = SpinBox()
        self.five_index_spin.setRange(1, default_pulls)
        self.five_index_spin.setValue(default_pulls)

        self.estimated_check = CheckBox("记不清第几抽出金（按本次补录末尾估算）")
        self.estimated_check.setChecked(True)

        default_four = max(0, min(default_pulls - 1, default_pulls // 10))
        self.four_spin = SpinBox()
        self.four_spin.setRange(0, max(0, default_pulls - 1))
        self.four_spin.setValue(default_four)

        self.time_edit = LineEdit()
        self.time_edit.setText(utc_now_iso8601())
        self.time_edit.setPlaceholderText("参考时间（如 2026-12-14 12:00:00）")

        grid.addWidget(QLabel("补录总抽数："), 0, 0)
        grid.addWidget(self.pulls_spin, 0, 1)
        grid.addWidget(self.has_five_check, 1, 0, 1, 2)
        grid.addWidget(QLabel("出货 5★ 角色："), 2, 0)
        grid.addWidget(self.five_combo, 2, 1)
        grid.addWidget(QLabel("自定义角色名："), 3, 0)
        grid.addWidget(self.five_custom_edit, 3, 1)
        grid.addWidget(QLabel("第几抽出金："), 4, 0)
        grid.addWidget(self.five_index_spin, 4, 1)
        grid.addWidget(self.estimated_check, 5, 0, 1, 2)
        grid.addWidget(QLabel("附带 4★ 数量："), 6, 0)
        grid.addWidget(self.four_spin, 6, 1)
        grid.addWidget(QLabel("补录时间："), 7, 0)
        grid.addWidget(self.time_edit, 7, 1)
        root.addLayout(grid)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = PushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        ok_btn = PrimaryPushButton("一键补录至当前账号")
        ok_btn.setEnabled(remaining > 0)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(ok_btn)
        root.addLayout(btn_row)

        self.pulls_spin.valueChanged.connect(self._sync_bounds)
        self.has_five_check.stateChanged.connect(self._sync_bounds)
        self.estimated_check.stateChanged.connect(self._sync_bounds)
        self._sync_bounds()
        enforce_plain_text_labels(self)

    def _sync_bounds(self) -> None:
        total = self.pulls_spin.value()
        has_five = self.has_five_check.isChecked()
        est = self.estimated_check.isChecked()

        self.five_combo.setEnabled(has_five)
        self.five_custom_edit.setEnabled(has_five)
        self.estimated_check.setEnabled(has_five)
        self.five_index_spin.setRange(1, total)
        if est:
            self.five_index_spin.setValue(total)
        self.five_index_spin.setEnabled(has_five and not est)

        max_four = max(0, total - (1 if has_five else 0))
        self.four_spin.setRange(0, max_four)
        if self.four_spin.value() > max_four:
            self.four_spin.setValue(max_four)

    def selected_five_star_name(self) -> str | None:
        if not self.has_five_check.isChecked():
            return None
        custom = str(self.five_custom_edit.text()).strip()
        if custom:
            return custom
        picked = str(self.five_combo.currentText()).strip()
        return picked or None


class CollectorInterface(QScrollArea):
    """v1.0 记录同步页面（本机定向代理捕获 + 链接/缓存 + 手动补录 + JSON/CSV；绝无内存读取）。"""

    _proxy_snapshot_signal = Signal(object)

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("collector_interface")
        self._state = state
        self._http_worker: HttpCollectWorker | None = None
        self._cache_worker: CacheSyncWorker | None = None
        self._proxy_stop_worker: ProxyStopWorker | None = None
        self._active_workers: list[QThread] = []
        self._proxy_session: SilverPalaceProxySession | None = None
        self._sync_busy_local: bool = False
        self._last_clipboard_digest: str | None = None
        self._window_filter_installed = False

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(14)

        self._debut_notice_banner = DebutPoolNoticeBanner()
        root.addWidget(self._debut_notice_banner)

        # 1. 第一种获取方式：HTTP/URL 链接同步与本地游戏缓存提取（P0-02：默认关闭，绝无内存读取）
        self.http_sync_card = QFrame()
        self.http_sync_card.setObjectName("VictoriaCard")
        reserved_layout = QVBoxLayout(self.http_sync_card)
        reserved_layout.setContentsMargins(18, 14, 18, 14)
        reserved_layout.setSpacing(10)

        res_header = QHBoxLayout()
        res_title = QLabel("一键代理自动捕获 & 链接/缓存同步")
        res_title.setObjectName("SectionTitle")
        self.auto_clipboard_checkbox = CheckBox("切回窗口自动识别剪贴板链接")
        # R6：默认关闭自动剪贴板读取，需用户显式勾选开启（仍可随时手动点击「读取剪贴板」）
        self.auto_clipboard_checkbox.setChecked(False)
        res_header.addWidget(res_title)
        res_header.addStretch(1)
        res_header.addWidget(self.auto_clipboard_checkbox)

        self.reserved_status_lbl = QLabel("")
        self.reserved_status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.reserved_status_lbl.setWordWrap(True)

        # 1-proxy. 公测推荐：本机定向代理一键捕获（攻克一次性 ticket，自动拉取所点卡池全部分页）
        proxy_row = QHBoxLayout()
        proxy_row.setSpacing(8)
        self.proxy_start_btn = PrimaryPushButton("开启代理自动捕获（推荐）")
        self.proxy_start_btn.clicked.connect(self._on_start_proxy_capture)
        self.proxy_stop_import_btn = PushButton("停止并导入数据库")
        self.proxy_stop_import_btn.setEnabled(False)
        self.proxy_stop_import_btn.clicked.connect(self._on_stop_proxy_and_import)
        self.proxy_uninstall_ca_btn = PushButton("卸载本机代理证书")
        self.proxy_uninstall_ca_btn.clicked.connect(self._on_uninstall_proxy_ca)
        proxy_row.addWidget(self.proxy_start_btn)
        proxy_row.addWidget(self.proxy_stop_import_btn)
        proxy_row.addWidget(self.proxy_uninstall_ca_btn)
        proxy_row.addStretch(1)

        self.proxy_status_lbl = QLabel(
            "使用方法：点「开启代理自动捕获」→ 进国服或国际服（亚/美/欧/港澳台）游戏"
            "逐个点开「破幕历史」→ 点「停止并导入数据库」（仅旁路官方抽卡域名，"
            "自动链式兼容 Clash/v2rayN 系统代理，退出自动还原网络；"
            "新手池抽满 50 抽后会隐藏入口，建议抽完前先同步或用下方快速补录）。"
        )
        self.proxy_status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.proxy_status_lbl.setObjectName("MutedText")
        self.proxy_status_lbl.setWordWrap(True)

        # 1a. 粘贴或从剪贴板识别官方 HTTPS 授权 URL 拉取
        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.auth_url_edit = LineEdit()
        self.auth_url_edit.setPlaceholderText("粘贴抽卡记录链接 (HTTP/HTTPS URL)")
        self.auth_url_edit.setEchoMode(LineEdit.EchoMode.Password)
        self.read_clipboard_btn = PushButton("读取剪贴板")
        self.read_clipboard_btn.clicked.connect(
            lambda: self.detect_clipboard_url_action(silent=False)
        )
        self.fetch_url_btn = PushButton("通过链接同步")
        self.fetch_url_btn.clicked.connect(self._on_fetch_manual_url)
        url_row.addWidget(self.auth_url_edit, 1)
        url_row.addWidget(self.read_clipboard_btn)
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

        reserved_layout.addLayout(res_header)
        reserved_layout.addWidget(self.reserved_status_lbl)
        reserved_layout.addLayout(proxy_row)
        reserved_layout.addWidget(self.proxy_status_lbl)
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

        manual_header = QHBoxLayout()
        manual_title = QLabel("手动补录破幕记录")
        manual_title.setObjectName("SectionTitle")
        self.debut_backfill_btn = PushButton("新手池（首演剧目）快速补录")
        self.debut_backfill_btn.clicked.connect(self._on_open_debut_backfill)
        manual_header.addWidget(manual_title)
        manual_header.addStretch(1)
        manual_header.addWidget(self.debut_backfill_btn)
        manual_layout.addLayout(manual_header)

        form = QGridLayout()
        form.setSpacing(10)

        self.pool_combo = ComboBox()
        for pt in ALL_POOL_TYPES:
            self.pool_combo.addItem(self._state.bundle.rules.pools[pt].display_name, userData=pt)

        self.item_name_edit = LineEdit()
        self.item_name_edit.setMaxLength(128)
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
        self._state.data_refreshed.connect(self._refresh_debut_notice)
        self._state.theme_changed.connect(self._apply_theme)
        self._proxy_snapshot_signal.connect(self._on_proxy_snapshot)

        self._apply_theme()
        enforce_plain_text_labels(self)
        self._refresh_config_state()
        self._refresh_debut_notice()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._window_filter_installed:
            top = self.window()
            if top is not None:
                top.installEventFilter(self)
                self._window_filter_installed = True

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if (
            event.type() == QEvent.Type.WindowActivate
            and self.isVisible()
            and self.auto_clipboard_checkbox.isChecked()
        ):
            self.detect_clipboard_url_action(silent=True)
        return super().eventFilter(watched, event)

    def detect_clipboard_url_action(
        self,
        *,
        silent: bool = False,
        clipboard_text: str | None = None,
    ) -> bool:
        """从系统剪贴板只读识别官方白名单 HTTPS 抽卡链接并自动填入（绝不泄露明文凭据）。"""
        if clipboard_text is None:
            clipboard = QGuiApplication.clipboard()
            raw_text = clipboard.text() if clipboard is not None else ""
        else:
            raw_text = clipboard_text

        matched = extract_authorized_url_from_text(raw_text, self._state.bundle.api_profile)
        if matched is None:
            if not silent:
                hint = (
                    "剪贴板中未发现官方白名单 HTTPS 抽卡链接。"
                    if self._state.bundle.api_profile.enabled
                    else "剪贴板中未发现匹配当前白名单的 HTTPS 链接（在线同步待公测后开放）。"
                )
                self.progress_lbl.setText(hint)
                self.progress_lbl.setVisible(True)
                InfoBar.warning(title="未识别到有效链接", content=hint, parent=self, duration=3500)
            return False

        digest = hashlib.sha256(matched.auth_url.encode("utf-8")).hexdigest()
        if silent and digest == self._last_clipboard_digest:
            return False
        self._last_clipboard_digest = digest

        self.auth_url_edit.setText(matched.auth_url)
        self.progress_lbl.setText(
            f"已从剪贴板识别抽卡链接（已脱敏：{matched.redacted_url[:72]}），"
            "点击「通过链接同步」即可拉取。"
        )
        self.progress_lbl.setVisible(True)
        InfoBar.success(
            title="已识别剪贴板链接",
            content="授权链接已自动填入上方输入框（已加密掩码保护）。",
            parent=self,
            duration=3000,
        )
        return True

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self._refresh_config_state()
        self._refresh_debut_notice()

    def _refresh_debut_notice(self, *_: object) -> None:
        pal = self._state.palette
        debut_rule = self._state.bundle.rules.pools["debut_drama"]
        debut_max = debut_rule.max_pulls or debut_rule.hard_pity
        debut_pulls = self._state.current_summary.pools["debut_drama"].total_pulls
        self._debut_notice_banner.update_notice(
            build_debut_pool_notice(debut_pulls, max_pulls=debut_max),
            pal,
        )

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
        proxy_running = self._proxy_session is not None
        any_busy = self._is_any_sync_running()
        self.proxy_start_btn.setEnabled(enabled and not any_busy)
        self.proxy_stop_import_btn.setEnabled(proxy_running and self._proxy_stop_worker is None)
        self.proxy_uninstall_ca_btn.setEnabled(not any_busy)
        self.sync_cache_btn.setEnabled(enabled and not any_busy)
        self.auth_url_edit.setEnabled(enabled and not any_busy)
        self.fetch_url_btn.setEnabled(enabled and not any_busy)
        pal = self._state.palette
        if enabled:
            self.reserved_status_lbl.setText(
                "已适配国服与国际服全大区（CN / Asia / NA / EU / HMT）公测实机协议"
                "（推荐使用下方「开启代理自动捕获」，自动兼容系统代理并全分页拉取）。"
            )
            self.reserved_status_lbl.setStyleSheet(f"color: {pal.emerald}; font-size: 12px;")
        else:
            self.reserved_status_lbl.setText(
                "在线同步暂未开启（等待公测后开放），可先使用下方手动补录或文件导入。"
            )
            self.reserved_status_lbl.setStyleSheet(f"color: {pal.muted}; font-size: 12px;")

    def _on_import_demo(self) -> None:
        if self._is_any_sync_running():
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再导入演示数据。",
                parent=self,
            )
            return
        try:
            summary = self._state.import_demo_records()
        except (FileIOError, DatabaseError, ValueError, OSError) as exc:
            InfoBar.error(title="演示数据导入失败", content=str(exc), parent=self, duration=4500)
            return
        InfoBar.success(
            title="演示数据导入完成",
            content=f"新增 {summary.inserted_count} 条，跳过重复 {summary.skipped_count} 条。",
            parent=self,
            duration=2500,
        )

    def _on_import_spgf(self) -> None:
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再导入 SPGF 文件。",
                parent=self,
            )
            return
        file_path, _ = QFileDialog.getOpenFileName(
            self, "选择 SPGF v1 JSON 文件", str(self._state.paths.data_dir), "JSON 文件 (*.json)"
        )
        if not file_path:
            return
        try:
            res = import_spgf_json(
                self._state.db, Path(file_path), items_config=self._state.bundle.items
            )
        except (FileIOError, DatabaseError, ValueError) as exc:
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
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再导入 CSV 文件。",
                parent=self,
            )
            return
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
        except (FileIOError, DatabaseError, ValueError) as exc:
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
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再执行手动补录。",
                parent=self,
            )
            return False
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

    def submit_debut_backfill(
        self,
        *,
        total_pulls: int,
        five_star_name: str | None = None,
        five_star_pull_index: int | None = None,
        four_star_count: int = 0,
        pulled_at: str | None = None,
        is_estimated_pity: bool = False,
    ) -> int:
        """批量补录首演剧目（新手池）记录并写入原子撤销日志，返回实际新增条数。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前同步任务完成后再执行新手池补录。",
                parent=self,
            )
            return 0
        acct = self._state.current_account
        if acct is None or acct.id is None:
            acct = self._state.db.create_or_get_account("100000000", nickname="本地白银侦探")
            self._state.refresh_accounts_and_data(preferred_account_id=acct.id)
        if acct.id is None:
            return 0

        raw_time = (pulled_at or "").strip() or utc_now_iso8601()
        try:
            pulled_utc = normalize_utc_iso8601(raw_time)
        except ValueError:
            try:
                pulled_utc = local_time_to_utc_iso8601(raw_time, acct.server_timezone)
            except ValueError as exc:
                InfoBar.error(title="时间格式错误", content=str(exc), parent=self)
                return 0

        debut_rule = self._state.bundle.rules.pools["debut_drama"]
        debut_max = debut_rule.max_pulls or debut_rule.hard_pity
        # M12：强制按「已有首演抽数」扣减剩余额度，并按同秒已有 seq_in_batch 偏移避免同秒碰撞
        existing_debut_pulls = self._state.current_summary.pools["debut_drama"].total_pulls
        remaining_quota = max(0, debut_max - existing_debut_pulls)
        if total_pulls > remaining_quota:
            InfoBar.error(
                title="新手池补录超出上限",
                content=(
                    f"首演剧目上限为 {debut_max} 抽，当前账号已记录 {existing_debut_pulls} 抽，"
                    f"最多还可补录 {remaining_quota} 抽。"
                ),
                parent=self,
                duration=4500,
            )
            return 0
        try:
            seq_offset = max(
                0,
                self._state.db.get_next_seq_in_batch(acct.id, "debut_drama", pulled_utc) - 1,
            )
            records = build_debut_pool_backfill_records(
                total_pulls=total_pulls,
                pulled_at_utc=pulled_utc,
                five_star_name=five_star_name,
                five_star_pull_index=five_star_pull_index,
                four_star_count=four_star_count,
                is_estimated_pity=is_estimated_pity,
                items_config=self._state.bundle.items,
                max_pulls=debut_max,
                seq_offset=seq_offset,
            )
            res = self._state.db.insert_records(acct.id, records, record_edit_log=True)
        except (DatabaseError, ValueError) as exc:
            InfoBar.error(title="新手池补录失败", content=str(exc), parent=self)
            return 0

        self._state.refresh_current_data()
        InfoBar.success(
            title="新手池快速补录完成",
            content=(
                f"已为「首演剧目」补录 {res.inserted_count} 条记录"
                f"（跳过重复 {res.skipped_count} 条，可在「破幕明细」一步撤销）。"
            ),
            parent=self,
            duration=3500,
        )
        return res.inserted_count

    def _on_open_debut_backfill(self) -> None:
        debut_stats = self._state.current_summary.pools["debut_drama"]
        debut_rule = self._state.bundle.rules.pools["debut_drama"]
        debut_max = debut_rule.max_pulls or debut_rule.hard_pity
        dlg = DebutBackfillDialog(
            state=self._state,
            existing_pulls=debut_stats.total_pulls,
            existing_five_star=debut_stats.count_5star,
            max_pulls=debut_max,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self.submit_debut_backfill(
            total_pulls=dlg.pulls_spin.value(),
            five_star_name=dlg.selected_five_star_name(),
            five_star_pull_index=(
                None if dlg.estimated_check.isChecked() else dlg.five_index_spin.value()
            ),
            four_star_count=dlg.four_spin.value(),
            pulled_at=dlg.time_edit.text(),
            is_estimated_pity=dlg.estimated_check.isChecked(),
        )

    def shutdown_workers(self) -> None:
        """窗口关闭前安全停止代理（强制还原系统网络代理）并安全回收全部后台线程（C3 / M17）。"""
        self.auth_url_edit.clear()
        if self._proxy_session is not None:
            try:
                self._proxy_session.stop(wait_for_fetches=False)
            finally:
                self._proxy_session = None
        workers = list(self._active_workers)
        self._active_workers.clear()
        self._http_worker = None
        self._cache_worker = None
        self._proxy_stop_worker = None
        self._set_sync_busy(False)
        for worker in workers:
            safe_shutdown_qthread(worker)

    def _set_sync_busy(self, busy: bool) -> None:
        self._sync_busy_local = busy
        self._state.set_sync_busy(busy)

    def _is_any_sync_running(self) -> bool:
        return (
            self._sync_busy_local
            or self._proxy_session is not None
            or (self._proxy_stop_worker is not None and self._proxy_stop_worker.isRunning())
            or (self._http_worker is not None and self._http_worker.isRunning())
            or (self._cache_worker is not None and self._cache_worker.isRunning())
        )

    def _on_start_proxy_capture(self) -> None:
        if self._is_any_sync_running():
            InfoBar.warning(
                title="同步进行中",
                content="已有代理捕获或在线拉取任务在运行。",
                parent=self,
            )
            return
        api_cfg = self._state.bundle.api_profile
        if not api_cfg.enabled:
            InfoBar.warning(
                title="在线同步未开启",
                content="当前配置未启用在线同步。",
                parent=self,
            )
            return

        confirmed = ask_plain_question(
            self,
            "开启本机定向代理捕获",
            "本次捕获将在内存中随机生成一张短期临时本机证书（有效期 4 小时、仅限官方抽卡域名），"
            "并向当前用户根证书库临时注册（无需管理员权限，稍后弹出确认窗口请点「是」）。\n\n"
            "安全承诺：\n"
            "• 证书私钥仅驻留内存、永不写入磁盘；\n"
            "• 仅校验本机当前用户连接，仅旁路《白银之城》官方抽卡域名，其余流量不解密原样透传；\n"
            "• 绝不修改游戏文件、绝不读取游戏内存；\n"
            "• 停止或关闭软件时立即自动还原系统代理并卸载临时证书（弹出删除确认请点「是」）。\n\n"
            "是否立即开启？",
        )
        if not confirmed:
            return

        session = SilverPalaceProxySession(
            data_dir=self._state.paths.data_dir,
            api_profile=api_cfg,
            items_config=self._state.bundle.items,
            on_snapshot=self._proxy_snapshot_signal.emit,
            configure_system_proxy=True,
        )
        try:
            port = session.start()
        except (ProxyCollectorError, OSError) as exc:
            session.stop()
            reason = redact_sensitive_text(str(exc))
            self.proxy_status_lbl.setText(f"启动代理失败：{reason}")
            InfoBar.error(title="启动代理失败", content=reason, parent=self, duration=4500)
            return

        self._proxy_session = session
        self._set_sync_busy(True)
        self._refresh_config_state()
        InfoBar.success(
            title="本机定向代理已就绪",
            content=(
                f"已监听 127.0.0.1:{port}。请切回游戏关闭旧弹窗后重新点开「破幕历史」"
                "（若开着加速器/TUN 模式请先临时关闭），看到捕获完成后再点「停止并导入数据库」！"
            ),
            parent=self,
            duration=6000,
        )

    def _on_proxy_snapshot(self, snap_obj: object) -> None:
        if not isinstance(snap_obj, ProxyCaptureSnapshot):
            return
        if snap_obj.captured_pools:
            summary_parts = [f"{name} {cnt} 条" for name, cnt in snap_obj.captured_pools.items()]
            uid_part = f"UID {snap_obj.role_id_masked} · " if snap_obj.role_id_masked else ""
            status_tail = (
                f"\n当前状态：{snap_obj.status_message}" if snap_obj.status_message else ""
            )
            self.proxy_status_lbl.setText(
                f"监听中（127.0.0.1:{snap_obj.listening_port}）| {uid_part}"
                f"已捕获 {' · '.join(summary_parts)}（共 {snap_obj.total_records} 条）"
                f"{status_tail}"
            )
        else:
            self.proxy_status_lbl.setText(snap_obj.status_message)

    def import_proxy_batches(self, batches: list[CapturedPoolBatch]) -> tuple[int, int]:
        """将代理捕获到的全部卡池批次写入本地 SQLite 并自动创建/切换对应账号。"""
        total_inserted = 0
        total_skipped = 0
        last_acct_id: int | None = None
        for batch in batches:
            nickname = (
                f"白银侦探({batch.server_tag})·{mask_role_id(batch.role_id)}"
                if batch.region == "global" and batch.server_tag
                else f"白银侦探·{mask_role_id(batch.role_id)}"
            )
            acct = self._state.db.create_or_get_account(
                batch.role_id,
                region=batch.region,
                server_timezone=batch.server_timezone,
                nickname=nickname,
            )
            if acct.id is None:
                continue
            last_acct_id = acct.id
            if batch.records:
                res = self._state.db.insert_records(acct.id, list(batch.records))
                total_inserted += res.inserted_count
                total_skipped += res.skipped_count
        if last_acct_id is not None:
            self._state.refresh_accounts_and_data(preferred_account_id=last_acct_id)
        return total_inserted, total_skipped

    def _on_stop_proxy_and_import(self) -> None:
        session = self._proxy_session
        if session is None or self._proxy_stop_worker is not None:
            return
        # H17：异步在后台线程还原系统代理并等待分页拉取收尾，避免主界面冻结长达 37 秒
        self._proxy_session = None
        self.proxy_stop_import_btn.setEnabled(False)
        self.proxy_status_lbl.setText(
            "正在后台还原系统代理、等待分页拉取收尾并卸载临时代理证书"
            "（如弹出 Windows 证书删除确认请点「是」）…"
        )

        worker = ProxyStopWorker(session=session, parent=self)
        worker.finished_batches.connect(
            lambda batches, w=worker: self._on_proxy_stop_finished(batches, w.diagnostics)
        )
        worker.failed.connect(self._on_proxy_stop_failed)
        worker.finished.connect(lambda w=worker: self._on_proxy_stop_thread_done(w))
        self._proxy_stop_worker = worker
        self._active_workers.append(worker)
        self._refresh_config_state()
        worker.start()

    def _on_proxy_stop_thread_done(self, worker: ProxyStopWorker) -> None:
        if self._proxy_stop_worker is worker:
            self._proxy_stop_worker = None
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()
        self._set_sync_busy(False)
        self._refresh_config_state()

    def _on_proxy_stop_finished(
        self,
        batches_obj: object,
        diag_override: ProxySessionDiagnostics | None = None,
    ) -> None:
        batches = cast(list[CapturedPoolBatch], batches_obj)
        diag = (
            diag_override
            if diag_override is not None
            else (
                self._proxy_stop_worker.diagnostics if self._proxy_stop_worker is not None else None
            )
        )
        try:
            if not batches:
                if diag is not None:
                    title, detail = diag.explain_zero_capture()
                else:
                    title = "未捕获到记录"
                    detail = (
                        "已还原系统代理。请确认在代理开启期间于游戏内重新点开过「破幕历史」页面。"
                    )
                self.proxy_status_lbl.setText(detail)
                InfoBar.warning(
                    title=title,
                    content=detail,
                    parent=self,
                    duration=6500,
                )
                return

            try:
                inserted, skipped = self.import_proxy_batches(batches)
            except (DatabaseError, ValueError) as exc:
                reason = redact_sensitive_text(str(exc))
                self.proxy_status_lbl.setText(f"已还原系统代理，但入库失败：{reason}")
                InfoBar.error(title="入库失败", content=reason, parent=self, duration=4500)
                return

            pool_desc = "、".join(f"{b.pool_display_name}({len(b.records)}条)" for b in batches)
            self.proxy_status_lbl.setText(
                f"代理已关闭并还原网络！导入完成：新增 {inserted} 条，"
                f"跳过重复 {skipped} 条（{pool_desc}）。"
            )
            InfoBar.success(
                title="代理同步导入完成",
                content=f"已还原系统代理。新增 {inserted} 条，跳过重复 {skipped} 条。",
                parent=self,
                duration=4500,
            )
        finally:
            self._set_sync_busy(False)
            self._refresh_config_state()

    def _on_proxy_stop_failed(self, reason: str) -> None:
        self._set_sync_busy(False)
        self._refresh_config_state()
        self.proxy_status_lbl.setText(f"停止代理时出现异常：{reason}")
        InfoBar.error(title="停止代理失败", content=reason, parent=self, duration=4500)

    def _on_uninstall_proxy_ca(self) -> None:
        if self._is_any_sync_running():
            InfoBar.warning(
                title="请先停止代理捕获",
                content="请先点击「停止并导入数据库」关闭代理，再卸载本机代理证书。",
                parent=self,
            )
            return
        ca_mgr = ProxyCAManager(self._state.paths.data_dir)
        removed = ca_mgr.uninstall_ca_current_user(remove_files=True)
        if removed:
            self.proxy_status_lbl.setText(
                "已从当前用户证书库彻底卸载本机代理 CA 并清理本地证书文件。"
            )
            InfoBar.success(
                title="已卸载代理证书",
                content="本机代理证书已从当前用户根证书库移除。",
                parent=self,
                duration=3500,
            )
        else:
            InfoBar.warning(
                title="未检测到已安装证书",
                content="当前用户证书库中未找到本工具的代理证书（本地缓存文件已顺手清理）。",
                parent=self,
                duration=3500,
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
        self._set_sync_busy(True)
        self._refresh_config_state()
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
        worker.finished.connect(lambda w=worker: self._on_sync_worker_thread_done(w))
        self._cache_worker = worker
        self._active_workers.append(worker)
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
        self._set_sync_busy(True)
        self._refresh_config_state()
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
        worker.finished.connect(lambda w=worker: self._on_sync_worker_thread_done(w))
        self._http_worker = worker
        self._active_workers.append(worker)
        worker.start()

    def _on_sync_worker_thread_done(self, worker: QThread) -> None:
        if self._http_worker is worker:
            self._http_worker = None
        if self._cache_worker is worker:
            self._cache_worker = None
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()
        if not self._is_any_sync_running():
            self._set_sync_busy(False)
            self._refresh_config_state()

    def _on_http_progress(self, event: object) -> None:
        if isinstance(event, CollectorProgress):
            self.progress_lbl.setText(f"{event.message}（已获取 {event.fetched_count} 条）")

    def _on_http_finished(self, account_id: int, records_obj: object) -> None:
        self.auth_url_edit.clear()
        records = cast(list[GachaRecordInput], records_obj)
        try:
            if self._state.db.get_account(account_id) is None:
                self.progress_lbl.setText("目标账号已不存在，已放弃写入。")
                return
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
        finally:
            self._set_sync_busy(False)
            self._refresh_config_state()

    def _on_http_failed(self, reason: str) -> None:
        self._set_sync_busy(False)
        self._refresh_config_state()
        self.auth_url_edit.clear()
        self.progress_lbl.setText(f"拉取失败（已脱敏）：{reason}")
        InfoBar.error(title="拉取失败", content=reason, parent=self, duration=4500)
