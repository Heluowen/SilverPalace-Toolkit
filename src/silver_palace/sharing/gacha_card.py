"""2x 超采样《白银之城》液银星辉·极夜杂志封面战报长图渲染器（默认隐藏 UID + 剥离元数据）。"""

from __future__ import annotations

import math
import os
import re
import sys
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageFont, PngImagePlugin

from silver_palace import APP_NAME, __version__
from silver_palace.config_loader import ConfigBundle
from silver_palace.gacha.luck_engine import LuckReport
from silver_palace.gacha.stats import AccountGachaSummary, GoldPullEvent, effective_gold_cost
from silver_palace.models.schema import ALL_POOL_TYPES, Account, mask_uid
from silver_palace.paths import AppPaths, get_windows_system32_dir, reject_unsafe_path
from silver_palace.sharing.item_icons import (
    IconRegistry,
    IconSecurityError,
    load_validated_rgba_image,
)

OUTPUT_WIDTH: Final[int] = 1080
RENDER_SCALE: Final[int] = 2
MAX_OUTPUT_HEIGHT: Final[int] = 4800
MAX_ROSTER_ITEMS: Final[int] = 20
MAX_TIMELINE_EVENTS: Final[int] = 12

# 方案 C：液银星辉 · 极夜杂志封面海报配色
BG_TOP: Final[tuple[int, int, int]] = (7, 12, 22)
BG_BOTTOM: Final[tuple[int, int, int]] = (12, 21, 38)
GLASS_BG: Final[tuple[int, int, int, int]] = (16, 27, 46, 228)
GLASS_HI: Final[tuple[int, int, int, int]] = (22, 37, 62, 240)
CARD_BORDER: Final[tuple[int, int, int, int]] = (54, 88, 128, 255)
ACCENT_BLUE: Final[tuple[int, int, int, int]] = (124, 194, 244, 255)
CHAMPAGNE_GOLD: Final[tuple[int, int, int, int]] = (232, 208, 162, 255)
SILVER_TEXT: Final[tuple[int, int, int, int]] = (242, 247, 252, 255)
MUTED_TEXT: Final[tuple[int, int, int, int]] = (144, 170, 200, 255)
CRIMSON_COLOR: Final[tuple[int, int, int, int]] = (224, 84, 106, 255)
EMERALD_COLOR: Final[tuple[int, int, int, int]] = (78, 212, 174, 255)
TRACK_BG: Final[tuple[int, int, int, int]] = (22, 36, 58, 255)

_BARCODE_PATTERN: Final[tuple[int, ...]] = (
    4,
    2,
    6,
    2,
    3,
    5,
    2,
    2,
    6,
    3,
    2,
    5,
    2,
    4,
    2,
    6,
    3,
    2,
)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont


@dataclass(frozen=True, slots=True)
class DossierRenderResult:
    """破幕战报长图渲染结果。"""

    image: Image.Image
    width: int
    height: int
    uid_hidden: bool
    suggested_filename: str


@dataclass(frozen=True, slots=True)
class _RosterEntry:
    icon_id: str | None
    display_name: str
    count: int
    best_pulls: int
    limited_tag: str = ""  # "up" | "off" | ""


@dataclass(frozen=True, slots=True)
class _SpotlightGold:
    icon_id: str | None
    display_name: str
    pool_label: str
    event: GoldPullEvent
    resets_on: str = "any_5star"


def _discover_font_candidates(*, bold: bool) -> list[Path]:
    """按平台构建中文字体多级回退链（Windows 通过 GetSystemDirectoryW 定位，零环境变量依赖）。"""
    candidates: list[Path] = []
    if sys.platform == "win32":
        fonts_dir = get_windows_system32_dir().parent / "Fonts"
        names = (
            ["msyhbd.ttc", "msyh.ttc", "simhei.ttf", "simsun.ttc"]
            if bold
            else ["msyh.ttc", "simhei.ttf", "simsun.ttc", "msyhbd.ttc"]
        )
        candidates.extend(fonts_dir / n for n in names)

    unix_candidates = [
        Path(
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
            if bold
            else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
        ),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
    ]
    candidates.extend(unix_candidates)
    return candidates


@lru_cache(maxsize=4)
def _resolve_cjk_font_path(bold: bool) -> str | None:
    for candidate in _discover_font_candidates(bold=bold):
        if candidate.is_file():
            return str(candidate)
    return None


@lru_cache(maxsize=64)
def load_cjk_font(size: int, *, bold: bool = False) -> FontType:
    """加载支持中文的 TrueType/TTC 字体（进程内 LRU 缓存，消除单次渲染 17 次重复读盘）。"""
    font_path = _resolve_cjk_font_path(bold)
    if font_path is not None:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: FontType) -> float:
    bbox = draw.textbbox((0, 0), text, font=font)
    return float(bbox[2] - bbox[0])


def _draw_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    *,
    fill: tuple[int, int, int, int] | tuple[int, int, int],
    font: FontType,
    anchor: str = "la",
) -> None:
    """跨字体安全锚点绘制（兼容 TrueType 与 Pillow 默认位图回退字体）。"""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = float(bbox[2] - bbox[0])
    th = float(bbox[3] - bbox[1])
    x, y = xy

    h_align = anchor[0] if len(anchor) >= 1 else "l"
    v_align = anchor[1] if len(anchor) >= 2 else "a"

    if h_align == "m":
        dx = x - tw / 2.0 - bbox[0]
    elif h_align == "r":
        dx = x - tw - bbox[0]
    else:
        dx = x - bbox[0]

    if v_align == "m":
        dy = y - th / 2.0 - bbox[1]
    elif v_align in ("b", "d"):
        dy = y - th - bbox[1]
    else:
        dy = y - bbox[1]

    draw.text((dx, dy), text, fill=fill, font=font)


