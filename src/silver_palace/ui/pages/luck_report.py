"""欧非档案页（LuckReportInterface）：侦探血统认证、QPainter 五维雷达图与破幕卷宗长图导出。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QThread
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CheckBox, PrimaryPushButton, PushButton

from silver_palace.gacha.luck_engine import LuckReport
from silver_palace.paths import PathSecurityError
from silver_palace.sharing.gacha_card import (
    DossierRenderResult,
    render_gacha_dossier,
    save_clean_png,
)
from silver_palace.ui.safe_text import SafeInfoBar as InfoBar
from silver_palace.ui.safe_text import enforce_plain_text_labels
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import pil_to_qpixmap
from silver_palace.ui.widgets.charts import LuckRadarChart
from silver_palace.ui.workers import DossierRenderWorker, LuckWorker, safe_shutdown_qthread


class LuckReportInterface(QScrollArea):
    """v1.0 欧非档案与破幕侦探卷宗分享长图页面（默认隐藏 UID）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("luck_report_interface")
        self._state = state
        self._last_dossier: DossierRenderResult | None = None
        self._luck_worker: LuckWorker | None = None
        self._dossier_worker: DossierRenderWorker | None = None
        self._active_workers: list[QThread] = []
        self._luck_job_seq: int = 0
        self._dossier_job_seq: int = 0

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(14)

        # 顶部血统认证大卡片 + 原生 QPainter 五维雷达图
        top_row = QHBoxLayout()
        top_row.setSpacing(14)

        cert_card = QFrame()
        cert_card.setObjectName("VictoriaCard")
        cert_layout = QVBoxLayout(cert_card)
        cert_layout.setContentsMargins(18, 16, 18, 16)
        cert_layout.setSpacing(8)

        cert_title = QLabel("维多利亚侦探血统认证")
        cert_title.setObjectName("SectionTitle")
        self.grade_score_lbl = QLabel("--")
        self.title_lbl = QLabel("等待评估")
        self.title_lbl.setObjectName("BodyText")
        self.sample_notice_lbl = QLabel("")
        self.sample_notice_lbl.setObjectName("DangerText")
        self.sample_notice_lbl.setVisible(False)

        self.insights_lbl = QLabel("导入破幕记录后自动评定血统等级。")
        self.insights_lbl.setObjectName("BodyText")
        self.insights_lbl.setWordWrap(True)

        self.meta_lbl = QLabel("")
        self.meta_lbl.setObjectName("MutedText")
        self.meta_lbl.setWordWrap(True)

        self.recompute_btn = PrimaryPushButton("重新评估血统")
        self.recompute_btn.clicked.connect(self._on_recompute_clicked)

        cert_layout.addWidget(cert_title)
        cert_layout.addWidget(self.grade_score_lbl)
        cert_layout.addWidget(self.title_lbl)
        cert_layout.addWidget(self.sample_notice_lbl)
        cert_layout.addWidget(self.insights_lbl)
        cert_layout.addWidget(self.meta_lbl)
        cert_layout.addWidget(self.recompute_btn)
        cert_layout.addStretch(1)

        self.radar_chart = LuckRadarChart(palette=self._state.palette)
        top_row.addWidget(cert_card, 1)
        top_row.addWidget(self.radar_chart, 1)
        root.addLayout(top_row)

        # 破幕侦探卷宗长图预览与导出区（P2-SEC-04：默认勾选隐藏 UID）
        share_card = QFrame()
        share_card.setObjectName("VictoriaCard")
        share_layout = QVBoxLayout(share_card)
        share_layout.setContentsMargins(18, 16, 18, 16)
        share_layout.setSpacing(10)

        share_header = QHBoxLayout()
        share_title = QLabel("破幕战报长图")
        share_title.setObjectName("SectionTitle")

        self.hide_uid_checkbox = CheckBox("隐藏 UID")
        self.hide_uid_checkbox.setChecked(True)  # P2-SEC-04 硬性默认隐藏 UID
        self.hide_uid_checkbox.stateChanged.connect(self._on_hide_uid_toggled)

        share_header.addWidget(share_title)
        share_header.addStretch(1)
        share_header.addWidget(self.hide_uid_checkbox)
        share_layout.addLayout(share_header)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.render_btn = PrimaryPushButton("生成战报图")
        self.render_btn.clicked.connect(self._on_render_clicked)
        self.copy_btn = PushButton("复制图片")
        self.copy_btn.clicked.connect(self._copy_to_clipboard)
        self.save_btn = PushButton("保存图片")
        self.save_btn.clicked.connect(self._save_png_dialog)

        btn_row.addWidget(self.render_btn)
        btn_row.addWidget(self.copy_btn)
        btn_row.addWidget(self.save_btn)
        btn_row.addStretch(1)
        share_layout.addLayout(btn_row)

        self.preview_image_lbl = QLabel("点击「生成战报图」预览你的破幕卷宗。")
        self.preview_image_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_image_lbl.setMinimumHeight(240)
        self.preview_image_lbl.setObjectName("MutedText")
        share_layout.addWidget(self.preview_image_lbl)

        root.addWidget(share_card)
        root.addStretch(1)

        self._state.data_refreshed.connect(self._on_data_refreshed)
        self._state.theme_changed.connect(self._apply_theme)

        self._apply_theme()
        enforce_plain_text_labels(self)
        self._on_data_refreshed()

    @property
    def last_dossier(self) -> DossierRenderResult | None:
        return self._last_dossier

    def shutdown_workers(self) -> None:
        """窗口关闭前安全中止并回收全部在途欧非模拟与长图渲染后台线程（C3）。"""
        self._luck_job_seq += 1
        self._dossier_job_seq += 1
        workers = list(self._active_workers)
        self._active_workers.clear()
        self._luck_worker = None
        self._dossier_worker = None
        for worker in workers:
            safe_shutdown_qthread(worker)

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self.radar_chart.set_palette(pal)
        self.grade_score_lbl.setStyleSheet(
            f"color: {pal.accent}; font-size: 32px; font-weight: 700;"
        )

    def _reset_dossier_preview(self) -> None:
        """账号切换、数据更新或重算后清空旧战报图缓存，防止跨账号导出串台。"""
        self._dossier_job_seq += 1
        self._last_dossier = None
        self.render_btn.setEnabled(True)
        self.preview_image_lbl.clear()
        self.preview_image_lbl.setText("点击「生成战报图」预览你的破幕卷宗。")

    def _apply_empty_luck_view(self) -> None:
        self._reset_dossier_preview()
        self.recompute_btn.setEnabled(True)
        self.grade_score_lbl.setText("--")
        self.title_lbl.setText("暂无选中账号")
        self.sample_notice_lbl.setVisible(False)
        self.insights_lbl.setText("请先在「总览手账」导入演示数据或前往「记录同步」导入记录。")
        self.meta_lbl.setText("")
        self.radar_chart.set_report(None)

    def _apply_luck_report_to_ui(self, report: LuckReport) -> None:
        self.recompute_btn.setEnabled(True)
        self.grade_score_lbl.setText(f"{report.grade}  ·  {report.composite_score:.2f} 分")
        self.title_lbl.setText(report.title)
        if report.is_small_sample and report.sample_notice:
            self.sample_notice_lbl.setText(report.sample_notice)
            self.sample_notice_lbl.setVisible(True)
        else:
            self.sample_notice_lbl.setVisible(False)

        lines: list[str] = []
        for hl in report.highlights:
            lines.append(f"★ {hl}")
        for ll in report.lowlights:
            lines.append(f"• {ll}")
        self.insights_lbl.setText("\n".join(lines))

        self.meta_lbl.setText("仅供娱乐参考，不代表未来抽卡概率。")
        self.radar_chart.set_report(report)

    def _apply_dossier_to_ui(self, dossier: DossierRenderResult) -> None:
        self._last_dossier = dossier
        pixmap = pil_to_qpixmap(dossier.image)
        scaled = pixmap.scaledToWidth(
            min(540, max(320, self.width() - 96)),
            Qt.TransformationMode.SmoothTransformation,
        )
        self.preview_image_lbl.setPixmap(scaled)

    def _on_data_refreshed(self, *_: object) -> None:
        self._reset_dossier_preview()
        acct = self._state.current_account
        if acct is None or acct.id is None:
            self._luck_job_seq += 1
            self._apply_empty_luck_view()
            return
        cached = self._state.current_luck
        if cached is not None and cached.account_id == acct.id:
            self._apply_luck_report_to_ui(cached)
            return
        # H17：后台异步执行蒙特卡洛评估，杜绝数据刷新或切换账号时冻结主界面
        self.start_luck_async(simulations=2_000, force=False)

    def _on_recompute_clicked(self) -> None:
        self.start_luck_async(simulations=20_000, force=True)

    def _on_render_clicked(self) -> None:
        self.start_dossier_render_async()

    def _on_hide_uid_toggled(self, _state: int) -> None:
        if self._last_dossier is not None:
            self.start_dossier_render_async()

    def start_luck_async(self, *, simulations: int = 20_000, force: bool = True) -> None:
        """在后台 QThread 运行蒙特卡洛欧非模拟并安全回收线程（H17 / C3）。"""
        acct = self._state.current_account
        if acct is None or acct.id is None:
            self._apply_empty_luck_view()
            return

        if (
            not force
            and self._state.current_luck is not None
            and self._state.current_luck.account_id == acct.id
            and self._state.current_luck.simulations == simulations
        ):
            self._apply_luck_report_to_ui(self._state.current_luck)
            return

        if force:
            self._reset_dossier_preview()

        if self._luck_worker is not None and self._luck_worker.isRunning():
            self._luck_worker.requestInterruption()

        self._luck_job_seq += 1
        job_id = self._luck_job_seq
        account_id = acct.id
        self.recompute_btn.setEnabled(False)
        self.title_lbl.setText(f"正在后台评估血统（{simulations:,} 次模拟）…")

        worker = LuckWorker(
            account_id=account_id,
            records=self._state.current_records,
            rules_config=self._state.bundle.rules,
            rules_hash=self._state.bundle.rules_hash,
            simulations=simulations,
            parent=self,
        )
        worker.finished_report.connect(
            lambda rep, jid=job_id, aid=account_id: self._on_luck_worker_finished(jid, aid, rep)
        )
        worker.failed.connect(lambda err, jid=job_id: self._on_luck_worker_failed(jid, err))
        worker.finished.connect(lambda w=worker: self._on_luck_worker_thread_done(w))
        self._luck_worker = worker
        self._active_workers.append(worker)
        worker.start()

    def _on_luck_worker_finished(self, job_id: int, account_id: int, report_obj: object) -> None:
        if job_id != self._luck_job_seq:
            return
        self.recompute_btn.setEnabled(True)
        acct = self._state.current_account
        if not isinstance(report_obj, LuckReport) or acct is None or acct.id != account_id:
            return
        self._state.set_cached_luck_report(report_obj)
        self._apply_luck_report_to_ui(report_obj)

    def _on_luck_worker_failed(self, job_id: int, reason: str) -> None:
        if job_id != self._luck_job_seq:
            return
        self.recompute_btn.setEnabled(True)
        self.title_lbl.setText("血统评估失败")
        InfoBar.error(title="血统评估失败", content=reason, parent=self, duration=4500)

    def _on_luck_worker_thread_done(self, worker: LuckWorker) -> None:
        if self._luck_worker is worker:
            self._luck_worker = None
            self.recompute_btn.setEnabled(True)
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()

    def start_dossier_render_async(self) -> None:
        """在后台 QThread 渲染 2x 超采样破幕卷宗长图（H17 / C3）。"""
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return
        cached = self._state.current_luck
        if cached is None or cached.account_id != acct.id:
            # 尚未完成评估时先同步兜底 2,000 次再出图（或由当前缓存直接渲染）
            cached = self.refresh_luck(simulations=2_000)
        if cached is None:
            return

        if self._dossier_worker is not None and self._dossier_worker.isRunning():
            self._dossier_worker.requestInterruption()

        self._dossier_job_seq += 1
        job_id = self._dossier_job_seq
        account_id = acct.id
        self.render_btn.setEnabled(False)
        self.preview_image_lbl.setText("正在后台渲染 2x 高清破幕战报长图…")

        worker = DossierRenderWorker(
            account=acct,
            summary=self._state.current_summary,
            luck_report=cached,
            bundle=self._state.bundle,
            paths=self._state.paths,
            hide_uid=self.hide_uid_checkbox.isChecked(),
            parent=self,
        )
        worker.finished_dossier.connect(
            lambda res, jid=job_id, aid=account_id: self._on_dossier_worker_finished(jid, aid, res)
        )
        worker.failed.connect(lambda err, jid=job_id: self._on_dossier_worker_failed(jid, err))
        worker.finished.connect(lambda w=worker: self._on_dossier_worker_thread_done(w))
        self._dossier_worker = worker
        self._active_workers.append(worker)
        worker.start()

    def _on_dossier_worker_finished(
        self, job_id: int, account_id: int, dossier_obj: object
    ) -> None:
        if job_id != self._dossier_job_seq:
            return
        self.render_btn.setEnabled(True)
        acct = self._state.current_account
        if (
            not isinstance(dossier_obj, DossierRenderResult)
            or acct is None
            or acct.id != account_id
        ):
            return
        self._apply_dossier_to_ui(dossier_obj)

    def _on_dossier_worker_failed(self, job_id: int, reason: str) -> None:
        if job_id != self._dossier_job_seq:
            return
        self.render_btn.setEnabled(True)
        self.preview_image_lbl.setText("渲染战报图失败，请重试。")
        InfoBar.error(title="战报长图渲染失败", content=reason, parent=self, duration=4500)

    def _on_dossier_worker_thread_done(self, worker: DossierRenderWorker) -> None:
        if self._dossier_worker is worker:
            self._dossier_worker = None
            self.render_btn.setEnabled(True)
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()

    def refresh_luck(
        self,
        *,
        simulations: int = 20_000,
        force: bool = False,
    ) -> LuckReport | None:
        """同步计算并立即更新血统评估视图（供 --smoke-test 与无头测试直接调用）。"""
        self._luck_job_seq += 1
        acct = self._state.current_account
        if acct is None or acct.id is None:
            self._apply_empty_luck_view()
            return None

        report = self._state.ensure_luck_report(simulations=simulations, force=force)
        if report is None:
            return None
        if force:
            self._reset_dossier_preview()

        self.recompute_btn.setEnabled(True)
        self._apply_luck_report_to_ui(report)
        return report

    def render_preview(self) -> DossierRenderResult | None:
        """同步渲染破幕战报长图预览（供 --smoke-test、剪贴板/保存兜底与无头测试调用）。"""
        acct = self._state.current_account
        if acct is None or acct.id is None:
            return None
        cached = self._state.current_luck
        if cached is not None and cached.account_id == acct.id:
            report: LuckReport | None = cached
        else:
            report = self.refresh_luck(simulations=2_000)
        if report is None:
            return None

        dossier = render_gacha_dossier(
            account=acct,
            summary=self._state.current_summary,
            luck_report=report,
            bundle=self._state.bundle,
            paths=self._state.paths,
            hide_uid=self.hide_uid_checkbox.isChecked(),
        )
        self._apply_dossier_to_ui(dossier)
        return dossier

    def _copy_to_clipboard(self) -> None:
        dossier = self._last_dossier or self.render_preview()
        if dossier is None:
            return
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setPixmap(pil_to_qpixmap(dossier.image))
            InfoBar.success(
                title="已复制到剪贴板",
                content="破幕侦探卷宗长图已写入系统剪贴板，可直接粘贴分享。",
                parent=self,
                duration=2500,
            )

    def _save_png_dialog(self) -> None:
        dossier = self._last_dossier or self.render_preview()
        if dossier is None:
            return
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "保存破幕侦探卷宗长图",
            str(self._state.paths.data_dir / dossier.suggested_filename),
            "PNG 图像 (*.png)",
        )
        if not file_path:
            return
        try:
            saved = save_clean_png(dossier.image, Path(file_path))
        except (OSError, PathSecurityError) as exc:
            InfoBar.error(title="导出 PNG 失败", content=str(exc), parent=self, duration=4500)
            return
        InfoBar.success(
            title="导出成功（已清除元数据）",
            content=f"已保存纯净 PNG：{saved.name}",
            parent=self,
            duration=3000,
        )
