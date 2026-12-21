"""启动前全局 DPI 缩放配置读写与 QT_SCALE_FACTOR 统一注入（P2-UI-03）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from silver_palace.paths import AppPaths, reject_unsafe_path

SUPPORTED_SCALE_FACTORS: Final[tuple[float, ...]] = (0.75, 1.0, 1.25, 1.5, 1.75, 2.0)
DEFAULT_SCALE_FACTOR: Final[float] = 1.0
ThemeMode = Literal["dark", "light"]
DEFAULT_THEME_MODE: Final[ThemeMode] = "dark"
BOOTSTRAP_FILENAME: Final[str] = "ui_bootstrap.json"


@dataclass(frozen=True, slots=True)
class UiBootstrapSettings:
    """在构造 QApplication 前读取的轻量启动配置。"""

    scale_factor: float = DEFAULT_SCALE_FACTOR
    theme: ThemeMode = DEFAULT_THEME_MODE


def normalize_scale_factor(value: float) -> float:
    """将任意缩放数值规范化为受支持的最接近合法档位（75%..200%）。"""
    best = min(SUPPORTED_SCALE_FACTORS, key=lambda candidate: abs(candidate - value))
    return best


def scale_factor_to_label(factor: float) -> str:
    """格式化缩放系数为百分比文案（如 1.25 -> '125%'）。"""
    return f"{round(normalize_scale_factor(factor) * 100)}%"


def get_bootstrap_file(paths: AppPaths) -> Path:
    """返回轻量启动配置文件路径（独立于 SQLite，确保启动前零延迟读取）。"""
    return reject_unsafe_path(paths.data_dir / BOOTSTRAP_FILENAME, allow_missing=True).resolve()


def load_bootstrap_settings(paths: AppPaths) -> UiBootstrapSettings:
    """读取用户已保存的全局缩放与主题配置；缺失或损坏时安全回退默认值。"""
    cfg_file = get_bootstrap_file(paths)
    if not cfg_file.is_file():
        return UiBootstrapSettings()
    try:
        raw: Any = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return UiBootstrapSettings()

    if not isinstance(raw, dict):
        return UiBootstrapSettings()

    raw_scale = raw.get("scale_factor", DEFAULT_SCALE_FACTOR)
    try:
        scale_val = normalize_scale_factor(float(raw_scale))
    except (TypeError, ValueError):
        scale_val = DEFAULT_SCALE_FACTOR

    raw_theme = str(raw.get("theme", DEFAULT_THEME_MODE)).strip().lower()
    theme_val: ThemeMode = "light" if raw_theme == "light" else "dark"
    return UiBootstrapSettings(scale_factor=scale_val, theme=theme_val)


def save_bootstrap_settings(
    paths: AppPaths,
    *,
    scale_factor: float | None = None,
    theme: ThemeMode | None = None,
) -> UiBootstrapSettings:
    """持久化启动前缩放系数与主题模式（原子写入，避免损坏配置文件）。"""
    current = load_bootstrap_settings(paths)
    updated = UiBootstrapSettings(
        scale_factor=(
            normalize_scale_factor(scale_factor)
            if scale_factor is not None
            else current.scale_factor
        ),
        theme=theme if theme is not None else current.theme,
    )
    cfg_file = get_bootstrap_file(paths)
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = reject_unsafe_path(cfg_file.with_suffix(".json.tmp"), allow_missing=True).resolve()
    tmp_file.write_text(
        json.dumps(
            {"scale_factor": updated.scale_factor, "theme": updated.theme},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_file, cfg_file)
    return updated


def apply_startup_scaling(paths: AppPaths, *, force_env: bool = False) -> UiBootstrapSettings:
    """在构造 QApplication 之前统一设置 QT_SCALE_FACTOR 环境变量（P2-UI-03）。

    若调用方已在外部显式设置了 QT_SCALE_FACTOR 且 force_env=False，则尊重外部值
    （便于多 DPI 自动化测试与高级用户命令行覆盖）。
    """
    settings = load_bootstrap_settings(paths)
    if force_env or "QT_SCALE_FACTOR" not in os.environ:
        if settings.scale_factor != 1.0:
            os.environ["QT_SCALE_FACTOR"] = f"{settings.scale_factor:.2f}".rstrip("0").rstrip(".")
        else:
            os.environ["QT_SCALE_FACTOR"] = "1"
    return settings
