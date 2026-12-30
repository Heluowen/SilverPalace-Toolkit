"""图鉴百科页（CodexInterface）：规范化 item_id 持有聚合、多维检索与非抽卡来源补录。"""

from __future__ import annotations

from typing import cast

from PIL import Image, ImageDraw, ImageEnhance
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QMouseEvent, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CheckBox, ComboBox, LineEdit, PrimaryPushButton, PushButton, SpinBox

from silver_palace.codex.catalog import (
    CodexEntry,
    CodexSummary,
    ItemTypeFilter,
    OwnershipFilter,
    build_codex_catalog,
    filter_codex_entries,
    list_codex_elements,
)
from silver_palace.models.database import DatabaseError
from silver_palace.models.schema import RosterSourceType, format_in_server_timezone
from silver_palace.sharing.item_icons import IconRegistry
from silver_palace.ui.safe_text import SafeInfoBar as InfoBar
from silver_palace.ui.safe_text import (
    enforce_plain_text_labels,
    make_plain_label,
    set_plain_tooltip,
)
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import VictoriaPalette, build_page_qss
from silver_palace.ui.widgets.cards import KpiCard, pil_to_qpixmap

_SOURCE_TAG_OPTIONS: tuple[tuple[str, RosterSourceType], ...] = (
    ("活动 / 签到赠送", "event"),
    ("主线剧情加入", "story"),
    ("商店 / 自选兑换", "shop"),
    ("手动校准持有", "manual"),
)


def _rarity_hex(rarity: int, palette: VictoriaPalette) -> str:
    if rarity == 5:
        return palette.gold
    if rarity == 4:
        return palette.purple
    return palette.accent


def _hex_to_rgb(color_hex: str) -> tuple[int, int, int]:
    cleaned = color_hex.lstrip("#")
    if len(cleaned) != 6:
        return (116, 182, 232)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _style_portrait_image(
    pil_img: Image.Image,
    *,
    rarity_color: str,
    dimmed: bool,
    radius: int,
) -> Image.Image:
    """将方图安全裁切为平滑圆角头像并加绘稀有度细描边（仅用纯 RGBA 通道与遮罩绘制）。"""
    rgba = pil_img.convert("RGBA")
    if dimmed:
        r, g, b, alpha = rgba.split()
        rgb = Image.merge("RGB", (r, g, b))
        rgb = ImageEnhance.Color(rgb).enhance(0.24)
        rgb = ImageEnhance.Brightness(rgb).enhance(0.68)
        rgba = Image.merge("RGBA", (*rgb.split(), alpha))

    w, h = rgba.size
    mask = Image.new("L", (w, h), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)

    # 结合原图 alpha 与圆角遮罩
    orig_alpha = rgba.getchannel("A")
    combined_alpha = Image.new("L", (w, h), 0)
    combined_alpha.paste(orig_alpha, mask=mask)
    rounded = rgba.copy()
    rounded.putalpha(combined_alpha)

    border_rgb = _hex_to_rgb(rarity_color)
    border_alpha = 110 if dimmed else 210
    draw = ImageDraw.Draw(rounded)
    draw.rounded_rectangle(
        (0, 0, w - 1, h - 1),
        radius=radius,
        outline=(*border_rgb, border_alpha),
        width=2,
    )
    return rounded


