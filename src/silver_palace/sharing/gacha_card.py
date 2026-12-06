"""2x 超采样维多利亚雾都银金破幕侦探卷宗分享长图渲染器（默认隐藏 UID + 剥离元数据）。"""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageFont, PngImagePlugin

from silver_palace import APP_NAME
from silver_palace.config_loader import ConfigBundle
from silver_palace.gacha.luck_engine import LuckReport
from silver_palace.gacha.stats import AccountGachaSummary, GoldPullEvent
from silver_palace.models.schema import ALL_POOL_TYPES, Account
from silver_palace.paths import AppPaths, reject_unsafe_path
from silver_palace.sharing.item_icons import IconRegistry

OUTPUT_WIDTH: Final[int] = 1080
RENDER_SCALE: Final[int] = 2
MAX_OUTPUT_HEIGHT: Final[int] = 4800
MAX_ROSTER_ITEMS: Final[int] = 24
MAX_TIMELINE_EVENTS: Final[int] = 15

# 《白银之城》液态白银 × 雾都午夜蓝 × 绯红火漆配色
BG_COLOR: Final[tuple[int, int, int]] = (11, 17, 28)  # #0B111C 雾都午夜蓝
CARD_BG: Final[tuple[int, int, int]] = (18, 28, 45)  # #121C2D 液银深蓝卡片
CARD_BORDER: Final[tuple[int, int, int]] = (38, 59, 87)  # #263B57 霜银蓝描边
GOLD_COLOR: Final[tuple[int, int, int]] = (116, 182, 232)  # #74B6E8 液态银蓝主高光
SILVER_TEXT: Final[tuple[int, int, int]] = (234, 241, 248)  # #EAF1F8 月光银白主文字
MUTED_TEXT: Final[tuple[int, int, int]] = (139, 162, 190)  # #8BA2BE 霜银次文字
CRIMSON_COLOR: Final[tuple[int, int, int]] = (217, 83, 103)  # #D95367 绯红火漆印章
EMERALD_COLOR: Final[tuple[int, int, int]] = (76, 201, 164)  # #4CC9A4 翡翠早金
PURPLE_COLOR: Final[tuple[int, int, int]] = (169, 146, 235)  # #A992EB 雾紫四星
TRACK_BG: Final[tuple[int, int, int]] = (27, 41, 64)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont


@dataclass(frozen=True, slots=True)
class DossierRenderResult:
    """破幕卷宗长图渲染结果。"""

    image: Image.Image
    width: int
    height: int
    uid_hidden: bool
    suggested_filename: str


def _discover_font_candidates(*, bold: bool) -> list[Path]:
    """按平台构建中文字体多级回退链（零硬编码盘符路径）。"""
    candidates: list[Path] = []
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if windir:
        fonts_dir = Path(windir) / "Fonts"
        names = (
            ["msyhbd.ttc", "msyh.ttc", "simhei.ttf", "simsun.ttc"]
            if bold
            else ["msyh.ttc", "simhei.ttf", "simsun.ttc", "msyhbd.ttc"]
        )
        candidates.extend(fonts_dir / n for n in names)

    # Linux / macOS 常见中文字体回退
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