def truncate_text_to_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: FontType,
    max_width: float,
) -> str:
    """按像素宽度安全截断超长名称并追加省略号，杜绝文本越界重叠。"""
    if max_width <= 0 or not text:
        return ""
    if _text_width(draw, text, font) <= max_width:
        return text

    ellipsis = "…"
    ellipsis_w = _text_width(draw, ellipsis, font)
    if ellipsis_w >= max_width:
        return ellipsis

    lo, hi = 0, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid] + ellipsis
        if _text_width(draw, candidate, font) <= max_width:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best or ellipsis


def _sanitize_dossier_nickname(account: Account, *, hide_uid: bool) -> str:
    """隐藏 UID 模式下同步清洗含明文或任意长度星号掩码 UID 的昵称（M17）。"""
    display_nick = account.nickname.strip()
    if hide_uid:
        masked_std = mask_uid(account.uid)
        masked_re = (
            re.compile(rf"{re.escape(account.uid[:2])}\*+{re.escape(account.uid[-2:])}")
            if len(account.uid) > 4
            else None
        )
        if (
            account.uid in display_nick
            or (masked_std and masked_std in display_nick)
            or (masked_re is not None and masked_re.search(display_nick) is not None)
            or _AUTO_MASKED_NICK_RE.match(display_nick)
        ):
            return "白银侦探"
    return display_nick or "白银侦探"


def suggest_dossier_filename(
    account: Account,
    *,
    hide_uid: bool = True,
    timestamp_utc: str | None = None,
) -> str:
    """生成导出 PNG 建议文件名：默认隐藏 UID 模式下绝不包含真实 UID（P2-SEC-04）。"""
    date_tag = (
        datetime.now(tz=UTC).strftime("%Y%m%d")
        if timestamp_utc is None
        else re.sub(r"[^0-9]", "", timestamp_utc)[:8] or "dossier"
    )
    if hide_uid:
        return f"silver_palace_dossier_{date_tag}.png"
    safe_uid = _SAFE_FILENAME_RE.sub("", account.uid)[:24] or "uid"
    return f"silver_palace_dossier_{safe_uid}_{date_tag}.png"


def save_clean_png(image: Image.Image, output_path: Path) -> Path:
    """保存纯净 PNG 并显式剥离全部 EXIF / PngInfo 文本元数据（P2-SEC-04）。"""
    safe_out = reject_unsafe_path(output_path, allow_missing=True).resolve()
    safe_out.parent.mkdir(parents=True, exist_ok=True)

    rgb_img = image.convert("RGB")
    clean_copy = Image.new("RGB", rgb_img.size)
    clean_copy.paste(rgb_img)

    empty_pnginfo = PngImagePlugin.PngInfo()
    tmp_out = safe_out.parent / f".{safe_out.name}.{uuid.uuid4().hex}.tmp"
    try:
        clean_copy.save(
            tmp_out,
            format="PNG",
            pnginfo=empty_pnginfo,
            optimize=True,
        )
        os.replace(tmp_out, safe_out)
    except Exception:
        tmp_out.unlink(missing_ok=True)
        raise
    return safe_out


def _build_vertical_gradient(
    size: tuple[int, int],
    top: tuple[int, int, int],
    bottom: tuple[int, int, int],
) -> Image.Image:
    """生成顺滑纵向渐变背景（1px 宽竖条双线性拉伸，极低耗时）。"""
    w, h = size
    strip = Image.new("RGBA", (1, h))
    denom = max(1, h - 1)
    pixels = [
        (
            int(top[0] + (bottom[0] - top[0]) * (yy / denom)),
            int(top[1] + (bottom[1] - top[1]) * (yy / denom)),
            int(top[2] + (bottom[2] - top[2]) * (yy / denom)),
            255,
        )
        for yy in range(h)
    ]
    strip.putdata(pixels)
    return strip.resize((w, h), Image.Resampling.BILINEAR)


def _draw_four_point_star(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int, int],
) -> None:
    """绘制维多利亚四角星芒修饰。"""
    inner = radius * 0.28
    pts = [
        (cx, cy - radius),
        (cx + inner, cy - inner),
        (cx + radius, cy),
        (cx + inner, cy + inner),
        (cx, cy + radius),
        (cx - inner, cy + inner),
        (cx - radius, cy),
        (cx - inner, cy - inner),
    ]
    draw.polygon(pts, fill=color)


def _paste_rounded(
    canvas: Image.Image,
    img: Image.Image,
    xy: tuple[int, int],
    radius: int,
) -> None:
    """将图标以抗锯齿圆角/圆形蒙版合成至目标画布。"""
    rgba = img.convert("RGBA")
    mask = Image.new("L", rgba.size, 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0, 0, rgba.width - 1, rgba.height - 1), radius=radius, fill=255)
    clipped = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    clipped.paste(rgba, (0, 0), mask)
    canvas.alpha_composite(clipped, xy)


_AUTO_MASKED_NICK_RE = re.compile(r"^白银侦探[·\-\s]+[A-Za-z0-9*]+$")


