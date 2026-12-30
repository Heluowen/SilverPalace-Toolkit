"""《白银之城》液态白银 × 雾都深蓝 × 绯红火漆双主题配色系统与 Fluent Widgets 联动。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from qfluentwidgets import Theme, setTheme, setThemeColor

from silver_palace.ui.scaling import ThemeMode


@dataclass(frozen=True, slots=True)
class VictoriaPalette:
    """《白银之城》维多利亚液银雾都双主题调色板（告别黑黄配，主打液银冰蓝与绯红火漆）。"""

    mode: ThemeMode
    bg: str
    surface: str
    surface_alt: str
    border: str
    accent: str
    gold: str
    silver: str
    muted: str
    crimson: str
    emerald: str
    purple: str
    track: str
    badge_bg: str
    hero_start: str
    hero_end: str


DARK_PALETTE: Final[VictoriaPalette] = VictoriaPalette(
    mode="dark",
    bg="#0B111C",
    surface="#121C2D",
    surface_alt="#19273D",
    border="#263B57",
    accent="#74B6E8",
    gold="#DFC89E",
    silver="#EAF1F8",
    muted="#8BA2BE",
    crimson="#D95367",
    emerald="#4CC9A4",
    purple="#A992EB",
    track="#1B2940",
    badge_bg="#142338",
    hero_start="#142238",
    hero_end="#0F1828",
)

LIGHT_PALETTE: Final[VictoriaPalette] = VictoriaPalette(
    mode="light",
    bg="#F1F5FA",
    surface="#FFFFFF",
    surface_alt="#E8EFF8",
    border="#CFDCEB",
    accent="#2A5D96",
    gold="#9C753B",
    silver="#152236",
    muted="#5A6F8A",
    crimson="#B8384C",
    emerald="#1D8A6B",
    purple="#6F52BA",
    track="#DFE8F3",
    badge_bg="#E7F0FA",
    hero_start="#FFFFFF",
    hero_end="#EBF2FA",
)


def get_palette(mode: ThemeMode) -> VictoriaPalette:
    """按深浅主题返回对应的《白银之城》液银调色板。"""
    return LIGHT_PALETTE if mode == "light" else DARK_PALETTE


def apply_fluent_theme(mode: ThemeMode) -> VictoriaPalette:
    """同步切换 Fluent Widgets 全局主题与液态白银冰蓝主强调色。"""
    palette = get_palette(mode)
    setTheme(Theme.LIGHT if mode == "light" else Theme.DARK)
    setThemeColor(palette.accent)
    return palette


def build_page_qss(palette: VictoriaPalette) -> str:
    """生成《白银之城》雾都侦探档案风格页面与微透明浮层卡片 QSS（透出底层液银动态背景）。"""
    card_rgba = "rgba(18, 28, 45, 218)" if palette.mode == "dark" else "rgba(255, 255, 255, 226)"
    hero_start_rgba = (
        "rgba(20, 34, 56, 226)" if palette.mode == "dark" else "rgba(255, 255, 255, 234)"
    )
    hero_end_rgba = (
        "rgba(15, 24, 40, 216)" if palette.mode == "dark" else "rgba(235, 242, 250, 224)"
    )
    scroll_handle = "rgba(116, 182, 232, 72)" if palette.mode == "dark" else "rgba(42, 93, 150, 72)"
    scroll_handle_hover = (
        "rgba(116, 182, 232, 138)" if palette.mode == "dark" else "rgba(42, 93, 150, 138)"
    )
    return f"""
        QScrollArea {{
            background-color: transparent;
            border: none;
        }}
        QScrollBar:vertical {{
            background: transparent;
            width: 8px;
            margin: 2px 1px 2px 1px;
        }}
        QScrollBar::handle:vertical {{
            background: {scroll_handle};
            min-height: 28px;
            border-radius: 4px;
        }}
        QScrollBar::handle:vertical:hover {{
            background: {scroll_handle_hover};
        }}
        QScrollBar::add-line:vertical,
        QScrollBar::sub-line:vertical,
        QScrollBar::add-page:vertical,
        QScrollBar::sub-page:vertical {{
            background: transparent;
            height: 0px;
        }}
        QWidget#qt_scrollarea_viewport,
        QWidget#ScrollContainer {{
            background-color: transparent;
        }}
        QFrame#HeroBanner {{
            background: qlineargradient(
                x1:0, y1:0, x2:1, y2:1,
                stop:0 {hero_start_rgba},
                stop:1 {hero_end_rgba}
            );
            border: 1px solid {palette.border};
            border-top: 2px solid {palette.accent};
            border-radius: 14px;
        }}
        QFrame#VictoriaCard {{
            background-color: {card_rgba};
            border: 1px solid {palette.border};
            border-radius: 12px;
        }}
        QLabel {{
            color: {palette.silver};
        }}
        QLabel#WaxSealBadge {{
            background-color: {palette.crimson};
            color: #FFFFFF;
            border-radius: 9px;
            padding: 3px 10px;
            font-size: 11px;
            font-weight: 700;
        }}
        QLabel#SilverTagBadge {{
            background-color: {palette.surface_alt};
            color: {palette.accent};
            border: 1px solid {palette.border};
            border-radius: 8px;
            padding: 2px 9px;
            font-size: 11px;
            font-weight: 600;
        }}
        QLabel#SectionTitle {{
            color: {palette.silver};
            font-size: 15px;
            font-weight: 700;
        }}
        QLabel#GoldHeading {{
            color: {palette.silver};
            font-size: 20px;
            font-weight: 700;
        }}
        QLabel#MutedText {{
            color: {palette.muted};
            font-size: 12px;
        }}
        QLabel#BodyText {{
            color: {palette.silver};
            font-size: 13px;
        }}
        QLabel#DangerText {{
            color: {palette.crimson};
            font-size: 12px;
            font-weight: 600;
        }}
    """
