"""《白银之城》原生 QPainter 动态氛围背景层（缓转维多利亚银丝齿轮、液银星尘与呼吸雾光）。"""

from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QHideEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QRadialGradient,
    QShowEvent,
)
from PySide6.QtWidgets import QWidget

from silver_palace.ui.theme import DARK_PALETTE, VictoriaPalette


@dataclass(slots=True)
class _SilverDust:
    """单颗漂浮液态白银星尘粒子。"""

    x_frac: float
    y_frac: float
    speed_y: float
    drift_amp: float
    drift_phase: float
    radius: float
    is_star: bool
    twinkle_speed: float


def _build_initial_particles() -> list[_SilverDust]:
    """使用确定性黄金比例分布生成 22 颗舒缓优雅的液银星尘粒子，避免随机杂乱扎堆。"""
    particles: list[_SilverDust] = []
    for idx in range(22):
        # 黄金共轭序列保证全画布均匀分布
        x_frac = ((idx * 0.61803398875) + 0.07) % 1.0
        y_frac = ((idx * 0.38196601125) + 0.11) % 1.0
        is_star = idx % 4 == 0
        particles.append(
            _SilverDust(
                x_frac=x_frac,
                y_frac=y_frac,
                speed_y=0.008 + (idx % 5) * 0.0032,
                drift_amp=0.008 + (idx % 3) * 0.005,
                drift_phase=idx * 0.9,
                radius=2.8 if is_star else (1.4 + (idx % 3) * 0.65),
                is_star=is_star,
                twinkle_speed=0.75 + (idx % 4) * 0.28,
            )
        )
    return particles


def _draw_four_point_star(
    painter: QPainter,
    cx: float,
    cy: float,
    outer_r: float,
    color: QColor,
) -> None:
    """绘制液态白银四角星芒（呼应《白银之城》标志性银芒纹饰）。"""
    inner_r = outer_r * 0.28
    path = QPainterPath()
    pts = [
        (cx, cy - outer_r),
        (cx + inner_r, cy - inner_r),
        (cx + outer_r, cy),
        (cx + inner_r, cy + inner_r),
        (cx, cy + outer_r),
        (cx - inner_r, cy + inner_r),
        (cx - outer_r, cy),
        (cx - inner_r, cy - inner_r),
    ]
    path.moveTo(pts[0][0], pts[0][1])
    for px, py in pts[1:]:
        path.lineTo(px, py)
    path.closeSubpath()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawPath(path)


def _draw_clockwork_ring(
    painter: QPainter,
    cx: float,
    cy: float,
    radius: float,
    angle_deg: float,
    *,
    teeth: int,
    stroke_color: QColor,
) -> None:
    """绘制缓慢旋转的维多利亚透雕怀表齿轮与细银环暗纹。"""
    painter.save()
    painter.translate(cx, cy)
    painter.rotate(angle_deg)

    pen = QPen(stroke_color, 1.3)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    # 双层同心银环
    painter.drawEllipse(QPointF(0.0, 0.0), radius, radius)
    painter.drawEllipse(QPointF(0.0, 0.0), radius * 0.78, radius * 0.78)
    painter.drawEllipse(QPointF(0.0, 0.0), radius * 0.34, radius * 0.34)

    # 外圈精致怀表齿牙刻度
    tooth_outer = radius * 1.07
    for idx in range(teeth):
        rad = (2.0 * math.pi * idx) / teeth
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        painter.drawLine(
            QPointF(radius * cos_a, radius * sin_a),
            QPointF(tooth_outer * cos_a, tooth_outer * sin_a),
        )

    # 6 根优雅透雕轮辐
    for idx in range(6):
        rad = (2.0 * math.pi * idx) / 6.0
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        painter.drawLine(
            QPointF(radius * 0.34 * cos_a, radius * 0.34 * sin_a),
            QPointF(radius * 0.78 * cos_a, radius * 0.78 * sin_a),
        )

    painter.restore()