def _load_app_crest(paths: AppPaths, size: int) -> Image.Image | None:
    """加载内置《白银之城》液银火漆徽标（经统一图标防炸弹安全校验，缺失或异常时优雅跳过）。"""
    icon_path = paths.bundled_icons_dir / "app_icon.png"
    if not icon_path.is_file():
        return None
    try:
        raw_rgba, _, _, _ = load_validated_rgba_image(icon_path, expected_extension=".png")
        crest = raw_rgba.resize((size, size), Image.Resampling.LANCZOS)
        raw_rgba.close()
    except (IconSecurityError, OSError, ValueError):
        return None
    mask = Image.new("L", (size, size), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0, 0, size - 1, size - 1), radius=max(4, size // 5), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(crest, (0, 0), mask)
    return out


def _draw_radar_chart(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    *,
    cx: int,
    cy: int,
    radius: int,
    report: LuckReport,
    font_label: FontType,
    scale: int,
) -> None:
    """原生 Pillow 矢量绘制五维欧气雷达图（正五边形透明叠层 + 五向安全防越界对齐）。"""
    dim_order = ("u_gold", "u_limited", "u_pity", "u_steady", "u_4star")
    angles = tuple(-math.pi / 2.0 + i * (2.0 * math.pi / 5.0) for i in range(5))
    grid_color = (64, 98, 140, 150)

    for ring_ratio in (0.33, 0.66, 1.0):
        r = radius * ring_ratio
        pts = [(cx + r * math.cos(a), cy + r * math.sin(a)) for a in angles]
        draw.polygon(pts, outline=grid_color, width=2 * scale)

    for a in angles:
        draw.line(
            [(cx, cy), (cx + radius * math.cos(a), cy + radius * math.sin(a))],
            fill=grid_color,
            width=scale,
        )

    data_pts: list[tuple[float, float]] = []
    for key, a in zip(dim_order, angles, strict=True):
        dim = report.dimensions.get(key)
        val = 50.0 if dim is None or dim.score is None else max(10.0, min(100.0, dim.score))
        r = radius * (val / 100.0)
        data_pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))

    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay, "RGBA")
    ov_draw.polygon(
        data_pts,
        fill=(*ACCENT_BLUE[:3], 74),
        outline=ACCENT_BLUE,
        width=3 * scale,
    )
    canvas.alpha_composite(overlay)

    for px, py in data_pts:
        dot_r = 5 * scale
        draw.ellipse((px - dot_r, py - dot_r, px + dot_r, py + dot_r), fill=CHAMPAGNE_GOLD)

    gap = 14 * scale
    for idx, (key, a) in enumerate(zip(dim_order, angles, strict=True)):
        dim = report.dimensions.get(key)
        if dim is not None:
            val_txt = f"{dim.score:.0f}" if dim.score is not None else "--"
            caption = f"{dim.label} {val_txt}"
            fill = SILVER_TEXT if dim.active else MUTED_TEXT
        else:
            caption = "--"
            fill = MUTED_TEXT

        vx = cx + radius * math.cos(a)
        vy = cy + radius * math.sin(a)
        if idx == 0:  # 顶（出金效率）
            _draw_text(draw, (cx, vy - gap), caption, fill=fill, font=font_label, anchor="mb")
        elif idx == 1:  # 右上（限定效率）
            _draw_text(draw, (vx + gap, vy), caption, fill=fill, font=font_label, anchor="lm")
        elif idx == 2:  # 右下（提前爆发）
            _draw_text(
                draw, (vx - 6 * scale, vy + gap), caption, fill=fill, font=font_label, anchor="la"
            )
        elif idx == 3:  # 左下（抗非稳健）
            _draw_text(
                draw, (vx + 6 * scale, vy + gap), caption, fill=fill, font=font_label, anchor="ra"
            )
        else:  # 左上（紫光手气）
            _draw_text(draw, (vx - gap, vy), caption, fill=fill, font=font_label, anchor="rm")


def _collect_roster_5star(
    summary: AccountGachaSummary,
    bundle: ConfigBundle,
) -> list[_RosterEntry]:
    """聚合账号全池 5★ 持有清单（优先规范 item_id，自动回退名称/别名解析真实图标）。"""
    counter: Counter[str] = Counter()
    display_map: dict[str, str] = {}
    icon_map: dict[str, str | None] = {}
    best_pulls_map: dict[str, int] = {}
    tag_map: dict[str, str] = {}

    for pool_type in ALL_POOL_TYPES:
        resets_on = bundle.rules.pools[pool_type].hard_pity_resets_on
        for ev in summary.pools[pool_type].gold_events:
            resolved = bundle.items.resolve_item(item_id=ev.item_id, item_name=ev.item_name)
            key = (
                resolved.item_id if resolved is not None else (ev.item_id or f"raw:{ev.item_name}")
            )
            counter[key] += 1
            cost = effective_gold_cost(ev, hard_pity_resets_on=resets_on)
            prev_best = best_pulls_map.get(key)
            if prev_best is None or cost < prev_best:
                best_pulls_map[key] = cost
            if resets_on == "rate_up_5star" and ev.is_rate_up is True:
                tag_map[key] = "up"
            elif resets_on == "rate_up_5star" and ev.is_rate_up is False:
                tag_map.setdefault(key, "off")
            else:
                tag_map.setdefault(key, "")
            if resolved is not None:
                display_map[key] = resolved.name
                icon_map[key] = resolved.icon_id
            else:
                display_map[key] = ev.item_name
                icon_map[key] = None

    ranked = sorted(
        counter.items(),
        key=lambda kv: (best_pulls_map[kv[0]], -kv[1], display_map[kv[0]]),
    )
    return [
        _RosterEntry(
            icon_id=icon_map[k],
            display_name=display_map[k],
            count=cnt,
            best_pulls=best_pulls_map[k],
            limited_tag=tag_map.get(k, ""),
        )
        for k, cnt in ranked[:MAX_ROSTER_ITEMS]
    ]


