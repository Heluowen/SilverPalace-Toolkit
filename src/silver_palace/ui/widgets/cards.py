"""维多利亚雾都银金可复用业务卡片控件（KPI卡、保底条、出金序列与头像墙）。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from PIL import Image
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPaintEvent, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from silver_palace.config_loader import ConfigBundle
from silver_palace.gacha.stats import GoldPullEvent, PoolStats, effective_gold_cost
from silver_palace.paths import AppPaths
from silver_palace.sharing.item_icons import IconRegistry
from silver_palace.ui.safe_text import enforce_plain_text_labels, make_plain_label
from silver_palace.ui.theme import DARK_PALETTE, VictoriaPalette


def pil_to_qpixmap(img: Image.Image) -> QPixmap:
    """将 Pillow Image 无落盘转换为 Qt QPixmap（RGBA 字节深拷贝保障生命周期安全）。"""
    rgba = img.convert("RGBA")
    raw = rgba.tobytes("raw", "RGBA")
    qimg = QImage(raw, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888)
    return QPixmap.fromImage(qimg.copy())


class DebutPoolNoticeBanner(QFrame):
    """新手池（首演剧目）临界留档预警横幅：1..49 抽时提示抽满 50 抽后官方将隐藏入口。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DebutNoticeBanner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 9, 14, 9)
        self._label = make_plain_label("")
        self._label.setWordWrap(True)
        layout.addWidget(self._label)
        self.setVisible(False)

    def update_notice(self, message: str | None, palette: VictoriaPalette) -> None:
        if not message:
            self.setVisible(False)
            return
        self._label.setText(message)
        self.setStyleSheet(
            f"QFrame#DebutNoticeBanner {{"
            f" background-color: {palette.surface};"
            f" border: 1px solid {palette.gold};"
            f" border-radius: 10px; }}"
        )
        self._label.setStyleSheet(f"color: {palette.gold}; font-size: 12px; font-weight: 600;")
        self.setVisible(True)


class KpiCard(QFrame):
    """维多利亚银金单指标 KPI 卡片。"""

    def __init__(
        self,
        title: str,
        value: str = "--",
        subtitle: str = "",
        *,
        accent: str = "gold",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("VictoriaCard")
        self._accent = accent
        self.setMinimumHeight(96)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(4)

        self._title_lbl = make_plain_label(title)
        self._title_lbl.setObjectName("MutedText")
        self._value_lbl = make_plain_label(value)
        self._sub_lbl = make_plain_label(subtitle)
        self._sub_lbl.setObjectName("MutedText")

        layout.addWidget(self._title_lbl)
        layout.addWidget(self._value_lbl)
        layout.addWidget(self._sub_lbl)
        self.apply_palette(DARK_PALETTE)

    def set_content(self, value: str, subtitle: str = "") -> None:
        self._value_lbl.setText(value)
        self._sub_lbl.setText(subtitle)

    def apply_palette(self, palette: VictoriaPalette) -> None:
        accent_map = {
            "accent": palette.accent,
            "gold": palette.gold,
            "silver": palette.silver,
            "emerald": palette.emerald,
            "crimson": palette.crimson,
            "purple": palette.purple,
        }
        color = accent_map.get(self._accent, palette.accent)
        card_rgba = (
            "rgba(18, 28, 45, 220)" if palette.mode == "dark" else "rgba(255, 255, 255, 226)"
        )
        self.setStyleSheet(
            f"QFrame#VictoriaCard {{ background-color: {card_rgba}; "
            f"border: 1px solid {palette.border}; border-top: 2px solid {color}; "
            f"border-radius: 12px; }}"
        )
        self._value_lbl.setStyleSheet(f"color: {color}; font-size: 22px; font-weight: 700;")


class _SmoothProgressBar(QWidget):
    """原生 QPainter 抗锯齿圆角进度条（用于保底进度与出金消耗可视化）。"""

    def __init__(
        self,
        *,
        palette: VictoriaPalette = DARK_PALETTE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self._ratio = 0.0
        self._fill_color = palette.gold
        self.setFixedHeight(10)

    def set_progress(self, ratio: float, fill_hex: str, palette: VictoriaPalette) -> None:
        self._ratio = max(0.0, min(1.0, ratio))
        self._fill_color = fill_hex
        self._palette = palette
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        r = h / 2.0

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._palette.track))
        painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)

        if self._ratio > 0.0:
            fw = max(h, w * self._ratio)
            painter.setBrush(QColor(self._fill_color))
            painter.drawRoundedRect(QRectF(0.0, 0.0, min(w, fw), h), r, r)
        painter.end()