def load_cjk_font(size: int, *, bold: bool = False) -> FontType:
    """加载支持中文的 TrueType/TTC 字体，若系统缺失则优雅降级为 Pillow 默认字体。"""
    for candidate in _discover_font_candidates(bold=bold):
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: FontType) -> float:
    bbox = draw.textbbox((0, 0), text, font=font)
    return float(bbox[2] - bbox[0])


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

    # 重建纯净像素副本，确保不携带任何旧 image.info / icc / exif
    rgb_img = image.convert("RGB")
    clean_copy = Image.new("RGB", rgb_img.size)
    clean_copy.paste(rgb_img)

    empty_pnginfo = PngImagePlugin.PngInfo()
    clean_copy.save(
        safe_out,
        format="PNG",
        pnginfo=empty_pnginfo,
        optimize=True,
    )
    return safe_out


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
    """原生 Pillow 矢量绘制四维欧气雷达图（独立透明层 alpha 合成 + 四向防重叠对齐）。"""
    dim_order = ("u_gold", "u_up", "u_pity", "u_4star")
    angles = (-math.pi / 2.0, 0.0, math.pi / 2.0, math.pi)

    # 3 层同心参考网格
    for ring_ratio in (0.33, 0.66, 1.0):
        r = radius * ring_ratio
        pts = [(cx + r * math.cos(a), cy + r * math.sin(a)) for a in angles]
        draw.polygon(pts, outline=CARD_BORDER, width=2 * scale)

    # 十字坐标轴
    for a in angles:
        draw.line(
            [(cx, cy), (cx + radius * math.cos(a), cy + radius * math.sin(a))],
            fill=CARD_BORDER,
            width=scale,
        )

    # 数据多边形：在透明覆盖层上绘制半透明黄铜金填充再 alpha_composite，确保底网格透出清晰
    data_pts: list[tuple[float, float]] = []
    for key, a in zip(dim_order, angles, strict=True):
        dim = report.dimensions[key]
        val = 50.0 if dim.score is None else max(8.0, min(100.0, dim.score))
        r = radius * (val / 100.0)
        data_pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))

    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay, "RGBA")
    ov_draw.polygon(data_pts, fill=(*GOLD_COLOR, 72), outline=(*GOLD_COLOR, 255), width=3 * scale)
    canvas.alpha_composite(overlay)

    for px, py in data_pts:
        dot_r = 5 * scale
        draw.ellipse((px - dot_r, py - dot_r, px + dot_r, py + dot_r), fill=GOLD_COLOR)

    # 四个方向分别精确对齐（上/下居中，左顶右对齐，右顶左对齐，绝不与多边形重叠）
    gap = 16 * scale
    for key, a in zip(dim_order, angles, strict=True):
        dim = report.dimensions[key]
        val_txt = f"{dim.score:.1f}" if dim.score is not None else "重分配"
        caption = f"{dim.label} {val_txt}"
        bbox = draw.textbbox((0, 0), caption, font=font_label)
        tw = float(bbox[2] - bbox[0])
        th = float(bbox[3] - bbox[1])

        if abs(a + math.pi / 2.0) < 0.01:  # 顶
            lx = cx - tw / 2.0
            ly = cy - radius - gap - th
        elif abs(a - math.pi / 2.0) < 0.01:  # 底
            lx = cx - tw / 2.0
            ly = cy + radius + gap
        elif abs(a) < 0.01:  # 右
            lx = cx + radius + gap
            ly = cy - th / 2.0
        else:  # 左
            lx = cx - radius - gap - tw
            ly = cy - th / 2.0

        draw.text(
            (lx, ly),
            caption,
            fill=SILVER_TEXT if dim.active else MUTED_TEXT,
            font=font_label,
        )


def _collect_roster_5star(
    summary: AccountGachaSummary,
    bundle: ConfigBundle,
) -> list[tuple[str | None, str, int]]:
    """聚合账号全池 5★ 持有清单：返回 `(icon_id, display_name, count)` 降序列表。"""
    counter: Counter[str] = Counter()
    display_map: dict[str, str] = {}
    icon_map: dict[str, str | None] = {}
    item_by_id = bundle.items.by_id()

    for pool_type in ALL_POOL_TYPES:
        for ev in summary.pools[pool_type].gold_events:
            key = ev.item_id or f"raw:{ev.item_name}"
            counter[key] += 1
            if ev.item_id and ev.item_id in item_by_id:
                item_def = item_by_id[ev.item_id]
                display_map[key] = item_def.name
                icon_map[key] = item_def.icon_id
            else:
                display_map[key] = ev.item_name
                icon_map[key] = None

    ranked = sorted(counter.items(), key=lambda kv: (-kv[1], display_map[kv[0]]))
    return [(icon_map[k], display_map[k], cnt) for k, cnt in ranked[:MAX_ROSTER_ITEMS]]


def _collect_recent_golds(
    summary: AccountGachaSummary,
    bundle: ConfigBundle,
) -> list[tuple[str, int, GoldPullEvent]]:
    """收集跨池最新五星出金事件（按时间倒序取前 MAX_TIMELINE_EVENTS 条）。"""
    rows: list[tuple[str, int, GoldPullEvent]] = []
    for pool_type in ALL_POOL_TYPES:
        ps = summary.pools[pool_type]
        hard_pity = bundle.rules.pools[pool_type].hard_pity
        for ev in ps.gold_events:
            rows.append((ps.display_name, hard_pity, ev))
    rows.sort(key=lambda item: (item[2].pulled_at, item[2].pull_index), reverse=True)
    return rows[:MAX_TIMELINE_EVENTS]


