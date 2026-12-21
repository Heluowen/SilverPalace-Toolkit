"""全原生 PySide6 QPainter 矢量图表（环形饼图、出金分布柱状图、五维欧气雷达图，P2-UI-01）。"""

from __future__ import annotations

import math
from collections.abc import Sequence

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPaintEvent,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from silver_palace.gacha.luck_engine import LuckReport
from silver_palace.gacha.stats import GoldPullEvent, effective_gold_cost
from silver_palace.ui.theme import DARK_PALETTE, VictoriaPalette


class RarityPieChart(QWidget):
    """原生 QPainter 抗锯齿星级分布环形饼图（随深浅主题即时重绘零闪烁）。"""

    def __init__(
        self,
        *,
        palette: VictoriaPalette = DARK_PALETTE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self._count_5 = 0
        self._count_4 = 0
        self._count_3 = 0
        self.setMinimumWidth(280)
        self.setFixedHeight(220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_palette(self, palette: VictoriaPalette) -> None:
        self._palette = palette
        self.update()

    def set_data(self, count_5: int, count_4: int, count_3: int) -> None:
        self._count_5 = max(0, count_5)
        self._count_4 = max(0, count_4)
        self._count_3 = max(0, count_3)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        pal = self._palette

        # 外框背景卡片
        card_rect = QRectF(1.0, 1.0, max(2.0, w - 2.0), max(2.0, h - 2.0))
        painter.setBrush(QColor(pal.surface))
        painter.setPen(QPen(QColor(pal.border), 1.0))
        painter.drawRoundedRect(card_rect, 12.0, 12.0)

        # 标题
        title_font = QFont(self.font())
        title_font.setPointSize(10)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor(pal.silver))
        painter.drawText(QRectF(16.0, 10.0, w - 32.0, 22.0), "星级产出占比")

        total = self._count_5 + self._count_4 + self._count_3
        ring_area_h = max(80.0, h - 46.0)
        ring_diam = min(ring_area_h - 14.0, w * 0.44)
        ring_diam = max(72.0, ring_diam)
        ring_x = 24.0
        ring_y = 38.0 + (ring_area_h - ring_diam) / 2.0
        ring_rect = QRectF(ring_x, ring_y, ring_diam, ring_diam)
        pen_width = max(12.0, ring_diam * 0.19)
        arc_rect = ring_rect.adjusted(
            pen_width / 2.0, pen_width / 2.0, -pen_width / 2.0, -pen_width / 2.0
        )

        segments = [
            ("5★ 五星", self._count_5, QColor(pal.gold)),
            ("4★ 四星", self._count_4, QColor(pal.purple)),
            ("3★ 三星", self._count_3, QColor(pal.muted)),
        ]

        if total == 0:
            empty_pen = QPen(QColor(pal.track), pen_width)
            painter.setPen(empty_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(arc_rect)
        else:
            start_angle = 90.0 * 16.0
            for _, count, color in segments:
                if count <= 0:
                    continue
                span_deg = (count / total) * 360.0
                span_16 = -span_deg * 16.0
                seg_pen = QPen(color, pen_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
                painter.setPen(seg_pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawArc(arc_rect, round(start_angle), round(span_16))
                start_angle += span_16

        # 中心汇总文字（精简排版确保在任意 DPI 下完整居中留白于空心环内）
        center_font = QFont(self.font())
        center_font.setPointSize(10)
        center_font.setBold(True)
        painter.setFont(center_font)
        painter.setPen(QColor(pal.silver))
        painter.drawText(
            QRectF(ring_x, ring_y + ring_diam * 0.27, ring_diam, 22.0),
            Qt.AlignmentFlag.AlignCenter,
            f"{total} 抽",
        )
        sub_font = QFont(self.font())
        sub_font.setPointSize(8)
        painter.setFont(sub_font)
        painter.setPen(QColor(pal.gold if total > 0 else pal.muted))
        rate_str = f"{(self._count_5 / total) * 100:.1f}%" if total > 0 else "--"
        painter.drawText(
            QRectF(ring_x, ring_y + ring_diam * 0.52, ring_diam, 20.0),
            Qt.AlignmentFlag.AlignCenter,
            rate_str,
        )

        # 右侧图例
        legend_x = ring_x + ring_diam + 24.0
        legend_w = max(80.0, w - legend_x - 14.0)
        legend_y0 = ring_y + max(6.0, (ring_diam - 84.0) / 2.0)
        legend_font = QFont(self.font())
        legend_font.setPointSize(9)
        painter.setFont(legend_font)

        for idx, (label, count, color) in enumerate(segments):
            ly = legend_y0 + idx * 28.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(legend_x, ly + 4.0, 10.0, 10.0), 3.0, 3.0)

            pct = (count / total) * 100.0 if total > 0 else 0.0
            painter.setPen(QColor(pal.silver))
            painter.drawText(
                QRectF(legend_x + 16.0, ly, legend_w - 16.0, 20.0),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                f"{label}：{count} ({pct:.1f}%)",
            )

        painter.end()


class PityHistogramChart(QWidget):
    """原生 QPainter 抗锯齿五星出金抽数分布柱状图。"""

    def __init__(
        self,
        *,
        palette: VictoriaPalette = DARK_PALETTE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self._hard_pity = 100
        self._only_rate_up = False
        self._bins: list[tuple[str, int, str]] = []
        self.setMinimumWidth(300)
        self.setFixedHeight(220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_palette(self, palette: VictoriaPalette) -> None:
        self._palette = palette
        self.update()

    def set_events(
        self,
        events: Sequence[GoldPullEvent],
        *,
        hard_pity: int = 100,
        hard_pity_resets_on: str = "any_5star",
        only_rate_up: bool = False,
    ) -> None:
        self._hard_pity = max(1, hard_pity)
        self._only_rate_up = only_rate_up
        bucket_count = min(5, self._hard_pity)
        edges = [round(i * self._hard_pity / bucket_count) for i in range(bucket_count + 1)]
        ranges = [(edges[idx] + 1, edges[idx + 1]) for idx in range(bucket_count)]
        counts = [0] * bucket_count
        labels: list[str] = []
        colors: list[str] = []

        for idx, (lo, hi) in enumerate(ranges):
            labels.append(f"{lo}" if lo == hi else f"{lo}-{hi}")
            if idx <= 1 and idx < bucket_count - 1:
                colors.append("emerald")
            elif idx == bucket_count - 1:
                colors.append("crimson")
            else:
                colors.append("gold")

        filtered = [ev for ev in events if ev.is_rate_up is True] if only_rate_up else list(events)
        for ev in filtered:
            cost = effective_gold_cost(ev, hard_pity_resets_on=hard_pity_resets_on)
            pos = min(max(1, cost), self._hard_pity)
            b_idx = bucket_count - 1
            for idx, (lo, hi) in enumerate(ranges):
                if lo <= pos <= hi:
                    b_idx = idx
                    break
            counts[b_idx] += 1

        self._bins = [(labels[i], counts[i], colors[i]) for i in range(bucket_count)]
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        pal = self._palette

        painter.setBrush(QColor(pal.surface))
        painter.setPen(QPen(QColor(pal.border), 1.0))
        painter.drawRoundedRect(QRectF(1.0, 1.0, max(2.0, w - 2.0), max(2.0, h - 2.0)), 12.0, 12.0)

        title_font = QFont(self.font())
        title_font.setPointSize(10)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor(pal.silver))
        title_txt = "限定 UP 五星出金消耗分布" if self._only_rate_up else "五星出金抽数分布"
        painter.drawText(QRectF(16.0, 10.0, w - 32.0, 22.0), title_txt)

        plot_left = 20.0
        plot_right = w - 20.0
        plot_top = 44.0
        plot_bottom = h - 34.0
        plot_w = max(40.0, plot_right - plot_left)
        plot_h = max(40.0, plot_bottom - plot_top)

        # 参考水平虚线
        grid_pen = QPen(QColor(pal.border), 1.0, Qt.PenStyle.DashLine)
        painter.setPen(grid_pen)
        for frac in (0.0, 0.5, 1.0):
            gy = plot_bottom - frac * plot_h
            painter.drawLine(QPointF(plot_left, gy), QPointF(plot_right, gy))

        max_val = max((c for _, c, _ in self._bins), default=0)
        if not self._bins or max_val == 0:
            empty_font = QFont(self.font())
            empty_font.setPointSize(9)
            painter.setFont(empty_font)
            painter.setPen(QColor(pal.muted))
            painter.drawText(
                QRectF(plot_left, plot_top, plot_w, plot_h),
                Qt.AlignmentFlag.AlignCenter,
                "当前卡池暂无五星出金分布记录",
            )
            painter.end()
            return

        color_lookup = {
            "emerald": QColor(pal.emerald),
            "gold": QColor(pal.accent),
            "crimson": QColor(pal.crimson),
        }
        n_bins = len(self._bins)
        slot_w = plot_w / n_bins
        bar_w = min(42.0, slot_w * 0.54)

        small_font = QFont(self.font())
        small_font.setPointSize(8)
        painter.setFont(small_font)

        for idx, (label, count, color_key) in enumerate(self._bins):
            cx = plot_left + (idx + 0.5) * slot_w
            bx = cx - bar_w / 2.0
            bar_h = (count / max_val) * (plot_h - 18.0) if count > 0 else 0.0
            by = plot_bottom - bar_h

            if bar_h > 0:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color_lookup[color_key])
                painter.drawRoundedRect(QRectF(bx, by, bar_w, bar_h), 5.0, 5.0)
                painter.setPen(QColor(pal.silver))
                painter.drawText(
                    QRectF(cx - slot_w / 2.0, by - 18.0, slot_w, 16.0),
                    Qt.AlignmentFlag.AlignCenter,
                    str(count),
                )

            painter.setPen(QColor(pal.muted))
            painter.drawText(
                QRectF(cx - slot_w / 2.0, plot_bottom + 6.0, slot_w, 20.0),
                Qt.AlignmentFlag.AlignCenter,
                label,
            )

        painter.end()


class LuckRadarChart(QWidget):
    """原生 QPainter 抗锯齿五维欧气雷达图（自动处理限定维度重分配与动态留白防裁切）。"""

    def __init__(
        self,
        *,
        palette: VictoriaPalette = DARK_PALETTE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self._report: LuckReport | None = None
        self.setMinimumWidth(340)
        self.setFixedHeight(276)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_palette(self, palette: VictoriaPalette) -> None:
        self._palette = palette
        self.update()

    def set_report(self, report: LuckReport | None) -> None:
        self._report = report
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        pal = self._palette

        painter.setBrush(QColor(pal.surface))
        painter.setPen(QPen(QColor(pal.border), 1.0))
        painter.drawRoundedRect(QRectF(1.0, 1.0, max(2.0, w - 2.0), max(2.0, h - 2.0)), 12.0, 12.0)

        title_font = QFont(self.font())
        title_font.setPointSize(10)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor(pal.silver))
        painter.drawText(QRectF(16.0, 10.0, w - 32.0, 22.0), "五维欧气雷达图")

        # 顺时针五边形顶点：顶(-90°)、右上(-18°)、右下(+54°)、左下(+126°)、左上(-162°)
        angles = tuple(-math.pi / 2.0 + i * (2.0 * math.pi / 5.0) for i in range(5))
        dim_keys = ("u_gold", "u_limited", "u_pity", "u_steady", "u_4star")
        default_labels = ("出金效率", "限定效率", "提前爆发", "抗非稳健", "紫光手气")

        label_font = QFont(self.font())
        label_font.setPointSize(9)
        fm = QFontMetricsF(label_font)
        gap = 10.0
        captions: list[tuple[str, bool]] = []
        for idx, key in enumerate(dim_keys):
            if self._report is not None and key in self._report.dimensions:
                dim = self._report.dimensions[key]
                val_txt = f"{dim.score:.1f}" if dim.score is not None else "重分配"
                captions.append((f"{dim.label} {val_txt}", dim.active))
            else:
                captions.append((f"{default_labels[idx]} --", False))

        # 动态按实际左右文字像素宽计算安全半径，保证任意窗宽与高 DPI 下零裁切
        max_upper_side = max(
            fm.horizontalAdvance(captions[1][0]),
            fm.horizontalAdvance(captions[4][0]),
        )
        max_lower_side = max(
            fm.horizontalAdvance(captions[2][0]),
            fm.horizontalAdvance(captions[3][0]),
        )
        cos_upper = abs(math.cos(angles[1]))
        cos_lower = abs(math.cos(angles[2]))
        max_r_upper = ((w / 2.0) - max_upper_side - gap - 12.0) / max(0.2, cos_upper)
        max_r_lower = ((w / 2.0) - max_lower_side - 12.0) / max(0.2, cos_lower)
        max_r_vertical = (h - 108.0) / 1.85

        radius = max(32.0, min(max_r_vertical, max_r_upper, max_r_lower))
        cx = w / 2.0
        cy = 36.0 + (h - 46.0) / 2.0 + 4.0

        # 3 层同心正五边形网格与五向辐射轴线
        grid_pen = QPen(QColor(pal.border), 1.2)
        painter.setPen(grid_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for ring in (0.33, 0.66, 1.0):
            r = radius * ring
            poly = QPolygonF([QPointF(cx + r * math.cos(a), cy + r * math.sin(a)) for a in angles])
            painter.drawPolygon(poly)
        for a in angles:
            painter.drawLine(
                QPointF(cx, cy), QPointF(cx + radius * math.cos(a), cy + radius * math.sin(a))
            )

        # 数据多边形
        if self._report is not None and self._report.total_pulls > 0:
            pts: list[QPointF] = []
            for key, a in zip(dim_keys, angles, strict=True):
                dim_opt = self._report.dimensions.get(key)
                val = (
                    50.0
                    if dim_opt is None or dim_opt.score is None
                    else max(8.0, min(100.0, dim_opt.score))
                )
                r = radius * (val / 100.0)
                pts.append(QPointF(cx + r * math.cos(a), cy + r * math.sin(a)))

            fill_color = QColor(pal.accent)
            fill_color.setAlpha(68)
            painter.setBrush(QBrush(fill_color))
            painter.setPen(QPen(QColor(pal.accent), 2.2))
            painter.drawPolygon(QPolygonF(pts))

            painter.setBrush(QColor(pal.gold))
            painter.setPen(QPen(QColor(pal.accent), 1.2))
            for pt in pts:
                painter.drawEllipse(pt, 4.0, 4.0)

        # 五向精准防重叠与防越界标签
        painter.setFont(label_font)
        for idx, ((caption, active), a) in enumerate(zip(captions, angles, strict=True)):
            vx = cx + radius * math.cos(a)
            vy = cy + radius * math.sin(a)
            painter.setPen(QColor(pal.silver if active else pal.muted))
            if idx == 0:  # 顶（出金效率）
                painter.drawText(
                    QRectF(cx - 95.0, vy - gap - 20.0, 190.0, 20.0),
                    Qt.AlignmentFlag.AlignCenter,
                    caption,
                )
            elif idx == 1:  # 右上（限定效率）
                rx = vx + gap
                painter.drawText(
                    QRectF(rx, vy - 12.0, max(24.0, w - rx - 8.0), 24.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    caption,
                )
            elif idx == 2:  # 右下（提前爆发）
                rx = max(cx + 8.0, vx - 12.0)
                painter.drawText(
                    QRectF(rx, vy + 6.0, max(24.0, w - rx - 8.0), 22.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    caption,
                )
            elif idx == 3:  # 左下（抗非稳健）
                right_edge = min(cx - 8.0, vx + 12.0)
                painter.drawText(
                    QRectF(8.0, vy + 6.0, max(24.0, right_edge - 8.0), 22.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                    caption,
                )
            else:  # 左上（紫光手气）
                painter.drawText(
                    QRectF(8.0, vy - 12.0, max(24.0, vx - gap - 8.0), 24.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                    caption,
                )

        painter.end()