class PoolProgressCard(QFrame):
    """单卡池保底进度、均抽与状态徽标卡片。"""

    def __init__(self, pool_title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("VictoriaCard")
        self.setMinimumHeight(104)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(6)

        top = QHBoxLayout()
        self._name_lbl = make_plain_label(pool_title)
        self._badge_lbl = make_plain_label("")
        self._badge_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self._name_lbl)
        top.addStretch(1)
        top.addWidget(self._badge_lbl)

        self._meta_lbl = make_plain_label("总计 0 抽 · 5★ 0 · 暂无五星")
        self._meta_lbl.setObjectName("MutedText")

        bar_row = QHBoxLayout()
        self._bar = _SmoothProgressBar()
        self._pity_lbl = make_plain_label("0/80")
        self._pity_lbl.setMinimumWidth(56)
        self._pity_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bar_row.addWidget(self._bar, 1)
        bar_row.addWidget(self._pity_lbl)

        layout.addLayout(top)
        layout.addWidget(self._meta_lbl)
        layout.addLayout(bar_row)

    def update_stats(self, stats: PoolStats, palette: VictoriaPalette) -> None:
        self._name_lbl.setText(stats.display_name)
        self._name_lbl.setStyleSheet(f"color: {palette.silver}; font-size: 14px; font-weight: 700;")

        if stats.hard_pity_resets_on == "rate_up_5star":
            if stats.rate_up_5star_count > 0 and stats.avg_pulls_per_rate_up_5star is not None:
                off_part = (
                    f" · 常驻 {stats.off_banner_5star_count}"
                    if stats.off_banner_5star_count > 0
                    else ""
                )
                self._meta_lbl.setText(
                    f"共 {stats.total_pulls} 抽 · 限定UP {stats.rate_up_5star_count}"
                    f"（均 {stats.avg_pulls_per_rate_up_5star:.1f} 抽）{off_part} · "
                    f"4★ {stats.count_4star}"
                )
            elif stats.off_banner_5star_count > 0:
                self._meta_lbl.setText(
                    f"共 {stats.total_pulls} 抽 · 限定UP 0 · "
                    f"常驻 {stats.off_banner_5star_count}（不重置大保底）· "
                    f"4★ {stats.count_4star}"
                )
            else:
                self._meta_lbl.setText(
                    f"共 {stats.total_pulls} 抽 · 5★ 0 · 4★ {stats.count_4star} · 暂无五星"
                )
        else:
            avg_str = (
                f"均抽 {stats.avg_pulls_per_5star:.1f}" if stats.avg_pulls_per_5star else "暂无五星"
            )
            self._meta_lbl.setText(
                f"共 {stats.total_pulls} 抽 · 5★ {stats.count_5star} · "
                f"4★ {stats.count_4star} · {avg_str}"
            )

        ratio = stats.pity_5star_current / max(1, stats.hard_pity)
        bar_color = palette.crimson if ratio >= 0.85 else palette.accent
        self._bar.set_progress(ratio, bar_color, palette)
        self._pity_lbl.setText(f"{stats.pity_5star_current}/{stats.hard_pity}")
        self._pity_lbl.setStyleSheet(f"color: {palette.accent}; font-size: 12px; font-weight: 700;")

        if stats.max_pulls is not None:
            rem = stats.remaining_max_pulls or 0
            badge = "已抽满" if stats.is_exhausted else f"剩余 {rem}/{stats.max_pulls} 抽 · 不继承"
            self._badge_lbl.setText(badge)
            self._badge_lbl.setStyleSheet(f"color: {palette.muted}; font-size: 11px;")
        elif stats.guaranteed_up_next:
            self._badge_lbl.setText("已触发大保底")
            self._badge_lbl.setStyleSheet(
                f"color: {palette.emerald}; font-size: 11px; font-weight: 600;"
            )
        elif stats.history_incomplete:
            self._badge_lbl.setText("基于已知记录")
            self._badge_lbl.setStyleSheet(f"color: {palette.crimson}; font-size: 11px;")
        else:
            self._badge_lbl.setText("保底跨期继承" if stats.hard_pity_carries_over else "独立计数")
            self._badge_lbl.setStyleSheet(f"color: {palette.muted}; font-size: 11px;")


