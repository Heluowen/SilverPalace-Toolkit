"""维多利亚雾都银金双主题配色表与 Fluent Widgets 主题联动工具。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from qfluentwidgets import Theme, setTheme, setThemeColor

from silver_palace.ui.scaling import ThemeMode


@dataclass(frozen=True, slots=True)
class VictoriaPalette:
    """维多利亚雾都银金美学配色（PLAN.md v2.1）。"""

    mode: ThemeMode
    bg: str
    surface: str
    surface_alt: str
    border: str
    gold: str
    silver: str
    muted: str
    crimson: str
    emerald: str
    purple: str
    track: str
    badge_bg: str


DARK_PALETTE: Final[VictoriaPalette] = VictoriaPalette(
    mode="dark",
    bg="#0D1017",
    surface="#151B26",
    surface_alt="#1C2433",
    border="#2A3448",
    gold="#D4AF37",
    silver="#CBD5E1",
    muted="#94A3B8",
    crimson="#E11D48",
    emerald="#10B981",
    purple="#A880E0",
    track="#1E2738",
    badge_bg="#2E291A",
)

LIGHT_PALETTE: Final[VictoriaPalette] = VictoriaPalette(
    mode="light",
    bg="#F6F4EF",
    surface="#FFFFFF",
    surface_alt="#EFECE3",
    border="#DFD9CC",
    gold="#9A7418",
    silver="#1E293B",
    muted="#475569",
    crimson="#BE123C",
    emerald="#047857",
    purple="#7C3AED",
    track="#E5E0D5",
    badge_bg="#F6EED9",
)


def get_palette(mode: ThemeMode) -> VictoriaPalette:
    """按深浅主题返回对应的维多利亚银金调色板。"""
    return LIGHT_PALETTE if mode == "light" else DARK_PALETTE


def apply_fluent_theme(mode: ThemeMode) -> VictoriaPalette:
    """同步切换 Fluent Widgets 全局主题与维多利亚黄铜金强调色。"""
    palette = get_palette(mode)
    setTheme(Theme.LIGHT if mode == "light" else Theme.DARK)
    setThemeColor(palette.gold)
    return palette


def build_page_qss(palette: VictoriaPalette) -> str:
    """生成页面滚动区与分组容器的轻量高对比度 QSS。"""
    return f"""
        QScrollArea {{
            background-color: transparent;
            border: none;
        }}
        QWidget#ScrollContainer {{
            background-color: transparent;
        }}
        QFrame#VictoriaCard {{
            background-color: {palette.surface};
            border: 1px solid {palette.border};
            border-radius: 12px;
        }}
        QFrame#PreviewBanner {{
            background-color: {palette.badge_bg};
            border: 1px solid {palette.gold};
            border-radius: 10px;
        }}
        QLabel#SectionTitle {{
            color: {palette.silver};
            font-size: 16px;
            font-weight: 700;
        }}
        QLabel#GoldHeading {{
            color: {palette.gold};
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
