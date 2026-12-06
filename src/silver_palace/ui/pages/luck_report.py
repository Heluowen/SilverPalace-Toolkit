"""欧非档案页（LuckReportInterface）：侦探血统认证、QPainter 四维雷达图与破幕卷宗长图导出。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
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
from qfluentwidgets import CheckBox, InfoBar, PrimaryPushButton, PushButton

from silver_palace.gacha.luck_engine import LuckReport
from silver_palace.paths import PathSecurityError
from silver_palace.sharing.gacha_card import (
    DossierRenderResult,
    render_gacha_dossier,
    save_clean_png,
)
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import build_page_qss
from silver_palace.ui.widgets.cards import PreviewNoticeBanner, pil_to_qpixmap
from silver_palace.ui.widgets.charts import LuckRadarChart


class LuckReportInterface(QScrollArea):
    """v1.0 欧非档案与破幕侦探卷宗分享长图页面（默认隐藏 UID）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("luck_report_interface")
        self._state = state
        self._last_dossier: DossierRenderResult | None = None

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

        # 顶部血统认证大卡片 + 原生 QPainter 四维雷达图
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

        self.insights_lbl = QLabel("导入破幕记录后自动基于固定种子运行蒙特卡洛评估。")
        self.insights_lbl.setObjectName("BodyText")
        self.insights_lbl.setWordWrap(True)

        self.meta_lbl = QLabel("")
        self.meta_lbl.setObjectName("MutedText")
        self.meta_lbl.setWordWrap(True)

        self.recompute_btn = PrimaryPushButton("重新运行 20,000 次固定种子评估")
        self.recompute_btn.clicked.connect(
            lambda: self.refresh_luck(simulations=20_000, force=True)
        )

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
        share_title = QLabel("破幕侦探卷宗战报长图（2x 超采样 · 纯净无元数据 PNG）")
        share_title.setObjectName("SectionTitle")

        self.hide_uid_checkbox = CheckBox("隐藏 UID（推荐，默认开启）")
        self.hide_uid_checkbox.setChecked(True)  # P2-SEC-04 硬性默认隐藏 UID
        self.hide_uid_checkbox.stateChanged.connect(lambda _s: self.render_preview())

        share_header.addWidget(share_title)
        share_header.addStretch(1)
        share_header.addWidget(self.hide_uid_checkbox)
        share_layout.addLayout(share_header)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.render_btn = PrimaryPushButton("生成 / 刷新卷宗长图预览")
        self.render_btn.clicked.connect(self.render_preview)
        self.copy_btn = PushButton("一键复制到剪贴板")
        self.copy_btn.clicked.connect(self._copy_to_clipboard)
        self.save_btn = PushButton("保存纯净 PNG")
        self.save_btn.clicked.connect(self._save_png_dialog)

        btn_row.addWidget(self.render_btn)
        btn_row.addWidget(self.copy_btn)
        btn_row.addWidget(self.save_btn)
        btn_row.addStretch(1)
        share_layout.addLayout(btn_row)

        self.preview_image_lbl = QLabel(
            "点击「生成 / 刷新卷宗长图预览」即可离线渲染 1080px 战报图。"
        )
        self.preview_image_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_image_lbl.setMinimumHeight(240)
        self.preview_image_lbl.setObjectName("MutedText")
        share_layout.addWidget(self.preview_image_lbl)

        root.addWidget(share_card)
        root.addStretch(1)

        self._state.data_refreshed.connect(self._on_data_refreshed)
        self._state.config_reloaded.connect(self._on_data_refreshed)
        self._state.theme_changed.connect(self._apply_theme)

        self._apply_theme()
        self._on_data_refreshed()

    @property
    def last_dossier(self) -> DossierRenderResult | None:
        return self._last_dossier

    def _apply_theme(self, *_: object) -> None:
        pal = self._state.palette
        self.setStyleSheet(build_page_qss(pal))
        self._preview_banner.set_preview_visible(self._state.bundle.has_preview_data, pal)
        self.radar_chart.set_palette(pal)
        self.grade_score_lbl.setStyleSheet(
            f"color: {pal.accent}; font-size: 32px; font-weight: 700;"
        )

    def _reset_dossier_preview(self) -> None:
        """账号切换、数据更新或重算后清空旧战报图缓存，防止跨账号导出串台。"""
        self._last_dossier = None
        self.preview_image_lbl.clear()
        self.preview_image_lbl.setText(
            "点击「生成 / 刷新卷宗长图预览」即可离线渲染 1080px 战报图。"
        )

    def _on_data_refreshed(self, *_: object) -> None:
        self._preview_banner.set_preview_visible(
            self._state.bundle.has_preview_data, self._state.palette
        )
        self._reset_dossier_preview()
        self.refresh_luck(simulations=2_000)

    def refresh_luck(
        self,
        *,
        simulations: int = 20_000,
        force: bool = False,
    ) -> LuckReport | None:
        acct = self._state.current_account
        if acct is None or acct.id is None:
            self._reset_dossier_preview()
            self.grade_score_lbl.setText("--")
            self.title_lbl.setText("暂无选中账号")
            self.sample_notice_lbl.setVisible(False)
            self.insights_lbl.setText("请先在「总览手账」导入演示数据或前往「记录同步」导入记录。")
            self.meta_lbl.setText("")
            self.radar_chart.set_report(None)
            return None

        report = self._state.ensure_luck_report(simulations=simulations, force=force)
        if report is None:
            return None
        if force:
            self._reset_dossier_preview()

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
        if report.up_dimension_redistributed:
            lines.append("※ 当前卡池规则为不歪或无小保底样本，定向命中 30% 权重已按比例重分配。")
        self.insights_lbl.setText("\n".join(lines))

        self.meta_lbl.setText(
            f"模拟次数：{report.simulations:,} | 固定种子：{report.seed_used} | "
            f"算法 v{report.algorithm_version} | 规则哈希：{report.rules_hash[:19]}…\n"
            f"{report.disclaimer}"
        )
        self.radar_chart.set_report(report)
        return report

    def render_preview(self) -> DossierRenderResult | None:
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
        self._last_dossier = dossier

        pixmap = pil_to_qpixmap(dossier.image)
        scaled = pixmap.scaledToWidth(
            min(540, max(320, self.width() - 96)),
            Qt.TransformationMode.SmoothTransformation,
        )
        self.preview_image_lbl.setPixmap(scaled)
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
