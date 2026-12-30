"""图标安全加载注册表：防大图解压炸弹（MAX_IMAGE_PIXELS + 宽高上限）与缺失占位图优雅降级。"""

from __future__ import annotations

import io
import threading
import warnings
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, UnidentifiedImageError

from silver_palace.paths import (
    AppPaths,
    PathSecurityError,
    ensure_within_root,
    has_windows_reserved_device_name,
    reject_unsafe_path,
)

MAX_ICON_FILE_BYTES: Final[int] = 4 * 1024 * 1024
MAX_ICON_PIXELS: Final[int] = 4_000_000
MAX_ICON_WIDTH: Final[int] = 2048
MAX_ICON_HEIGHT: Final[int] = 2048
ALLOWED_ICON_EXTENSIONS: Final[frozenset[str]] = frozenset({".png", ".webp"})
ALLOWED_ICON_FORMATS: Final[frozenset[str]] = frozenset({"PNG", "WEBP"})

_PILLOW_LIMIT_LOCK = threading.Lock()


class IconSecurityError(ValueError):
    """当图标触发大图炸弹、非法格式、路径穿越或损坏校验时抛出。"""


def is_safe_icon_filename(icon_id: str) -> bool:
    """校验 icon_id 必须为单段合法文件名，禁止路径分隔符、目录穿越与 Windows 保留设备名。"""
    if not icon_id or len(icon_id) > 128 or "\x00" in icon_id:
        return False
    if icon_id != icon_id.strip() or icon_id.endswith((" ", ".")):
        return False
    if any(ord(ch) < 32 or ch in '<>:"|?*' for ch in icon_id):
        return False
    if "/" in icon_id or "\\" in icon_id or ".." in icon_id or ":" in icon_id:
        return False
    if has_windows_reserved_device_name(icon_id):
        return False
    ext = Path(icon_id).suffix.lower()
    return ext in ALLOWED_ICON_EXTENSIONS and Path(icon_id).name == icon_id


def _read_bounded_icon_bytes(source: Path | bytes) -> bytes:
    """流式有界读取图标字节（先检查大小上限再读入内存，杜绝超大文件 OOM）。"""
    if isinstance(source, bytes):
        if len(source) > MAX_ICON_FILE_BYTES:
            raise IconSecurityError(
                f"图标体积超出安全上限（{len(source)} > {MAX_ICON_FILE_BYTES} 字节）。"
            )
        return source

    try:
        safe_path = reject_unsafe_path(source, allow_missing=False).resolve()
    except PathSecurityError as exc:
        raise IconSecurityError(f"图标路径安全校验失败：{exc}") from exc

    try:
        with safe_path.open("rb") as fh:
            data = fh.read(MAX_ICON_FILE_BYTES + 1)
    except OSError as exc:
        raise IconSecurityError(f"无法读取图标文件：{exc}") from exc

    if len(data) > MAX_ICON_FILE_BYTES:
        raise IconSecurityError(f"图标文件体积超出安全上限（> {MAX_ICON_FILE_BYTES} 字节）。")
    return data


def load_validated_rgba_image(
    source: Path | bytes,
    *,
    expected_extension: str | None = None,
) -> tuple[Image.Image, int, int, str]:
    """单次读取、校验并安全解码 RGBA 图像（防解压炸弹、无双次解码与 TOCTOU）。"""
    ext_expected = expected_extension.lower() if expected_extension else None
    if ext_expected is not None and ext_expected not in ALLOWED_ICON_EXTENSIONS:
        raise IconSecurityError(f"不支持的图标扩展名：{expected_extension}")

    raw_bytes = _read_bounded_icon_bytes(source)

    with _PILLOW_LIMIT_LOCK:
        previous_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = MAX_ICON_PIXELS
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                try:
                    with Image.open(io.BytesIO(raw_bytes)) as img:
                        fmt = (img.format or "").upper()
                        if fmt not in ALLOWED_ICON_FORMATS:
                            raise IconSecurityError(
                                f"图标实际格式不被允许：{fmt or 'UNKNOWN'}（仅允许 PNG/WEBP）"
                            )
                        if ext_expected == ".png" and fmt != "PNG":
                            raise IconSecurityError(f"图标扩展名 .png 与实际格式 {fmt} 不匹配。")
                        if ext_expected == ".webp" and fmt != "WEBP":
                            raise IconSecurityError(f"图标扩展名 .webp 与实际格式 {fmt} 不匹配。")

                        width, height = img.size
                        if width <= 0 or height <= 0:
                            raise IconSecurityError(f"图标尺寸非法：{width}x{height}")
                        if width > MAX_ICON_WIDTH or height > MAX_ICON_HEIGHT:
                            raise IconSecurityError(
                                f"图标宽高超出安全上限（{width}x{height} > "
                                f"{MAX_ICON_WIDTH}x{MAX_ICON_HEIGHT}）。"
                            )
                        if width * height > MAX_ICON_PIXELS:
                            raise IconSecurityError(
                                f"图标总像素超出安全上限（{width * height} > {MAX_ICON_PIXELS}）。"
                            )

                        # 单次完整解码并转为独立 RGBA 图像
                        rgba = img.convert("RGBA")
                        return rgba, width, height, fmt
                except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                    raise IconSecurityError(
                        f"已拦截疑似大图解压炸弹（超出像素上限 {MAX_ICON_PIXELS}）。"
                    ) from exc
                except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
                    if isinstance(exc, IconSecurityError):
                        raise
                    raise IconSecurityError(f"图标文件损坏或无法安全解码：{exc}") from exc
        finally:
            Image.MAX_IMAGE_PIXELS = previous_limit