class _CodexTile(QFrame):
    """维多利亚图鉴单条目立绘卡片（严格使用 #CodexTile 作用域防 QFrame 样式串透子标签）。"""

    clicked = Signal(str)

    def __init__(
        self,
        entry: CodexEntry,
        pixmap: QPixmap,
        palette: VictoriaPalette,
        *,
        selected: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("CodexTile")
        self.item_id = entry.item_id
        self._entry = entry
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(164)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 9, 10, 9)
        root.setSpacing(6)

        # 顶行：星级 + 精巧持有角标
        top_row = QHBoxLayout()
        top_row.setSpacing(4)
        top_row.setContentsMargins(0, 0, 0, 0)

        star_color = _rarity_hex(int(entry.rarity), palette)
        stars_lbl = make_plain_label("★" * int(entry.rarity))
        stars_lbl.setStyleSheet(
            f"color: {star_color}; background: transparent; border: none; "
            "font-size: 11px; font-weight: 700; letter-spacing: 0.5px;"
        )

        badge_text = f"×{entry.total_copies}" if entry.owned else "未持有"
        badge_lbl = make_plain_label(badge_text)
        if entry.owned:
            pill_bg = (
                "rgba(76, 201, 164, 38)" if palette.mode == "dark" else "rgba(29, 138, 107, 26)"
            )
            badge_lbl.setStyleSheet(
                f"color: {palette.emerald}; background-color: {pill_bg}; "
                "border: none; border-radius: 7px; padding: 1px 7px; "
                "font-size: 11px; font-weight: 700;"
            )
        else:
            badge_lbl.setStyleSheet(
                f"color: {palette.muted}; background: transparent; border: none; "
                "font-size: 10px; font-weight: 500;"
            )

        top_row.addWidget(stars_lbl)
        top_row.addStretch(1)
        top_row.addWidget(badge_lbl)
        root.addLayout(top_row)

        # 中央完整高清圆角头像（固定 76x76 绝不压扁裁切）
        icon_lbl = QLabel()
        icon_lbl.setFixedSize(76, 76)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setStyleSheet("background: transparent; border: none;")
        icon_lbl.setPixmap(pixmap)
        root.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

        # 底部名称与精简副标签
        short_name = entry.name if len(entry.name) <= 10 else entry.name[:9] + "…"
        name_lbl = make_plain_label(short_name)
        name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_plain_tooltip(name_lbl, entry.name)
        name_lbl.setStyleSheet(
            f"color: {palette.silver if entry.owned else palette.muted}; "
            "background: transparent; border: none; "
            "font-size: 13px; font-weight: 700;"
        )
        root.addWidget(name_lbl)

        sub_parts: list[str] = []
        if entry.meta is not None and entry.meta.element:
            sub_parts.append(entry.meta.element)
        elif entry.item_type == "motive":
            sub_parts.append("动机")
        if entry.is_limited:
            sub_parts.append("限定")
        if entry.extra_copies > 0:
            sub_parts.append("补录")
        sub_lbl = make_plain_label(" · ".join(sub_parts) if sub_parts else "常驻")
        sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub_lbl.setStyleSheet(
            f"color: {palette.muted}; background: transparent; border: none; font-size: 11px;"
        )
        root.addWidget(sub_lbl)

        self.apply_border(palette, selected=selected)
        enforce_plain_text_labels(self)

    def apply_border(self, palette: VictoriaPalette, *, selected: bool) -> None:
        top_color = _rarity_hex(int(self._entry.rarity), palette)
        if palette.mode == "dark":
            bg_owned = "rgba(22, 34, 54, 224)"
            bg_unowned = "rgba(14, 22, 36, 168)"
            bg_selected = "rgba(31, 49, 77, 245)"
            hover_bg = "rgba(28, 44, 68, 236)"
            unowned_border = "rgba(38, 59, 87, 150)"
        else:
            bg_owned = "rgba(255, 255, 255, 245)"
            bg_unowned = "rgba(241, 245, 250, 210)"
            bg_selected = "rgba(232, 241, 252, 255)"
            hover_bg = "rgba(240, 246, 253, 255)"
            unowned_border = "rgba(207, 220, 235, 190)"

        if selected:
            bg = bg_selected
            border = f"2px solid {palette.accent}"
            top_border = f"3px solid {palette.accent}"
        elif self._entry.owned:
            bg = bg_owned
            border = f"1px solid {palette.border}"
            top_border = f"2px solid {top_color}"
        else:
            bg = bg_unowned
            border = f"1px solid {unowned_border}"
            top_border = f"2px solid {unowned_border}"

        self.setStyleSheet(
            f"QFrame#CodexTile {{"
            f" background-color: {bg};"
            f" border: {border};"
            f" border-top: {top_border};"
            f" border-radius: 12px;"
            f"}}"
            f"QFrame#CodexTile:hover {{"
            f" background-color: {hover_bg};"
            f" border: 1px solid {palette.accent};"
            f" border-top: 2px solid {top_color};"
            f"}}"
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.item_id)
        super().mousePressEvent(event)