def _collect_recent_golds(
    summary: AccountGachaSummary,
    bundle: ConfigBundle,
) -> list[tuple[str, int, str, GoldPullEvent]]:
    """收集跨池最新五星出金事件（按时间倒序取前 MAX_TIMELINE_EVENTS 条）。"""
    rows: list[tuple[str, int, str, GoldPullEvent]] = []
    for pool_type in ALL_POOL_TYPES:
        ps = summary.pools[pool_type]
        rule = bundle.rules.pools[pool_type]
        for ev in ps.gold_events:
            rows.append((ps.display_name, rule.hard_pity, rule.hard_pity_resets_on, ev))
    rows.sort(key=lambda item: (item[3].pulled_at, item[3].pull_index), reverse=True)
    return rows[:MAX_TIMELINE_EVENTS]


def _pick_spotlight_gold(
    summary: AccountGachaSummary,
    bundle: ConfigBundle,
) -> tuple[_SpotlightGold, int] | None:
    """挑选账号最高光五星出金（按真实保底消耗优先抽数最少、其次当期 UP 角色/武器）。"""
    candidates: list[tuple[int, int, str, _SpotlightGold]] = []

    for pool_type in ALL_POOL_TYPES:
        ps = summary.pools[pool_type]
        resets_on = bundle.rules.pools[pool_type].hard_pity_resets_on
        for ev in ps.gold_events:
            resolved = bundle.items.resolve_item(item_id=ev.item_id, item_name=ev.item_name)
            if resolved is not None:
                name = resolved.name
                icon_id = resolved.icon_id
            else:
                name = ev.item_name
                icon_id = None
            cost = effective_gold_cost(ev, hard_pity_resets_on=resets_on)
            up_rank = 0 if ev.is_rate_up is True else 1
            candidates.append(
                (
                    cost,
                    up_rank,
                    ev.pulled_at,
                    _SpotlightGold(
                        icon_id=icon_id,
                        display_name=name,
                        pool_label=ps.display_name,
                        event=ev,
                        resets_on=resets_on,
                    ),
                )
            )

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3], candidates[0][0]


def _overall_avg_pulls(summary: AccountGachaSummary) -> float | None:
    """计算全五池五星平均消耗抽数。"""
    all_used = [
        ev.pulls_used for pool_type in ALL_POOL_TYPES for ev in summary.pools[pool_type].gold_events
    ]
    if not all_used:
        return None
    return sum(all_used) / len(all_used)


def _kpi_avg_pulls(summary: AccountGachaSummary) -> tuple[str, float | None]:
    """返回战报顶部均抽 KPI：存在限定 UP 金时按真实大保底统计限定均抽，否则回退全池均抽。"""
    limited_up_costs = [
        effective_gold_cost(ev, hard_pity_resets_on=ps.hard_pity_resets_on)
        for pool_type in ALL_POOL_TYPES
        for ps in (summary.pools[pool_type],)
        if ps.hard_pity_resets_on == "rate_up_5star"
        for ev in ps.gold_events
        if ev.is_rate_up is True
    ]
    if limited_up_costs:
        return "限定均抽", sum(limited_up_costs) / len(limited_up_costs)
    return "平均出金", _overall_avg_pulls(summary)


def _grade_accent_color(grade: str) -> tuple[int, int, int, int]:
    if grade in ("EX", "S"):
        return CHAMPAGNE_GOLD
    if grade == "A":
        return EMERALD_COLOR
    if grade == "D":
        return CRIMSON_COLOR
    return ACCENT_BLUE