def validate_icon_image(
    source: Path | bytes,
    *,
    expected_extension: str | None = None,
) -> tuple[int, int, str]:
    """校验外部图标文件合法性，防止解压炸弹（体积、像素总数、宽高上限、伪造格式与畸形数据）。

    返回 `(width, height, format_name)`。
    """
    rgba, width, height, fmt = load_validated_rgba_image(
        source,
        expected_extension=expected_extension,
    )
    rgba.close()
    return width, height, fmt


def generate_placeholder_icon(
    label: str = "?",
    *,
    rarity: int = 4,
    size: int = 128,
) -> Image.Image:
    """生成维多利亚银金风格内置占位图（图标缺失或校验降级时使用）。"""
    palette: dict[int, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
        5: ((28, 24, 18), (212, 175, 55)),  # 黄铜金
        4: ((26, 20, 36), (168, 128, 224)),  # 雾紫
        3: ((21, 27, 38), (148, 163, 184)),  # 锻银
    }
    bg_color, accent_color = palette.get(rarity, ((21, 27, 38), (203, 213, 225)))
    safe_size = max(32, min(size, 512))
    img = Image.new("RGBA", (safe_size, safe_size), (*bg_color, 255))
    draw = ImageDraw.Draw(img)

    margin = max(4, safe_size // 16)
    draw.rounded_rectangle(
        (margin, margin, safe_size - margin, safe_size - margin),
        radius=max(6, safe_size // 8),
        outline=(*accent_color, 255),
        width=max(2, safe_size // 32),
    )

    # 居中维多利亚四角星纹饰
    cx = safe_size // 2
    cy = safe_size // 2
    outer_r = safe_size // 4
    inner_r = max(4, outer_r // 3)
    star_points = [
        (cx, cy - outer_r),
        (cx + inner_r, cy - inner_r),
        (cx + outer_r, cy),
        (cx + inner_r, cy + inner_r),
        (cx, cy + outer_r),
        (cx - inner_r, cy + inner_r),
        (cx - outer_r, cy),
        (cx - inner_r, cy - inner_r),
    ]
    draw.polygon(star_points, fill=(*accent_color, 220))
    _ = label  # 保留签名以便 Gate 3 渲染字体叠层
    return img


class IconRegistry:
    """统一图标查找器：优先加载经白名单校验的社区覆盖图标，其次内置图标，缺失降级占位图。"""

    def __init__(self, paths: AppPaths) -> None:
        self._paths = paths

    def resolve_icon_path(self, icon_id: str | None) -> Path | None:
        """解析图标的磁盘安全路径；若不存在或路径非法则返回 None。"""
        if not icon_id or not is_safe_icon_filename(icon_id):
            return None

        for base_dir in (self._paths.override_icons_dir, self._paths.bundled_icons_dir):
            if not base_dir.exists():
                continue
            try:
                candidate = ensure_within_root(base_dir, icon_id)
            except PathSecurityError:
                continue
            if candidate.is_file():
                return candidate
        return None

    def load_icon(
        self,
        icon_id: str | None,
        *,
        label: str = "?",
        rarity: int = 4,
        size: int = 128,
    ) -> tuple[Image.Image, bool]:
        """安全加载图标并返回 `(image, used_placeholder)`。

        单次读取内存字节后再执行防大图炸弹校验与 RGBA 解码（消除 TOCTOU 窗口）；
        任何读取失败或安全校验不通过都会优雅降级为内置占位图，绝不崩溃。
        """
        safe_size = max(16, min(size, 512))
        icon_path = self.resolve_icon_path(icon_id)
        if icon_path is None:
            return generate_placeholder_icon(label, rarity=rarity, size=safe_size), True

        try:
            rgba, _, _, _ = load_validated_rgba_image(
                icon_path,
                expected_extension=icon_path.suffix.lower(),
            )
            if rgba.size != (safe_size, safe_size):
                resized = rgba.resize((safe_size, safe_size), Image.Resampling.LANCZOS)
                rgba.close()
                rgba = resized
            return rgba, False
        except (
            IconSecurityError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
            OSError,
            ValueError,
        ):
            return generate_placeholder_icon(label, rarity=rarity, size=safe_size), True