class CodexInterface(QScrollArea):
    """v1.1 角色与动机图鉴百科页面（按规范化 item_id 自动联动抽卡与活动赠送补录）。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("codex_interface")
        self._state = state
        self._icon_registry = IconRegistry(state.paths)
        self._pixmap_cache: dict[tuple[str, int, bool, str], QPixmap] = {}
        self._all_entries: list[CodexEntry] = []
        self._filtered_entries: list[CodexEntry] = []
        self._summary: CodexSummary | None = None
        self._selected_item_id: str | None = None
        self._tiles: dict[str, _CodexTile] = {}
        self._grid_max_row: int = 0
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._apply_filters_and_render)

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget()
        self._container.setObjectName("ScrollContainer")
        self.setWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        # 1. 顶部 KPI 收集度汇总条
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)
        self.kpi_total = KpiCard("图鉴总收集度", "0 / 0", "按 item_id 跨区服聚合", accent="accent")
        self.kpi_chars = KpiCard("角色图鉴", "0 / 0", "含抽卡与活动赠送", accent="gold")
        self.kpi_motives = KpiCard(
            "动机（武器）图鉴", "0 / 0", "5★ / 4★ / 3★ 全收录", accent="purple"
        )
        self.kpi_five = KpiCard("五星图鉴", "0 / 0", "限定 + 常驻五星", accent="emerald")
        for card in (self.kpi_total, self.kpi_chars, self.kpi_motives, self.kpi_five):
            kpi_row.addWidget(card, 1)
        root.addLayout(kpi_row)

        # 2. 紧凑双行筛选工具栏
        filter_card = QFrame()
        filter_card.setObjectName("VictoriaCard")
        filter_layout = QVBoxLayout(filter_card)
        filter_layout.setContentsMargins(14, 10, 14, 10)
        filter_layout.setSpacing(8)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.search_edit = LineEdit()
        self.search_edit.setPlaceholderText("搜索角色/动机名称、英文日文别名、属性或阵营…")
        self.search_edit.setClearButtonEnabled(True)
        self.limited_only_check = CheckBox("仅限定")
        self.reset_filter_btn = PushButton("重置筛选")
        self.reset_filter_btn.clicked.connect(self._on_reset_filters)
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.limited_only_check)
        search_row.addWidget(self.reset_filter_btn)
        filter_layout.addLayout(search_row)

        combo_row = QHBoxLayout()
        combo_row.setSpacing(8)

        self.type_combo = ComboBox()
        self.type_combo.addItem("全部类型", userData="all")
        self.type_combo.addItem("角色", userData="character")
        self.type_combo.addItem("动机（武器）", userData="motive")

        self.rarity_combo = ComboBox()
        self.rarity_combo.addItem("全部星级", userData=0)
        self.rarity_combo.addItem("5★ 五星", userData=5)
        self.rarity_combo.addItem("4★ 四星", userData=4)
        self.rarity_combo.addItem("3★ 三星", userData=3)

        self.ownership_combo = ComboBox()
        self.ownership_combo.addItem("全部持有状态", userData="all")
        self.ownership_combo.addItem("仅看已持有", userData="owned")
        self.ownership_combo.addItem("仅看未持有", userData="unowned")

        self.element_combo = ComboBox()
        self.element_combo.addItem("全部属性", userData="all")

        self.filter_hint_lbl = make_plain_label("")
        self.filter_hint_lbl.setObjectName("MutedText")

        combo_row.addWidget(self.type_combo)
        combo_row.addWidget(self.rarity_combo)
        combo_row.addWidget(self.ownership_combo)
        combo_row.addWidget(self.element_combo)
        combo_row.addStretch(1)
        combo_row.addWidget(self.filter_hint_lbl)
        filter_layout.addLayout(combo_row)
        root.addWidget(filter_card)

        # 3. 主体双栏：左侧 4 列高清图鉴墙 + 右侧可滚动档案详情面板（等高对齐，零截断）
        body_row = QHBoxLayout()
        body_row.setSpacing(12)

        self._grid_card = QFrame()
        self._grid_card.setObjectName("VictoriaCard")
        grid_card_layout = QVBoxLayout(self._grid_card)
        grid_card_layout.setContentsMargins(12, 12, 10, 12)
        grid_card_layout.setSpacing(0)

        self._grid_scroll = QScrollArea()
        self._grid_scroll.setWidgetResizable(True)
        self._grid_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._grid_scroll.setMinimumHeight(360)

        self._grid_host = QWidget()
        self._grid_host.setObjectName("ScrollContainer")
        self._grid_layout = QGridLayout(self._grid_host)
        self._grid_layout.setContentsMargins(2, 2, 6, 6)
        self._grid_layout.setSpacing(10)
        self._grid_scroll.setWidget(self._grid_host)
        grid_card_layout.addWidget(self._grid_scroll)

        # 右侧详情档案面板（外框 VictoriaCard + 内部无边框滚动区，彻底避免底部按钮被裁切）
        self._detail_card = QFrame()
        self._detail_card.setObjectName("VictoriaCard")
        self._detail_card.setFixedWidth(328)
        detail_outer = QVBoxLayout(self._detail_card)
        detail_outer.setContentsMargins(4, 6, 4, 6)
        detail_outer.setSpacing(0)

        self._detail_scroll = QScrollArea()
        self._detail_scroll.setWidgetResizable(True)
        self._detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._detail_scroll.setMinimumHeight(360)

        self._detail_host = QWidget()
        self._detail_host.setObjectName("ScrollContainer")
        detail_layout = QVBoxLayout(self._detail_host)
        detail_layout.setContentsMargins(12, 10, 12, 12)
        detail_layout.setSpacing(10)

        # 3a. 顶部人物/武器档案头
        header_row = QHBoxLayout()
        header_row.setSpacing(12)
        self.detail_icon_lbl = QLabel()
        self.detail_icon_lbl.setFixedSize(76, 76)
        self.detail_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.detail_icon_lbl.setStyleSheet("background: transparent; border: none;")

        title_col = QVBoxLayout()
        title_col.setSpacing(5)
        self.detail_name_lbl = make_plain_label("请选择图鉴条目")
        self.detail_name_lbl.setObjectName("GoldHeading")
        self.detail_name_lbl.setWordWrap(True)
        self.detail_stars_lbl = make_plain_label("")
        self.detail_tags_lbl = make_plain_label("")
        self.detail_tags_lbl.setObjectName("SilverTagBadge")
        self.detail_tags_lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        title_col.addWidget(self.detail_name_lbl)
        title_col.addWidget(self.detail_stars_lbl)
        title_col.addWidget(self.detail_tags_lbl)
        title_col.addStretch(1)
        header_row.addWidget(self.detail_icon_lbl)
        header_row.addLayout(title_col, 1)
        detail_layout.addLayout(header_row)

        # 3b. 持有状态子卡片
        self._own_box = QFrame()
        self._own_box.setObjectName("CodexSubCard")
        own_layout = QVBoxLayout(self._own_box)
        own_layout.setContentsMargins(12, 10, 12, 10)
        own_layout.setSpacing(4)
        self.detail_own_headline_lbl = make_plain_label("持有状态")
        self.detail_own_headline_lbl.setObjectName("SectionTitle")
        self.detail_ownership_lbl = make_plain_label("")
        self.detail_ownership_lbl.setObjectName("MutedText")
        self.detail_ownership_lbl.setWordWrap(True)
        own_layout.addWidget(self.detail_own_headline_lbl)
        own_layout.addWidget(self.detail_ownership_lbl)
        detail_layout.addWidget(self._own_box)

        # 3c. 档案属性与简评子卡片
        self._meta_box = QFrame()
        self._meta_box.setObjectName("CodexSubCard")
        meta_layout = QVBoxLayout(self._meta_box)
        meta_layout.setContentsMargins(12, 10, 12, 10)
        meta_layout.setSpacing(6)
        self.detail_meta_lbl = make_plain_label("")
        self.detail_meta_lbl.setObjectName("MutedText")
        self.detail_meta_lbl.setWordWrap(True)
        self.detail_summary_lbl = make_plain_label("")
        self.detail_summary_lbl.setObjectName("BodyText")
        self.detail_summary_lbl.setWordWrap(True)
        self.jump_sig_motive_btn = PushButton("查看推荐专武")
        self.jump_sig_motive_btn.setVisible(False)
        self.jump_sig_motive_btn.clicked.connect(self._on_jump_signature_motive)
        self._pending_sig_motive_id: str | None = None
        self.detail_aliases_lbl = make_plain_label("")
        self.detail_aliases_lbl.setObjectName("MutedText")
        self.detail_aliases_lbl.setWordWrap(True)
        meta_layout.addWidget(self.detail_meta_lbl)
        meta_layout.addWidget(self.detail_summary_lbl)
        meta_layout.addWidget(self.jump_sig_motive_btn)
        meta_layout.addWidget(self.detail_aliases_lbl)
        detail_layout.addWidget(self._meta_box)

        # 3d. 非抽卡来源补录子卡片
        self._ov_box = QFrame()
        self._ov_box.setObjectName("CodexSubCard")
        ov_layout = QVBoxLayout(self._ov_box)
        ov_layout.setContentsMargins(12, 10, 12, 10)
        ov_layout.setSpacing(8)

        ov_title = make_plain_label("非抽卡持有补录")
        ov_title.setObjectName("SectionTitle")
        ov_sub = make_plain_label("主线加入 / 签到白送 / 商店兑换")
        ov_sub.setObjectName("MutedText")
        ov_layout.addWidget(ov_title)
        ov_layout.addWidget(ov_sub)

        ov_grid = QGridLayout()
        ov_grid.setSpacing(6)
        ov_grid.setColumnStretch(1, 1)
        self.extra_copies_spin = SpinBox()
        self.extra_copies_spin.setRange(0, 99)
        self.extra_copies_spin.setValue(0)

        self.source_tag_combo = ComboBox()
        for label, val in _SOURCE_TAG_OPTIONS:
            self.source_tag_combo.addItem(label, userData=val)

        self.override_note_edit = LineEdit()
        self.override_note_edit.setMaxLength(200)
        self.override_note_edit.setPlaceholderText("备注（如：十四日签到白送）")

        lbl_copies = make_plain_label("额外份数")
        lbl_copies.setObjectName("MutedText")
        lbl_source = make_plain_label("获得来源")
        lbl_source.setObjectName("MutedText")
        lbl_note = make_plain_label("备注说明")
        lbl_note.setObjectName("MutedText")

        ov_grid.addWidget(lbl_copies, 0, 0)
        ov_grid.addWidget(self.extra_copies_spin, 0, 1)
        ov_grid.addWidget(lbl_source, 1, 0)
        ov_grid.addWidget(self.source_tag_combo, 1, 1)
        ov_grid.addWidget(lbl_note, 2, 0)
        ov_grid.addWidget(self.override_note_edit, 2, 1)
        ov_layout.addLayout(ov_grid)

        ov_btns = QHBoxLayout()
        ov_btns.setSpacing(8)
        self.save_override_btn = PrimaryPushButton("保存补录")
        self.save_override_btn.clicked.connect(self.save_current_override)
        self.clear_override_btn = PushButton("清除")
        self.clear_override_btn.clicked.connect(self.clear_current_override)
        ov_btns.addWidget(self.save_override_btn, 1)
        ov_btns.addWidget(self.clear_override_btn)
        ov_layout.addLayout(ov_btns)
        detail_layout.addWidget(self._ov_box)
        detail_layout.addStretch(1)

        self._detail_scroll.setWidget(self._detail_host)
        detail_outer.addWidget(self._detail_scroll)

        body_row.addWidget(self._grid_card, 1)
        body_row.addWidget(self._detail_card)
        root.addLayout(body_row, 1)

        # 绑定筛选控件与全局状态信号
        self.type_combo.currentIndexChanged.connect(self._apply_filters_and_render)
        self.rarity_combo.currentIndexChanged.connect(self._apply_filters_and_render)
        self.ownership_combo.currentIndexChanged.connect(self._apply_filters_and_render)
        self.element_combo.currentIndexChanged.connect(self._apply_filters_and_render)
        self.limited_only_check.stateChanged.connect(self._apply_filters_and_render)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_edit.returnPressed.connect(self._apply_filters_now)

        self._state.data_refreshed.connect(self.refresh_view)
        self._state.roster_changed.connect(self.refresh_view)
        self._state.config_reloaded.connect(self._on_config_reloaded)
        self._state.theme_changed.connect(self.apply_theme)
        self._state.sync_busy_changed.connect(self._on_sync_busy_changed)

        self._apply_theme_styles_only()
        self.refresh_view()
        enforce_plain_text_labels(self)

    def shutdown_workers(self) -> None:
        """窗口关闭时停止搜索防抖定时器。"""
        if self._search_timer.isActive():
            self._search_timer.stop()

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _apply_filters_now(self) -> None:
        if self._search_timer.isActive():
            self._search_timer.stop()
        self._apply_filters_and_render()

    def _on_sync_busy_changed(self, _busy: bool) -> None:
        self._render_detail_panel()

    def _on_config_reloaded(self) -> None:
        # L10：reload_config_bundle 会紧接发射 data_refreshed，此处仅清图标缓存避免双重重建
        self._icon_registry = IconRegistry(self._state.paths)
        self._pixmap_cache.clear()

    def _get_entry_pixmap(self, entry: CodexEntry, size: int, *, dimmed: bool = False) -> QPixmap:
        pal = self._state.palette
        r_color = _rarity_hex(int(entry.rarity), pal)
        cache_key = (entry.item_id, size, dimmed, r_color)
        cached = self._pixmap_cache.get(cache_key)
        if cached is not None:
            return cached
        pil_img, _ = self._icon_registry.load_icon(
            entry.icon_id,
            label=entry.name,
            rarity=entry.rarity,
            size=size,
        )
        styled = _style_portrait_image(
            pil_img,
            rarity_color=r_color,
            dimmed=dimmed,
            radius=max(8, size // 6),
        )
        pix = pil_to_qpixmap(styled)
        self._pixmap_cache[cache_key] = pix
        return pix

    def _apply_theme_styles_only(self) -> None:
        pal = self._state.palette
        sub_bg = "rgba(12, 20, 34, 175)" if pal.mode == "dark" else "rgba(241, 246, 252, 220)"
        self.setStyleSheet(
            build_page_qss(pal)
            + f"""
            QFrame#CodexSubCard {{
                background-color: {sub_bg};
                border: 1px solid {pal.border};
                border-radius: 10px;
            }}
            """
        )
        for card in (self.kpi_total, self.kpi_chars, self.kpi_motives, self.kpi_five):
            card.apply_palette(pal)

    def apply_theme(self, *_: object) -> None:
        self._pixmap_cache.clear()
        self._apply_theme_styles_only()
        self._render_grid()
        self._render_detail_panel()

    def refresh_view(self) -> None:
        acct = self._state.current_account
        overrides = (
            self._state.db.list_roster_overrides(acct.id)
            if (acct is not None and acct.id is not None)
            else []
        )
        entries, summary = build_codex_catalog(
            self._state.bundle.items,
            self._state.bundle.codex_meta,
            self._state.current_records,
            overrides,
        )
        self._all_entries = entries
        self._summary = summary

        # 刷新属性下拉选项（保持当前选中值）
        current_elem = str(self.element_combo.currentData() or "all")
        elements = list_codex_elements(entries)
        self.element_combo.blockSignals(True)
        self.element_combo.clear()
        self.element_combo.addItem("全部属性", userData="all")
        for elem in elements:
            self.element_combo.addItem(elem, userData=elem)
        elem_idx = self.element_combo.findData(current_elem)
        self.element_combo.setCurrentIndex(elem_idx if elem_idx >= 0 else 0)
        self.element_combo.blockSignals(False)

        self.kpi_total.set_content(
            f"{summary.owned_items} / {summary.total_items}",
            f"总收集率 {summary.completion_rate * 100:.1f}%",
        )
        self.kpi_chars.set_content(
            f"{summary.owned_characters} / {summary.total_characters}",
            f"角色收集率 {summary.character_completion_rate * 100:.1f}%",
        )
        self.kpi_motives.set_content(
            f"{summary.owned_motives} / {summary.total_motives}",
            f"动机收集率 {summary.motive_completion_rate * 100:.1f}%",
        )
        five_pct = (
            summary.owned_five_star / summary.total_five_star * 100.0
            if summary.total_five_star > 0
            else 0.0
        )
        self.kpi_five.set_content(
            f"{summary.owned_five_star} / {summary.total_five_star}",
            f"五星收集率 {five_pct:.1f}%",
        )

        self._apply_filters_and_render()

    def _on_reset_filters(self) -> None:
        if self._search_timer.isActive():
            self._search_timer.stop()
        controls = (
            self.type_combo,
            self.rarity_combo,
            self.ownership_combo,
            self.element_combo,
            self.limited_only_check,
            self.search_edit,
        )
        for ctrl in controls:
            ctrl.blockSignals(True)
        try:
            self.type_combo.setCurrentIndex(0)
            self.rarity_combo.setCurrentIndex(0)
            self.ownership_combo.setCurrentIndex(0)
            self.element_combo.setCurrentIndex(0)
            self.limited_only_check.setChecked(False)
            self.search_edit.clear()
        finally:
            for ctrl in controls:
                ctrl.blockSignals(False)
        self._apply_filters_and_render()

    def _apply_filters_and_render(self) -> None:
        item_type = cast(ItemTypeFilter, self.type_combo.currentData() or "all")
        rarity = int(self.rarity_combo.currentData() or 0)
        ownership = cast(OwnershipFilter, self.ownership_combo.currentData() or "all")
        element = str(self.element_combo.currentData() or "all")
        limited_only = self.limited_only_check.isChecked()
        query = self.search_edit.text().strip()

        self._filtered_entries = filter_codex_entries(
            self._all_entries,
            item_type=item_type,
            rarity=rarity,
            ownership=ownership,
            limited_only=limited_only,
            element=element,
            query=query,
        )

        unmatched_hint = ""
        if self._summary is not None and self._summary.unmatched_record_count > 0:
            unmatched_hint = f" · 另有 {self._summary.unmatched_record_count} 条待匹配记录"
        self.filter_hint_lbl.setText(
            f"匹配 {len(self._filtered_entries)} / {len(self._all_entries)} 项{unmatched_hint}"
        )

        if self._filtered_entries:
            valid_ids = {e.item_id for e in self._filtered_entries}
            if self._selected_item_id not in valid_ids:
                self._selected_item_id = self._filtered_entries[0].item_id
        else:
            self._selected_item_id = None

        self._render_grid()
        self._render_detail_panel()

    def _render_grid(self) -> None:
        for r in range(self._grid_max_row + 1):
            self._grid_layout.setRowStretch(r, 0)
        while self._grid_layout.count():
            child = self._grid_layout.takeAt(0)
            widget = child.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._tiles.clear()
        self._grid_max_row = 0

        pal = self._state.palette
        if not self._filtered_entries:
            empty_lbl = make_plain_label("当前筛选条件下暂无图鉴条目，请调整筛选词。")
            empty_lbl.setObjectName("MutedText")
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._grid_layout.addWidget(empty_lbl, 0, 0, 1, 4)
            return

        cols = 4
        for c in range(cols):
            self._grid_layout.setColumnStretch(c, 1)
        for idx, entry in enumerate(self._filtered_entries):
            row, col = divmod(idx, cols)
            pix = self._get_entry_pixmap(entry, 76, dimmed=not entry.owned)
            tile = _CodexTile(
                entry,
                pix,
                pal,
                selected=(entry.item_id == self._selected_item_id),
                parent=self._grid_host,
            )
            tile.clicked.connect(self.select_item)
            self._grid_layout.addWidget(tile, row, col)
            self._tiles[entry.item_id] = tile

        last_row = (len(self._filtered_entries) - 1) // cols + 1
        self._grid_max_row = last_row
        self._grid_layout.setRowStretch(last_row, 1)

    def select_item(self, item_id: str) -> None:
        self._selected_item_id = item_id
        pal = self._state.palette
        for tid, tile in self._tiles.items():
            tile.apply_border(pal, selected=(tid == item_id))
        self._render_detail_panel()

    def _get_selected_entry(self) -> CodexEntry | None:
        if self._selected_item_id is None:
            return None
        for entry in self._all_entries:
            if entry.item_id == self._selected_item_id:
                return entry
        return None

    def _render_detail_panel(self) -> None:
        entry = self._get_selected_entry()
        acct = self._state.current_account
        has_acct = acct is not None and acct.id is not None
        can_edit = has_acct and not self._state.is_sync_busy
        pal = self._state.palette

        if entry is None:
            self.detail_icon_lbl.clear()
            self.detail_name_lbl.setText("未选中图鉴条目")
            self.detail_stars_lbl.setText("")
            self.detail_tags_lbl.setText("")
            self.detail_own_headline_lbl.setText("尚未选择")
            self.detail_ownership_lbl.setText("点击左侧任意角色或动机卡片即可查看详情与补录。")
            self.detail_meta_lbl.setText("")
            self.detail_summary_lbl.setText("")
            self.detail_aliases_lbl.setText("")
            self.jump_sig_motive_btn.setVisible(False)
            self._pending_sig_motive_id = None
            self.extra_copies_spin.setValue(0)
            self.source_tag_combo.setCurrentIndex(0)
            self.override_note_edit.clear()
            self.extra_copies_spin.setEnabled(False)
            self.source_tag_combo.setEnabled(False)
            self.override_note_edit.setEnabled(False)
            self.save_override_btn.setEnabled(False)
            self.clear_override_btn.setEnabled(False)
            return

        self.detail_icon_lbl.setPixmap(self._get_entry_pixmap(entry, 76, dimmed=False))
        self.detail_name_lbl.setText(entry.name)

        star_color = _rarity_hex(int(entry.rarity), pal)
        self.detail_stars_lbl.setText("★" * int(entry.rarity))
        self.detail_stars_lbl.setStyleSheet(
            f"color: {star_color}; background: transparent; border: none; "
            "font-size: 13px; font-weight: 700;"
        )

        type_cn = "角色" if entry.item_type == "character" else "动机"
        lim_cn = "限定" if entry.is_limited else "常驻"
        elem_cn = entry.meta.element if (entry.meta is not None and entry.meta.element) else ""
        tag_parts = [type_cn, lim_cn] + ([elem_cn] if elem_cn else [])
        self.detail_tags_lbl.setText(" · ".join(tag_parts))

        tz_name = acct.server_timezone if acct is not None else "Etc/GMT-8"
        if entry.owned:
            first_str = (
                format_in_server_timezone(entry.first_obtained_at, tz_name)
                if entry.first_obtained_at
                else "非抽卡来源"
            )
            self.detail_own_headline_lbl.setText(
                f"已持有 ×{entry.total_copies}（重复阶数 +{entry.resonance_rank}）"
            )
            self.detail_own_headline_lbl.setStyleSheet(
                f"color: {pal.emerald}; background: transparent; border: none; "
                "font-size: 14px; font-weight: 700;"
            )
            self.detail_ownership_lbl.setText(
                f"抽卡 {entry.gacha_count} 份 · 非抽卡补录 {entry.extra_copies} 份\n"
                f"首获时间：{first_str}"
            )
        else:
            self.detail_own_headline_lbl.setText("尚未持有")
            self.detail_own_headline_lbl.setStyleSheet(
                f"color: {pal.muted}; background: transparent; border: none; "
                "font-size: 14px; font-weight: 700;"
            )
            self.detail_ownership_lbl.setText("可通过下方补录剧情加入、签到或兑换获得记录。")

        meta = entry.meta
        if meta is not None:
            meta_lines: list[str] = []
            if meta.identity:
                meta_lines.append(f"身份：{meta.identity}")
            if meta.combat_role:
                meta_lines.append(f"定位：{meta.combat_role}")
            if meta.faction:
                meta_lines.append(f"阵营：{meta.faction}")
            if meta.obtain_hint:
                meta_lines.append(f"获取：{meta.obtain_hint}")
            self.detail_meta_lbl.setText("\n".join(meta_lines))
            self.detail_summary_lbl.setText(meta.summary or "暂无百科简评。")

            if meta.signature_motive_id:
                sig_def = self._state.bundle.items.by_id().get(meta.signature_motive_id)
                if sig_def is not None:
                    self._pending_sig_motive_id = sig_def.item_id
                    safe_sig_name = sig_def.name.replace("&", "&&")
                    self.jump_sig_motive_btn.setText(f"查看推荐专武：{safe_sig_name}")
                    self.jump_sig_motive_btn.setVisible(True)
                else:
                    self._pending_sig_motive_id = None
                    self.jump_sig_motive_btn.setVisible(False)
            else:
                self._pending_sig_motive_id = None
                self.jump_sig_motive_btn.setVisible(False)
        else:
            self.detail_meta_lbl.setText(f"规范编号：{entry.item_id}")
            self.detail_summary_lbl.setText(
                "已收录于公测全量词典；支持通过社区数据包补充更多背景与推荐配装。"
            )
            self._pending_sig_motive_id = None
            self.jump_sig_motive_btn.setVisible(False)

        aliases_preview = " / ".join(entry.aliases[:5]) if entry.aliases else "无"
        self.detail_aliases_lbl.setText(f"多语别名：{aliases_preview}")

        self.extra_copies_spin.setValue(entry.extra_copies)
        src_val = entry.override_source_tag or "event"
        src_idx = self.source_tag_combo.findData(src_val)
        self.source_tag_combo.setCurrentIndex(src_idx if src_idx >= 0 else 0)
        self.override_note_edit.setText(entry.override_note)

        self.extra_copies_spin.setEnabled(can_edit)
        self.source_tag_combo.setEnabled(can_edit)
        self.override_note_edit.setEnabled(can_edit)
        self.save_override_btn.setEnabled(can_edit)
        self.clear_override_btn.setEnabled(
            can_edit and (entry.extra_copies > 0 or bool(entry.override_note))
        )

    def _on_jump_signature_motive(self) -> None:
        if not self._pending_sig_motive_id:
            return
        target_id = self._pending_sig_motive_id
        self._on_reset_filters()
        self.select_item(target_id)
        tile = self._tiles.get(target_id)
        if tile is not None:
            self._grid_scroll.ensureWidgetVisible(tile, 16, 24)

    def save_current_override(self) -> bool:
        """保存当前选中条目的非抽卡持有补录至数据库并刷新收集度。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再修改图鉴补录。",
                parent=self,
            )
            return False
        entry = self._get_selected_entry()
        acct = self._state.current_account
        if entry is None:
            return False
        if acct is None or acct.id is None:
            InfoBar.warning(
                title="尚未创建账号",
                content="请先在「记录同步」同步一次记录或载入演示数据，再补录图鉴持有状态。",
                parent=self,
                duration=4000,
            )
            return False

        copies = int(self.extra_copies_spin.value())
        source_tag = cast(RosterSourceType, self.source_tag_combo.currentData() or "event")
        note = self.override_note_edit.text().strip()
        try:
            saved = self._state.db.upsert_roster_override(
                acct.id,
                entry.item_id,
                extra_copies=copies,
                source_tag=source_tag,
                note=note,
            )
        except (DatabaseError, ValueError) as exc:
            InfoBar.error(title="保存补录失败", content=str(exc), parent=self, duration=4000)
            return False

        self._state.notify_roster_changed()
        if saved is None:
            InfoBar.success(
                title="已清除补录",
                content=f"已移除「{entry.name}」的非抽卡持有补录。",
                parent=self,
                duration=2500,
            )
        else:
            InfoBar.success(
                title="图鉴补录已保存",
                content=f"已更新「{entry.name}」的非抽卡持有补录（额外 {copies} 份）。",
                parent=self,
                duration=2800,
            )
        return True

    def clear_current_override(self) -> bool:
        """清除当前选中条目的非抽卡持有补录。"""
        if self._state.is_sync_busy:
            InfoBar.warning(
                title="同步进行中",
                content="请等待当前记录同步完成后再清除图鉴补录。",
                parent=self,
            )
            return False
        entry = self._get_selected_entry()
        acct = self._state.current_account
        if entry is None or acct is None or acct.id is None:
            return False
        try:
            removed = self._state.db.delete_roster_override(acct.id, entry.item_id)
        except DatabaseError as exc:
            InfoBar.error(title="清除补录失败", content=str(exc), parent=self, duration=4000)
            return False
        if removed:
            self._state.notify_roster_changed()
            InfoBar.success(
                title="已清除补录",
                content=f"已移除「{entry.name}」的非抽卡持有补录。",
                parent=self,
                duration=2500,
            )
        return removed