def render_gacha_dossier(
    *,
    account: Account,
    summary: AccountGachaSummary,
    luck_report: LuckReport,
    bundle: ConfigBundle,
    paths: AppPaths,
    hide_uid: bool = True,
) -> DossierRenderResult:
    """渲染 1080px 宽（内部 2x 超采样）《白银之城》液银星辉·极夜杂志封面战报长图。"""
    s = RENDER_SCALE
    w = OUTPUT_WIDTH * s
    pad = 48 * s
    gap = 24 * s

    roster = _collect_roster_5star(summary, bundle)
    recent_golds = _collect_recent_golds(summary, bundle)
    spotlight_pair = _pick_spotlight_gold(summary, bundle)
    spotlight, spotlight_cost = spotlight_pair if spotlight_pair is not None else (None, 0)
    avg_kpi_label, avg_kpi_val = _kpi_avg_pulls(summary)

    # 动态布局高度（严格控制在 MAX_OUTPUT_HEIGHT 内）
    hero_bottom = 264 * s
    spot_h = 260 * s
    mid_h = 370 * s

    roster_cols = 5
    roster_rows = math.ceil(len(roster) / roster_cols) if roster else 0
    roster_tile_h = 204 * s
    roster_row_gap = 16 * s
    roster_h = (
        150 * s
        if roster_rows == 0
        else 70 * s
        + roster_rows * roster_tile_h
        + max(0, roster_rows - 1) * roster_row_gap
        + 26 * s
    )

    tl_h = 150 * s if not recent_golds else 84 * s + len(recent_golds) * 48 * s + 24 * s
    footer_band = 74 * s

    raw_h = hero_bottom + spot_h + gap + mid_h + gap + roster_h + gap + tl_h + footer_band
    h = min(raw_h, MAX_OUTPUT_HEIGHT * s)

    canvas = _build_vertical_gradient((w, h), BG_TOP, BG_BOTTOM)

    # 字体家族
    f_edition = load_cjk_font(15 * s, bold=True)
    f_title = load_cjk_font(38 * s, bold=True)
    f_meta = load_cjk_font(15 * s, bold=False)
    f_h2 = load_cjk_font(22 * s, bold=True)
    f_spot_title = load_cjk_font(29 * s, bold=True)
    f_spot_sub = load_cjk_font(17 * s, bold=False)
    f_pill_lbl = load_cjk_font(13 * s, bold=False)
    f_pill_val = load_cjk_font(22 * s, bold=True)
    f_body_b = load_cjk_font(16 * s, bold=True)
    f_small = load_cjk_font(14 * s, bold=False)
    f_small_b = load_cjk_font(14 * s, bold=True)
    f_tiny_b = load_cjk_font(13 * s, bold=True)
    f_tl_name = load_cjk_font(17 * s, bold=True)
    f_tl_val = load_cjk_font(18 * s, bold=True)
    f_tl_val_compact = load_cjk_font(15 * s, bold=True)
    f_grade = load_cjk_font((48 if len(luck_report.grade) > 1 else 58) * s, bold=True)
    f_grade_sub = load_cjk_font(16 * s, bold=True)
    f_watermark = load_cjk_font((240 if len(luck_report.grade) > 1 else 320) * s, bold=True)

    # ------------------------------------------------------------------
    # 背景氛围叠层：斜切液银星辉光带 + 巨幅半透明血统水印 + 杂志细参考线
    # ------------------------------------------------------------------
    fx = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    fd = ImageDraw.Draw(fx, "RGBA")
    fd.polygon([(0, 0), (w, 0), (w, 340 * s), (0, 490 * s)], fill=(22, 42, 74, 155))
    fd.polygon(
        [(0, 465 * s), (w, 315 * s), (w, 330 * s), (0, 480 * s)],
        fill=(116, 182, 232, 92),
    )
    _draw_text(
        fd,
        (w - 210 * s, 180 * s),
        luck_report.grade,
        fill=(116, 182, 232, 28),
        font=f_watermark,
        anchor="mm",
    )
    for gx in (44 * s, w - 44 * s):
        fd.line((gx, 36 * s, gx, h - 36 * s), fill=(116, 182, 232, 40), width=s)
    for sx, sy, sr in ((720, 88, 12), (180, 420, 9), (980, 760, 11), (120, 1280, 10)):
        if sy * s < h - 80 * s:
            _draw_four_point_star(fd, sx * s, sy * s, sr * s, (220, 238, 255, 110))
    canvas.alpha_composite(fx)

    draw = ImageDraw.Draw(canvas, "RGBA")
    registry = IconRegistry(paths)

    # ------------------------------------------------------------------
    # 1. 极夜杂志封面 Hero 抬头（徽标 + 刊号 + 装饰条形码 + 悬浮玻璃血统圆章）
    # ------------------------------------------------------------------
    y = 48 * s
    crest = _load_app_crest(paths, 72 * s)
    title_x = pad + 90 * s if crest is not None else pad
    if crest is not None:
        canvas.alpha_composite(crest, (pad, y))

    edition_label = "SILVER PALACE · EDITION 01"
    _draw_text(draw, (title_x, y + 6 * s), edition_label, fill=ACCENT_BLUE, font=f_edition)
    _draw_text(draw, (title_x, y + 32 * s), "白银之城 · 破幕战报", fill=SILVER_TEXT, font=f_title)

    # 杂志风装饰条形码小组件 + 隐私受控编号条（位于前 200px 头部安全区内）
    bc_x = pad + 4 * s
    bc_y = y + 96 * s
    cur_x = bc_x
    for bw in _BARCODE_PATTERN:
        draw.rectangle((cur_x, bc_y, cur_x + bw * s, bc_y + 24 * s), fill=(180, 210, 240, 165))
        cur_x += (bw + 3) * s

    uid_tag = "UID 已隐藏" if hide_uid else f"UID {account.uid}"
    display_nick = _sanitize_dossier_nickname(account, hide_uid=hide_uid)
    safe_nick = truncate_text_to_width(draw, display_nick, f_meta, 180 * s)
    meta_raw = (
        f"NO. SP-{summary.total_pulls:05d}  ·  {safe_nick}  ·  "
        f"{uid_tag}  ·  {account.region.upper()}"
    )
    meta_max_w = (w - pad - 204 * s) - (cur_x + 14 * s)
    meta_txt = truncate_text_to_width(draw, meta_raw, f_meta, max(120 * s, meta_max_w))
    _draw_text(
        draw, (cur_x + 14 * s, bc_y + 12 * s), meta_txt, fill=MUTED_TEXT, font=f_meta, anchor="lm"
    )

    # 右侧悬浮玻璃态血统圆章（预留充裕下边距，绝不与下方卡片贴边）
    rcx, rcy, rr = w - pad - 102 * s, y + 98 * s, 80 * s
    grade_color = _grade_accent_color(luck_report.grade)
    draw.ellipse(
        (rcx - rr, rcy - rr, rcx + rr, rcy + rr),
        fill=(12, 22, 38, 240),
        outline=CARD_BORDER,
        width=3 * s,
    )
    score_ratio = (
        max(0.05, min(1.0, luck_report.composite_score / 100.0))
        if summary.total_pulls > 0
        else 0.08
    )
    draw.arc(
        (rcx - rr + 6 * s, rcy - rr + 6 * s, rcx + rr - 6 * s, rcy + rr - 6 * s),
        start=-90,
        end=-90 + int(360 * score_ratio),
        fill=ACCENT_BLUE,
        width=7 * s,
    )
    _draw_text(
        draw, (rcx, rcy - 12 * s), luck_report.grade, fill=grade_color, font=f_grade, anchor="mm"
    )
    score_sub = f"{luck_report.composite_score:.1f} 分" if summary.total_pulls > 0 else "待统计"
    _draw_text(
        draw, (rcx, rcy + 39 * s), score_sub, fill=ACCENT_BLUE, font=f_grade_sub, anchor="mm"
    )

    y = hero_bottom

    # ------------------------------------------------------------------
    # 2. 「高光欧气瞬间」Spotlight 主角展示卡 + 4 枚玻璃态数据胶囊
    # ------------------------------------------------------------------
    draw.rounded_rectangle(
        (pad, y, w - pad, y + spot_h),
        radius=22 * s,
        fill=GLASS_BG,
        outline=ACCENT_BLUE,
        width=2 * s,
    )

    av_cx, av_cy = pad + 118 * s, y + 130 * s
    draw.ellipse(
        (av_cx - 86 * s, av_cy - 86 * s, av_cx + 86 * s, av_cy + 86 * s),
        fill=(26, 48, 78, 255),
        outline=ACCENT_BLUE,
        width=3 * s,
    )
    if spotlight is not None:
        hero_ico, _ = registry.load_icon(
            spotlight.icon_id,
            label=spotlight.display_name,
            rarity=5,
            size=144 * s,
        )
        _paste_rounded(canvas, hero_ico, (av_cx - 72 * s, av_cy - 72 * s), 72 * s)
    elif crest is not None:
        big_crest = _load_app_crest(paths, 136 * s)
        if big_crest is not None:
            _paste_rounded(canvas, big_crest, (av_cx - 68 * s, av_cy - 68 * s), 68 * s)
    else:
        _draw_four_point_star(draw, av_cx, av_cy, 44 * s, ACCENT_BLUE)

    # 绯红高光小胶囊标签
    pill_badge_text = "高光欧气瞬间" if spotlight is not None else "白银城侦探档案"
    pill_badge_w = int(_text_width(draw, pill_badge_text, f_edition)) + 44 * s
    draw.rounded_rectangle(
        (pad + 232 * s, y + 30 * s, pad + 232 * s + pill_badge_w, y + 60 * s),
        radius=14 * s,
        fill=CRIMSON_COLOR if spotlight is not None else (34, 62, 98, 255),
    )
    _draw_text(
        draw,
        (pad + 232 * s + pill_badge_w / 2.0, y + 45 * s),
        pill_badge_text,
        fill=(255, 255, 255, 255),
        font=f_edition,
        anchor="mm",
    )

    spot_text_max_w = (w - pad - 28 * s) - (pad + 232 * s)
    if spotlight is not None:
        if spotlight.event.is_rate_up is True:
            up_phrase = "限定入魂"
        elif spotlight.resets_on == "rate_up_5star" and spotlight.event.is_rate_up is False:
            up_phrase = "常驻出金"
        else:
            up_phrase = "破幕出金"
        raw_headline = f"{spotlight.display_name} · {spotlight_cost} 抽{up_phrase}"
        extra_note = (
            luck_report.sample_notice
            if luck_report.is_small_sample and luck_report.sample_notice
            else (
                f"{luck_report.highlights[0]} · {luck_report.title}"
                if luck_report.highlights
                else luck_report.title
            )
        )
    else:
        raw_headline = luck_report.title or "静候第一缕银光"
        extra_note = "暂未收录五星破幕记录，完成同步后自动点亮高光证物"

    _draw_text(
        draw,
        (pad + 232 * s, y + 76 * s),
        truncate_text_to_width(draw, raw_headline, f_spot_title, spot_text_max_w),
        fill=SILVER_TEXT,
        font=f_spot_title,
    )
    _draw_text(
        draw,
        (pad + 232 * s, y + 122 * s),
        truncate_text_to_width(draw, extra_note, f_spot_sub, spot_text_max_w),
        fill=MUTED_TEXT,
        font=f_spot_sub,
    )

    # 4 枚玻璃态迷你数据胶囊
    avg_disp = f"{avg_kpi_val:.1f}" if avg_kpi_val is not None else "--"
    kpi_pills: tuple[tuple[str, str, tuple[int, int, int, int]], ...] = (
        (f"{summary.total_pulls:,}", "累计抽数", ACCENT_BLUE),
        (f"{summary.total_5star}", "五星总数", CHAMPAGNE_GOLD),
        (avg_disp, avg_kpi_label, EMERALD_COLOR),
        (f"{summary.estimated_currency_spent:,}", f"{summary.currency_name}消耗", SILVER_TEXT),
    )
    pill_w = 166 * s
    for idx, (pval, plabel, pcolor) in enumerate(kpi_pills):
        px = pad + 232 * s + idx * (pill_w + 12 * s)
        py = y + 166 * s
        draw.rounded_rectangle(
            (px, py, px + pill_w, py + 66 * s),
            radius=12 * s,
            fill=GLASS_HI,
            outline=CARD_BORDER,
            width=s,
        )
        _draw_text(draw, (px + 16 * s, py + 10 * s), plabel, fill=MUTED_TEXT, font=f_pill_lbl)
        _draw_text(
            draw,
            (px + 16 * s, py + 32 * s),
            truncate_text_to_width(draw, pval, f_pill_val, pill_w - 28 * s),
            fill=pcolor,
            font=f_pill_val,
        )

    y += spot_h + gap

    # ------------------------------------------------------------------
    # 3. 杂志双栏：左半五维欧气雷达 + 右半五池保底追踪
    # ------------------------------------------------------------------
    left_w = 430 * s
    right_x = pad + left_w + 20 * s
    right_w = w - pad - right_x

    draw.rounded_rectangle(
        (pad, y, pad + left_w, y + mid_h),
        radius=20 * s,
        fill=GLASS_BG,
        outline=CARD_BORDER,
        width=2 * s,
    )
    _draw_text(draw, (pad + 24 * s, y + 20 * s), "五维欧气雷达", fill=SILVER_TEXT, font=f_h2)
    _draw_radar_chart(
        canvas,
        draw,
        cx=pad + left_w // 2,
        cy=y + 206 * s,
        radius=78 * s,
        report=luck_report,
        font_label=f_small_b,
        scale=s,
    )

    draw.rounded_rectangle(
        (right_x, y, right_x + right_w, y + mid_h),
        radius=20 * s,
        fill=GLASS_BG,
        outline=CARD_BORDER,
        width=2 * s,
    )
    _draw_text(draw, (right_x + 24 * s, y + 20 * s), "五池保底追踪", fill=SILVER_TEXT, font=f_h2)

    for idx, pool_type in enumerate(ALL_POOL_TYPES):
        ps = summary.pools[pool_type]
        py = y + 66 * s + idx * 57 * s
        _draw_text(
            draw,
            (right_x + 24 * s, py),
            truncate_text_to_width(draw, ps.display_name, f_body_b, 102 * s),
            fill=SILVER_TEXT,
            font=f_body_b,
        )
        if (
            ps.hard_pity_resets_on == "rate_up_5star"
            and ps.rate_up_5star_count > 0
            and ps.avg_pulls_per_rate_up_5star is not None
        ):
            pool_meta = (
                f"UP {ps.rate_up_5star_count} (均{ps.avg_pulls_per_rate_up_5star:.1f})"
                f" · 共 {ps.total_pulls} 抽"
            )
        else:
            pool_meta = f"5★ {ps.count_5star} · 共 {ps.total_pulls} 抽"
        _draw_text(
            draw,
            (right_x + 132 * s, py + 2 * s),
            truncate_text_to_width(draw, pool_meta, f_small, right_w - 236 * s),
            fill=MUTED_TEXT,
            font=f_small,
        )
        pity_ratio = min(1.0, ps.pity_5star_current / max(1, ps.hard_pity))
        pity_color = CRIMSON_COLOR if pity_ratio >= 0.85 else ACCENT_BLUE
        _draw_text(
            draw,
            (right_x + right_w - 24 * s, py),
            f"{ps.pity_5star_current}/{ps.hard_pity}",
            fill=pity_color,
            font=f_body_b,
            anchor="ra",
        )
        bar_x0 = right_x + 24 * s
        bar_x1 = right_x + right_w - 24 * s
        draw.rounded_rectangle(
            (bar_x0, py + 30 * s, bar_x1, py + 40 * s),
            radius=5 * s,
            fill=TRACK_BG,
        )
        if ps.pity_5star_current > 0:
            fw = max(14 * s, int((bar_x1 - bar_x0) * pity_ratio))
            draw.rounded_rectangle(
                (bar_x0, py + 30 * s, min(bar_x1, bar_x0 + fw), py + 40 * s),
                radius=5 * s,
                fill=pity_color,
            )

    y += mid_h + gap

    # ------------------------------------------------------------------
    # 4. 五星收藏陈列室（5 列杂志展柜，支持多行自动延展与数量角标）
    # ------------------------------------------------------------------
    if y + roster_h <= h - footer_band + 8 * s:
        draw.rounded_rectangle(
            (pad, y, w - pad, y + roster_h),
            radius=20 * s,
            fill=GLASS_BG,
            outline=CARD_BORDER,
            width=2 * s,
        )
        _draw_text(draw, (pad + 28 * s, y + 22 * s), "五星收藏陈列室", fill=SILVER_TEXT, font=f_h2)

        if not roster:
            _draw_text(
                draw,
                (w // 2, y + 96 * s),
                "暂未收录五星收藏记录",
                fill=MUTED_TEXT,
                font=f_spot_sub,
                anchor="mm",
            )
        else:
            tgap = 16 * s
            tw = (w - 2 * pad - 56 * s - (roster_cols - 1) * tgap) // roster_cols
            for idx, entry in enumerate(roster):
                col = idx % roster_cols
                row = idx // roster_cols
                tx = pad + 28 * s + col * (tw + tgap)
                ty = y + 70 * s + row * (roster_tile_h + roster_row_gap)
                if ty + roster_tile_h > y + roster_h:
                    break
                draw.rounded_rectangle(
                    (tx, ty, tx + tw, ty + roster_tile_h),
                    radius=14 * s,
                    fill=GLASS_HI,
                    outline=CARD_BORDER,
                    width=s,
                )
                ico, _ = registry.load_icon(
                    entry.icon_id,
                    label=entry.display_name,
                    rarity=5,
                    size=108 * s,
                )
                ix = tx + (tw - 108 * s) // 2
                iy = ty + 16 * s
                _paste_rounded(canvas, ico, (ix, iy), 14 * s)

                if entry.count > 1:
                    cnt_txt = f"×{entry.count}"
                    cw = int(_text_width(draw, cnt_txt, f_tiny_b)) + 16 * s
                    draw.rounded_rectangle(
                        (ix + 108 * s - cw, iy, ix + 108 * s, iy + 24 * s),
                        radius=7 * s,
                        fill=(12, 22, 38, 228),
                        outline=CHAMPAGNE_GOLD,
                        width=s,
                    )
                    _draw_text(
                        draw,
                        (ix + 108 * s - cw / 2.0, iy + 12 * s),
                        cnt_txt,
                        fill=CHAMPAGNE_GOLD,
                        font=f_tiny_b,
                        anchor="mm",
                    )

                short_name = truncate_text_to_width(draw, entry.display_name, f_body_b, tw - 16 * s)
                _draw_text(
                    draw,
                    (tx + tw / 2.0, ty + 146 * s),
                    short_name,
                    fill=SILVER_TEXT,
                    font=f_body_b,
                    anchor="mm",
                )
                if entry.count > 1:
                    sub_tag = f"最欧 {entry.best_pulls} 抽"
                    sub_color = CHAMPAGNE_GOLD
                elif entry.limited_tag == "up":
                    sub_tag = f"限定UP · {entry.best_pulls} 抽"
                    sub_color = CHAMPAGNE_GOLD
                elif entry.limited_tag == "off":
                    sub_tag = f"常驻 · {entry.best_pulls} 抽"
                    sub_color = ACCENT_BLUE
                else:
                    sub_tag = f"★★★★★  {entry.best_pulls} 抽"
                    sub_color = CHAMPAGNE_GOLD
                _draw_text(
                    draw,
                    (tx + tw / 2.0, ty + 176 * s),
                    truncate_text_to_width(draw, sub_tag, f_tiny_b, tw - 12 * s),
                    fill=sub_color,
                    font=f_tiny_b,
                    anchor="mm",
                )

        y += roster_h + gap

    # ------------------------------------------------------------------
    # 5. 破幕出金脉络（杂志序号式进度条）
    # ------------------------------------------------------------------
    if y + tl_h <= h - footer_band + 8 * s:
        draw.rounded_rectangle(
            (pad, y, w - pad, y + tl_h),
            radius=20 * s,
            fill=GLASS_BG,
            outline=CARD_BORDER,
            width=2 * s,
        )
        _draw_text(draw, (pad + 28 * s, y + 22 * s), "破幕出金脉络", fill=SILVER_TEXT, font=f_h2)

        if not recent_golds:
            _draw_text(
                draw,
                (w // 2, y + 96 * s),
                "暂无五星出金记录",
                fill=MUTED_TEXT,
                font=f_spot_sub,
                anchor="mm",
            )
        else:
            has_gap_detail = any(
                resets_on == "rate_up_5star"
                and ev.is_rate_up is True
                and ev.pity_used != ev.pulls_used
                for _pn, _hp, resets_on, ev in recent_golds
            )
            bar_x0 = pad + 372 * s
            right_reserve = 216 * s if has_gap_detail else 140 * s
            bar_w = w - pad - right_reserve - bar_x0
            for idx, (pool_name, hard_pity, resets_on, ev) in enumerate(recent_golds):
                ry = y + 84 * s + idx * 48 * s
                if ry + 18 * s > y + tl_h:
                    break
                cost = effective_gold_cost(ev, hard_pity_resets_on=resets_on)
                if cost <= int(0.35 * hard_pity):
                    bar_c = EMERALD_COLOR
                elif cost >= int(0.85 * hard_pity):
                    bar_c = CRIMSON_COLOR
                else:
                    bar_c = ACCENT_BLUE

                _draw_text(
                    draw,
                    (pad + 28 * s, ry),
                    f"{idx + 1:02d}",
                    fill=ACCENT_BLUE,
                    font=f_body_b,
                    anchor="lm",
                )
                if resets_on == "rate_up_5star" and ev.is_rate_up is True:
                    tag_suffix = " [限定UP]"
                elif ev.is_rate_up is False:
                    tag_suffix = " [常驻]"
                else:
                    tag_suffix = ""
                resolved_ev = bundle.items.resolve_item(item_id=ev.item_id, item_name=ev.item_name)
                ev_disp_name = resolved_ev.name if resolved_ev is not None else ev.item_name
                label_txt = truncate_text_to_width(
                    draw,
                    f"{ev_disp_name}{tag_suffix}  ·  {pool_name}",
                    f_tl_name,
                    286 * s,
                )
                _draw_text(
                    draw,
                    (pad + 70 * s, ry),
                    label_txt,
                    fill=SILVER_TEXT,
                    font=f_tl_name,
                    anchor="lm",
                )
                draw.rounded_rectangle(
                    (bar_x0, ry - 9 * s, bar_x0 + bar_w, ry + 9 * s),
                    radius=9 * s,
                    fill=TRACK_BG,
                )
                ratio = min(1.0, max(0.04, cost / max(1, hard_pity)))
                fw = max(22 * s, int(bar_w * ratio))
                draw.rounded_rectangle(
                    (bar_x0, ry - 9 * s, min(bar_x0 + bar_w, bar_x0 + fw), ry + 9 * s),
                    radius=9 * s,
                    fill=bar_c,
                )
                if (
                    resets_on == "rate_up_5star"
                    and ev.is_rate_up is True
                    and ev.pity_used != ev.pulls_used
                ):
                    cost_txt = f"{cost} 抽 (距上金 {ev.pulls_used})"
                    val_font = f_tl_val_compact
                else:
                    cost_txt = f"{cost} 抽"
                    val_font = f_tl_val
                _draw_text(
                    draw,
                    (w - pad - 30 * s, ry),
                    cost_txt,
                    fill=bar_c,
                    font=val_font,
                    anchor="rm",
                )

    # ------------------------------------------------------------------
    # 底部杂志页脚（零本机路径、零用户名、零真实 UID）
    # ------------------------------------------------------------------
    _draw_text(
        draw,
        (pad, h - 38 * s),
        f"SILVER PALACE DOSSIER · {APP_NAME} v{__version__} · 仅供娱乐参考",
        fill=MUTED_TEXT,
        font=f_small,
        anchor="lm",
    )
    _draw_text(
        draw,
        (w - pad, h - 38 * s),
        "PAGE 01 / 01",
        fill=ACCENT_BLUE,
        font=f_small_b,
        anchor="rm",
    )

    final_h = h // s
    final_image = canvas.convert("RGB").resize((OUTPUT_WIDTH, final_h), Image.Resampling.LANCZOS)

    return DossierRenderResult(
        image=final_image,
        width=final_image.width,
        height=final_image.height,
        uid_hidden=hide_uid,
        suggested_filename=suggest_dossier_filename(account, hide_uid=hide_uid),
    )