class PullSequenceBar(QFrame):
    """彩色出金间隔序列条（展示近期 5★ 名称、UP 状态与消耗抽数条）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("VictoriaCard")
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(16, 12, 16, 12)
        self._root.setSpacing(8)

        self._title = QLabel("五星出金间隔序列")
        self._title.setObjectName("SectionTitle")
        self._root.addWidget(self._title)

        self._rows_box = QVBoxLayout()
        self._rows_box.setSpacing(6)
        self._root.addLayout(self._rows_box)

    def _clear_rows(self) -> None:
        while self._rows_box.count():
            item = self._rows_box.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def set_events(
        self,
        events: Sequence[GoldPullEvent],
        *,
        hard_pity: int,
        palette: VictoriaPalette,
        hard_pity_resets_on: str = "any_5star",
        only_rate_up: bool = False,
    ) -> None:
        self._clear_rows()
        self._title.setText("限定 UP 五星出金消耗序列" if only_rate_up else "五星出金间隔序列")
        filtered = [ev for ev in events if ev.is_rate_up is True] if only_rate_up else list(events)
        if not filtered:
            empty_txt = (
                "该卡池暂无限定 UP 五星出金记录" if only_rate_up else "该卡池暂无五星出金记录"
            )
            empty = make_plain_label(empty_txt)
            empty.setObjectName("MutedText")
            self._rows_box.addWidget(empty)
            return

        for ev in reversed(filtered[-15:]):
            row_widget = QWidget()
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 2, 0, 2)
            row_layout.setSpacing(10)

            up_tag = ""
            if ev.is_rate_up is True:
                up_tag = " [限定UP]"
            elif ev.is_rate_up is False:
                up_tag = " [常驻·不重置]" if hard_pity_resets_on == "rate_up_5star" else " [常驻]"

            name_lbl = make_plain_label(f"{ev.item_name}{up_tag}")
            name_lbl.setMinimumWidth(160)
            name_lbl.setMaximumWidth(235)
            name_lbl.setStyleSheet(f"color: {palette.silver}; font-size: 12px;")

            cost = effective_gold_cost(ev, hard_pity_resets_on=hard_pity_resets_on)
            ratio = min(1.0, max(0.04, cost / max(1, hard_pity)))
            if cost <= int(0.35 * hard_pity):
                color_hex = palette.emerald
            elif cost >= int(0.85 * hard_pity):
                color_hex = palette.crimson
            else:
                color_hex = palette.accent

            bar = _SmoothProgressBar(palette=palette)
            bar.set_progress(ratio, color_hex, palette)

            if (
                hard_pity_resets_on == "rate_up_5star"
                and ev.is_rate_up is True
                and ev.pity_used != ev.pulls_used
            ):
                pulls_text = f"{ev.pity_used} 抽 (距上金 {ev.pulls_used})"
            else:
                pulls_text = f"{cost} 抽"
            pulls_lbl = make_plain_label(pulls_text)
            pulls_lbl.setMinimumWidth(116)
            pulls_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            pulls_lbl.setStyleSheet(f"color: {color_hex}; font-size: 12px; font-weight: 700;")

            row_layout.addWidget(name_lbl)
            row_layout.addWidget(bar, 1)
            row_layout.addWidget(pulls_lbl)
            self._rows_box.addWidget(row_widget)


class RosterWallWidget(QFrame):
    """五星头像持有墙（结合 IconRegistry 安全加载，缺失自动降级维多利亚占位图）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("VictoriaCard")
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(16, 12, 16, 12)
        self._root.setSpacing(8)

        self._title = QLabel("五星持有墙")
        self._title.setObjectName("SectionTitle")
        self._root.addWidget(self._title)

        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(0, 4, 0, 4)
        self._grid.setSpacing(12)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._root.addWidget(self._grid_host)
        self._pixmap_cache_hash: str = ""
        self._pixmap_cache: dict[tuple[str | None, str], QPixmap] = {}

    def _clear_grid(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def set_events(
        self,
        events: Sequence[GoldPullEvent],
        *,
        bundle: ConfigBundle,
        paths: AppPaths,
        palette: VictoriaPalette,
    ) -> None:
        self._clear_grid()
        if not events:
            empty = make_plain_label("当前卡池暂无五星持有记录")
            empty.setObjectName("MutedText")
            self._grid.addWidget(empty, 0, 0)
            return

        counter: Counter[str] = Counter()
        display_names: dict[str, str] = {}
        icon_ids: dict[str, str | None] = {}

        for ev in events:
            resolved = bundle.items.resolve_item(item_id=ev.item_id, item_name=ev.item_name)
            key = (
                resolved.item_id if resolved is not None else (ev.item_id or f"raw:{ev.item_name}")
            )
            counter[key] += 1
            if resolved is not None:
                display_names[key] = resolved.name
                icon_ids[key] = resolved.icon_id
            else:
                display_names[key] = ev.item_name
                icon_ids[key] = None

        if self._pixmap_cache_hash != bundle.items.content_hash:
            self._pixmap_cache.clear()
            self._pixmap_cache_hash = bundle.items.content_hash
        registry = IconRegistry(paths)
        ranked = sorted(counter.items(), key=lambda kv: (-kv[1], display_names[kv[0]]))
        cols = 6

        for idx, (key, count) in enumerate(ranked[:24]):
            tile = QFrame()
            tile.setFixedSize(104, 108)
            tile.setStyleSheet(
                f"background-color: {palette.surface_alt}; border: 1px solid {palette.border}; "
                "border-radius: 10px;"
            )
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(8, 8, 8, 6)
            tile_layout.setSpacing(5)
            tile_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

            cache_key = (icon_ids[key], display_names[key])
            pixmap = self._pixmap_cache.get(cache_key)
            if pixmap is None:
                pil_img, _ = registry.load_icon(
                    icon_ids[key], label=display_names[key], rarity=5, size=68
                )
                pixmap = pil_to_qpixmap(pil_img)
                self._pixmap_cache[cache_key] = pixmap
            pic_lbl = QLabel()
            pic_lbl.setFixedSize(68, 68)
            pic_lbl.setStyleSheet("background: transparent; border: none;")
            pic_lbl.setPixmap(pixmap)
            pic_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

            short_name = display_names[key]
            if len(short_name) > 8:
                short_name = short_name[:7] + "…"
            caption = f"{short_name} ×{count}" if count > 1 else short_name
            txt_lbl = make_plain_label(caption)
            txt_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            txt_lbl.setStyleSheet(
                f"color: {palette.silver}; background: transparent; border: none; "
                "font-size: 11px; font-weight: 600;"
            )

            tile_layout.addWidget(pic_lbl)
            tile_layout.addWidget(txt_lbl)
            self._grid.addWidget(tile, idx // cols, idx % cols)
        enforce_plain_text_labels(self._grid_host)