def render_gacha_dossier(
    *,
    account: Account,
    summary: AccountGachaSummary,
    luck_report: LuckReport,
    bundle: ConfigBundle,
    paths: AppPaths,
    hide_uid: bool = True,
) -> DossierRenderResult:
    """渲染 1080px 宽（内部 2x 超采样）维多利亚侦探破幕卷宗长图（默认隐藏 UID）。"""
    s = RENDER_SCALE
    w = OUTPUT_WIDTH * s
    pad = 40 * s
    card_gap = 24 * s

    roster = _collect_roster_5star(summary, bundle)
    recent_golds = _collect_recent_golds(summary, bundle)

    # 动态计算各区块高度并严格控制画布高度上限（防止内存峰值过大）
    header_h = 156 * s
    luck_h = 390 * s
    pools_rows = 3  # 5 池以 2 列排布，共 3 行
    pools_h = 68 * s + pools_rows * (112 * s) + 20 * s
    roster_cols = 6
    roster_rows = max(1, math.ceil(len(roster) / roster_cols)) if roster else 1
    roster_h = 74 * s + roster_rows * (148 * s) + 20 * s
    timeline_rows = max(1, len(recent_golds))
    timeline_h = 74 * s + timeline_rows * (50 * s) + 24 * s
    footer_h = 72 * s

    raw_total_h = (
        pad * 2 + header_h + luck_h + pools_h + roster_h + timeline_h + footer_h + card_gap * 5
    )
    h = min(raw_total_h, MAX_OUTPUT_HEIGHT * s)

    canvas = Image.new("RGBA", (w, h), (*BG_COLOR, 255))
    draw = ImageDraw.Draw(canvas, "RGBA")

    # 字体家族（全部按 RENDER_SCALE 缩放）
    f_title = load_cjk_font(38 * s, bold=True)
    f_h2 = load_cjk_font(24 * s, bold=True)
    f_body = load_cjk_font(19 * s, bold=False)
    f_bold = load_cjk_font(20 * s, bold=True)
    f_small = load_cjk_font(15 * s, bold=False)
    f_grade = load_cjk_font(64 * s, bold=True)
    f_score = load_cjk_font(34 * s, bold=True)

    y = pad

    # ------------------------------------------------------------------
    # 1. 顶部卷宗抬头卡
    # ------------------------------------------------------------------
    draw.rounded_rectangle(
        (pad, y, w - pad, y + header_h),
        radius=18 * s,
        fill=(*CARD_BG, 255),
        outline=(*GOLD_COLOR, 160),
        width=2 * s,
    )
    draw.text((pad + 28 * s, y + 22 * s), "白银之城 · 破幕侦探卷宗", fill=GOLD_COLOR, font=f_title)

    # 右上角 preview 规则标识（P0-05：深黄铜预混底色 + 金框金字，确保转 RGB 后清晰可见）
    if bundle.has_preview_data:
        badge_text = "预览规则 · 待核验"
        tb = draw.textbbox((0, 0), badge_text, font=f_small)
        text_w = float(tb[2] - tb[0])
        text_h = float(tb[3] - tb[1])
        bw = int(text_w) + 28 * s
        bh = 34 * s
        bx2 = w - pad - 24 * s
        bx1 = bx2 - bw
        by1 = y + 26 * s
        by2 = by1 + bh
        draw.rounded_rectangle(
            (bx1, by1, bx2, by2),
            radius=10 * s,
            fill=(20, 35, 56, 255),
            outline=(*GOLD_COLOR, 255),
            width=2 * s,
        )
        draw.text(
            (bx1 + (bw - text_w) / 2.0 - tb[0], by1 + (bh - text_h) / 2.0 - tb[1]),
            badge_text,
            fill=GOLD_COLOR,
            font=f_small,
        )

    # 昵称与隐私受控 UID 展示
    uid_display = "UID: ********（已隐藏）" if hide_uid else f"UID: {account.uid}"
    safe_nick = truncate_text_to_width(draw, account.nickname, f_body, 360 * s)
    meta_line = f"侦探：{safe_nick}   |   {uid_display}   |   区服：{account.region.upper()}"
    draw.text((pad + 28 * s, y + 82 * s), meta_line, fill=SILVER_TEXT, font=f_body)

    kpi_line = (
        f"累计破幕 {summary.total_pulls} 抽   ·   "
        f"5★ 共 {summary.total_5star} 份   ·   "
        f"4★ 共 {summary.total_4star} 份   ·   "
        f"折合 {summary.estimated_currency_spent:,} {summary.currency_name}"
    )
    draw.text((pad + 28 * s, y + 114 * s), kpi_line, fill=MUTED_TEXT, font=f_small)
    y += header_h + card_gap

    # ------------------------------------------------------------------
    # 2. 血统认证与四维雷达图 Bento 卡
    # ------------------------------------------------------------------
    draw.rounded_rectangle(
        (pad, y, w - pad, y + luck_h),
        radius=18 * s,
        fill=(*CARD_BG, 255),
        outline=(*CARD_BORDER, 255),
        width=2 * s,
    )
    draw.text((pad + 28 * s, y + 20 * s), "欧非血统档案", fill=SILVER_TEXT, font=f_h2)

    # 评级徽章方框
    badge_box = (pad + 28 * s, y + 66 * s, pad + 188 * s, y + 216 * s)
    grade_color = (
        GOLD_COLOR
        if luck_report.grade in ("EX", "S")
        else (EMERALD_COLOR if luck_report.grade == "A" else SILVER_TEXT)
    )
    if luck_report.grade == "D":
        grade_color = CRIMSON_COLOR
    draw.rounded_rectangle(
        badge_box,
        radius=16 * s,
        fill=(*BG_COLOR, 255),
        outline=(*grade_color, 255),
        width=3 * s,
    )
    gb = draw.textbbox((0, 0), luck_report.grade, font=f_grade)
    gw = float(gb[2] - gb[0])
    gh = float(gb[3] - gb[1])
    draw.text(
        (pad + 108 * s - gw / 2.0 - gb[0], y + 141 * s - gh / 2.0 - gb[1]),
        luck_report.grade,
        fill=grade_color,
        font=f_grade,
    )

    info_x = pad + 214 * s
    draw.text(
        (info_x, y + 72 * s),
        f"{luck_report.composite_score:.2f} 分",
        fill=GOLD_COLOR,
        font=f_score,
    )
    draw.text(
        (info_x, y + 122 * s),
        truncate_text_to_width(draw, luck_report.title, f_bold, 340 * s),
        fill=SILVER_TEXT,
        font=f_bold,
    )
    if luck_report.is_small_sample and luck_report.sample_notice:
        draw.text(
            (info_x, y + 158 * s), luck_report.sample_notice, fill=CRIMSON_COLOR, font=f_small
        )
    else:
        draw.text(
            (info_x, y + 158 * s),
            f"蒙特卡洛 {luck_report.simulations:,} 次模拟 · 固定种子复现",
            fill=MUTED_TEXT,
            font=f_small,
        )

    # 高光与扎心摘要
    hl_text = luck_report.highlights[0] if luck_report.highlights else "暂无高光记录"
    ll_text = luck_report.lowlights[0] if luck_report.lowlights else "抽卡状态平稳"
    draw.text(
        (pad + 28 * s, y + 236 * s),
        truncate_text_to_width(draw, f"★ {hl_text}", f_small, 520 * s),
        fill=EMERALD_COLOR,
        font=f_small,
    )
    draw.text(
        (pad + 28 * s, y + 266 * s),
        truncate_text_to_width(draw, f"• {ll_text}", f_small, 520 * s),
        fill=MUTED_TEXT,
        font=f_small,
    )
    draw.text(
        (pad + 28 * s, y + 306 * s),
        f"算法 v{luck_report.algorithm_version} | Seed {luck_report.seed_used}",
        fill=MUTED_TEXT,
        font=f_small,
    )
    draw.text(
        (pad + 28 * s, y + 334 * s),
        truncate_text_to_width(draw, luck_report.disclaimer, f_small, 520 * s),
        fill=MUTED_TEXT,
        font=f_small,
    )

    # 右侧四维雷达图（预留充足左右标签安全边距）
    _draw_radar_chart(
        canvas,
        draw,
        cx=w - pad - 235 * s,
        cy=y + 198 * s,
        radius=94 * s,
        report=luck_report,
        font_label=f_small,
        scale=s,
    )
    y += luck_h + card_gap

    # ------------------------------------------------------------------
    # 3. 五大卡池摘要网格
    # ------------------------------------------------------------------
    draw.rounded_rectangle(
        (pad, y, w - pad, y + pools_h),
        radius=18 * s,
        fill=(*CARD_BG, 255),
        outline=(*CARD_BORDER, 255),
        width=2 * s,
    )
    draw.text((pad + 28 * s, y + 18 * s), "五大卡池保底进度", fill=SILVER_TEXT, font=f_h2)

    grid_x0 = pad + 24 * s
    grid_y0 = y + 62 * s
    col_gap = 18 * s
    cell_w = (w - 2 * pad - 48 * s - col_gap) // 2
    cell_h = 98 * s

    for idx, pool_type in enumerate(ALL_POOL_TYPES):
        ps = summary.pools[pool_type]
        col = idx % 2
        row = idx // 2
        cx1 = grid_x0 + col * (cell_w + col_gap)
        cy1 = grid_y0 + row * (cell_h + 14 * s)
        cx2 = cx1 + cell_w
        cy2 = cy1 + cell_h

        draw.rounded_rectangle(
            (cx1, cy1, cx2, cy2),
            radius=12 * s,
            fill=(*BG_COLOR, 255),
            outline=(*CARD_BORDER, 255),
            width=s,
        )
        avg_txt = f"均抽 {ps.avg_pulls_per_5star:.1f}" if ps.avg_pulls_per_5star else "暂无五星"
        draw.text((cx1 + 16 * s, cy1 + 12 * s), ps.display_name, fill=GOLD_COLOR, font=f_bold)
        stat_str = f"共 {ps.total_pulls} 抽 · 5★ {ps.count_5star} · {avg_txt}"
        draw.text(
            (cx1 + 16 * s, cy1 + 42 * s),
            truncate_text_to_width(draw, stat_str, f_small, cell_w - 32 * s),
            fill=MUTED_TEXT,
            font=f_small,
        )

        # 保底进度条
        bar_x1 = cx1 + 16 * s
        bar_x2 = cx2 - 92 * s
        bar_y1 = cy1 + 70 * s
        bar_y2 = bar_y1 + 12 * s
        draw.rounded_rectangle((bar_x1, bar_y1, bar_x2, bar_y2), radius=6 * s, fill=TRACK_BG)
        ratio = min(1.0, ps.pity_5star_current / max(1, ps.hard_pity))
        fill_w = int((bar_x2 - bar_x1) * ratio)
        if fill_w > 0:
            bar_color = CRIMSON_COLOR if ratio >= 0.85 else GOLD_COLOR
            draw.rounded_rectangle(
                (bar_x1, bar_y1, bar_x1 + fill_w, bar_y2),
                radius=6 * s,
                fill=bar_color,
            )
        pity_txt = f"{ps.pity_5star_current}/{ps.hard_pity}"
        draw.text((bar_x2 + 12 * s, cy1 + 65 * s), pity_txt, fill=SILVER_TEXT, font=f_small)

    y += pools_h + card_gap

    # ------------------------------------------------------------------
    # 4. 五星头像持有墙（经 IconRegistry 防炸弹加载 + 缺失占位图降级）
    # ------------------------------------------------------------------
    if y + roster_h < h - footer_h:
        draw.rounded_rectangle(
            (pad, y, w - pad, y + roster_h),
            radius=18 * s,
            fill=(*CARD_BG, 255),
            outline=(*CARD_BORDER, 255),
            width=2 * s,
        )
        draw.text((pad + 28 * s, y + 18 * s), "五星破幕持有墙", fill=SILVER_TEXT, font=f_h2)

        if not roster:
            draw.text((pad + 28 * s, y + 78 * s), "暂无五星破幕记录", fill=MUTED_TEXT, font=f_body)
        else:
            registry = IconRegistry(paths)
            icon_size = 96 * s
            slot_w = (w - 2 * pad - 56 * s) // roster_cols
            for idx, (icon_id, name, cnt) in enumerate(roster):
                col = idx % roster_cols
                row = idx // roster_cols
                sx = pad + 28 * s + col * slot_w
                sy = y + 66 * s + row * (148 * s)

                icon_img, _ = registry.load_icon(icon_id, label=name, rarity=5, size=icon_size)
                ix = sx + (slot_w - icon_size) // 2
                canvas.alpha_composite(icon_img, (ix, sy))

                # 持有数量角标
                if cnt > 1:
                    cnt_txt = f"×{cnt}"
                    cw = int(_text_width(draw, cnt_txt, f_small)) + 14 * s
                    draw.rounded_rectangle(
                        (ix + icon_size - cw, sy, ix + icon_size, sy + 26 * s),
                        radius=6 * s,
                        fill=(13, 16, 23, 220),
                        outline=GOLD_COLOR,
                        width=s,
                    )
                    draw.text(
                        (ix + icon_size - cw + 7 * s, sy + 4 * s),
                        cnt_txt,
                        fill=GOLD_COLOR,
                        font=f_small,
                    )

                label = truncate_text_to_width(draw, name, f_small, slot_w - 12 * s)
                lw = _text_width(draw, label, f_small)
                draw.text(
                    (sx + (slot_w - lw) / 2.0, sy + icon_size + 10 * s),
                    label,
                    fill=SILVER_TEXT,
                    font=f_small,
                )

        y += roster_h + card_gap

    # ------------------------------------------------------------------
    # 5. 近期出金时间线
    # ------------------------------------------------------------------
    if y + timeline_h < h - footer_h:
        draw.rounded_rectangle(
            (pad, y, w - pad, y + timeline_h),
            radius=18 * s,
            fill=(*CARD_BG, 255),
            outline=(*CARD_BORDER, 255),
            width=2 * s,
        )
        draw.text((pad + 28 * s, y + 18 * s), "近期出金时间线", fill=SILVER_TEXT, font=f_h2)

        if not recent_golds:
            draw.text(
                (pad + 28 * s, y + 72 * s), "暂无五星出金时间线记录", fill=MUTED_TEXT, font=f_body
            )
        else:
            bar_start_x = pad + 350 * s
            bar_max_w = w - pad - 120 * s - bar_start_x
            for idx, (pool_name, hard_pity, ev) in enumerate(recent_golds):
                ry = y + 66 * s + idx * (50 * s)
                item_label = truncate_text_to_width(
                    draw, f"[{pool_name}] {ev.item_name}", f_small, 310 * s
                )
                draw.text((pad + 28 * s, ry + 6 * s), item_label, fill=SILVER_TEXT, font=f_small)

                ratio = min(1.0, max(0.04, ev.pulls_used / max(1, hard_pity)))
                if ev.pulls_used <= int(0.35 * hard_pity):
                    bar_c = EMERALD_COLOR
                elif ev.pulls_used >= int(0.85 * hard_pity):
                    bar_c = CRIMSON_COLOR
                else:
                    bar_c = GOLD_COLOR

                draw.rounded_rectangle(
                    (bar_start_x, ry + 8 * s, bar_start_x + bar_max_w, ry + 28 * s),
                    radius=8 * s,
                    fill=TRACK_BG,
                )
                draw.rounded_rectangle(
                    (bar_start_x, ry + 8 * s, bar_start_x + int(bar_max_w * ratio), ry + 28 * s),
                    radius=8 * s,
                    fill=bar_c,
                )
                draw.text(
                    (bar_start_x + bar_max_w + 16 * s, ry + 6 * s),
                    f"{ev.pulls_used} 抽",
                    fill=bar_c,
                    font=f_small,
                )

        y += timeline_h + card_gap

    # 底部水印（不包含任何本机路径、用户名或真实 UID）
    footer_text = f"Generated Offline by {APP_NAME} · 纯本地离线统计卷宗"
    fw = _text_width(draw, footer_text, f_small)
    draw.text(((w - fw) / 2.0, h - footer_h + 18 * s), footer_text, fill=MUTED_TEXT, font=f_small)

    # 2x 超采样降采样至目标 1080px 宽，极致抗锯齿
    final_h = h // s
    final_image = canvas.convert("RGB").resize((OUTPUT_WIDTH, final_h), Image.Resampling.LANCZOS)

    return DossierRenderResult(
        image=final_image,
        width=final_image.width,
        height=final_image.height,
        uid_hidden=hide_uid,
        suggested_filename=suggest_dossier_filename(account, hide_uid=hide_uid),
    )