class SilverMistBackdrop(QWidget):
    """铺满主窗口底层的轻量动态背景组件（鼠标穿透、最小化自动休眠、双主题实时自适应）。"""

    def __init__(
        self,
        *,
        palette: VictoriaPalette = DARK_PALETTE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self._elapsed = 0.0
        self._particles = _build_initial_particles()
        self._animation_enabled = True

        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._timer = QTimer(self)
        self._timer.setInterval(33)  # ~30 FPS 流畅且低功耗
        self._timer.timeout.connect(self._on_tick)

    def set_palette(self, palette: VictoriaPalette) -> None:
        self._palette = palette
        self.update()

    def set_animation_enabled(self, enabled: bool) -> None:
        self._animation_enabled = enabled
        if enabled and self.isVisible():
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def stop_animation(self) -> None:
        """安全停止动画计时器（窗口关闭前调用）。"""
        self._timer.stop()

    def set_window_minimized(self, minimized: bool) -> None:
        """由顶层窗口转发最小化状态以真正暂停后台 30 FPS 计时器（L10）。"""
        if minimized:
            self._timer.stop()
        elif self._animation_enabled and self.isVisible() and not self._timer.isActive():
            self._timer.start()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        win = self.window()
        if win is not None and bool(win.windowState() & Qt.WindowState.WindowMinimized):
            return
        if self._animation_enabled and not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        if event.type() == QEvent.Type.WindowStateChange:
            win = self.window()
            if win is not None and bool(win.windowState() & Qt.WindowState.WindowMinimized):
                self._timer.stop()
            elif self._animation_enabled and self.isVisible():
                self._timer.start()
        super().changeEvent(event)

    def _on_tick(self) -> None:
        dt = 0.033
        self._elapsed += dt
        for pt in self._particles:
            pt.y_frac -= pt.speed_y * dt
            if pt.y_frac < -0.04:
                pt.y_frac = 1.04
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        _ = event
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 2.0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        pal = self._palette
        is_dark = pal.mode == "dark"

        # 1. 基础底色
        painter.fillRect(QRectF(0.0, 0.0, w, h), QColor(pal.bg))

        # 2. 两团超缓慢呼吸漂移的液态白银雾气光晕
        t = self._elapsed
        glow1_x = w * (0.78 + 0.06 * math.sin(t * 0.22))
        glow1_y = h * (0.20 + 0.05 * math.cos(t * 0.18))
        r1 = max(w, h) * 0.48
        grad1 = QRadialGradient(QPointF(glow1_x, glow1_y), r1)
        c1 = QColor(pal.accent)
        c1.setAlpha(34 if is_dark else 26)
        c1_end = QColor(pal.accent)
        c1_end.setAlpha(0)
        grad1.setColorAt(0.0, c1)
        grad1.setColorAt(1.0, c1_end)
        painter.fillRect(QRectF(0.0, 0.0, w, h), grad1)

        glow2_x = w * (0.22 + 0.05 * math.cos(t * 0.16))
        glow2_y = h * (0.82 + 0.04 * math.sin(t * 0.21))
        r2 = max(w, h) * 0.42
        grad2 = QRadialGradient(QPointF(glow2_x, glow2_y), r2)
        c2 = QColor(pal.purple if is_dark else pal.crimson)
        c2.setAlpha(20 if is_dark else 14)
        c2_end = QColor(c2)
        c2_end.setAlpha(0)
        grad2.setColorAt(0.0, c2)
        grad2.setColorAt(1.0, c2_end)
        painter.fillRect(QRectF(0.0, 0.0, w, h), grad2)

        # 3. 维多利亚透雕怀表齿轮暗纹（一主一辅反向慢转，极低透明度绝不抢戏）
        gear_color = QColor(pal.accent)
        gear_color.setAlpha(26 if is_dark else 24)
        _draw_clockwork_ring(
            painter,
            cx=w - 92.0,
            cy=h - 74.0,
            radius=152.0,
            angle_deg=(t * 3.6) % 360.0,
            teeth=24,
            stroke_color=gear_color,
        )
        gear_sub = QColor(pal.gold if is_dark else pal.accent)
        gear_sub.setAlpha(18 if is_dark else 16)
        _draw_clockwork_ring(
            painter,
            cx=w - 252.0,
            cy=h - 178.0,
            radius=74.0,
            angle_deg=(-t * 6.4) % 360.0,
            teeth=16,
            stroke_color=gear_sub,
        )

        # 4. 漂浮的液态白银星尘与呼吸四角星芒
        for pt in self._particles:
            px = (pt.x_frac + pt.drift_amp * math.sin(t * 0.7 + pt.drift_phase)) * w
            py = pt.y_frac * h
            pulse = 0.5 + 0.5 * math.sin(t * pt.twinkle_speed + pt.drift_phase)
            alpha = int((30 + 68 * pulse) if is_dark else (24 + 52 * pulse))
            dot_color = QColor(pal.silver if (pt.is_star and is_dark) else pal.accent)
            dot_color.setAlpha(alpha)
            if pt.is_star:
                _draw_four_point_star(painter, px, py, pt.radius * (1.2 + 0.45 * pulse), dot_color)
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(dot_color)
                painter.drawEllipse(QPointF(px, py), pt.radius, pt.radius)

        painter.end()
