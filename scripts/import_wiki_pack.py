"""社区静态数据包校验与打包脚本：自动计算 content_hash 并生成符合白名单规范的 .zip。"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

from silver_palace.config_loader import (
    ALLOWED_COMMUNITY_JSON_FILES,
    compute_config_content_hash,
    load_config_bundle,
)
from silver_palace.paths import AppPaths
from silver_palace.sharing.item_icons import is_safe_icon_filename, validate_icon_image


def refresh_content_hashes(configs_dir: Path, *, include_api_profile: bool = False) -> list[Path]:
    """重新计算并写回目录下静态 JSON 配置的 content_hash（不要求人工手填）。"""
    targets = set(ALLOWED_COMMUNITY_JSON_FILES)
    if include_api_profile:
        targets.add("api_profile.json")

    updated: list[Path] = []
    for filename in sorted(targets):
        file_path = configs_dir / filename
        if not file_path.is_file():
            continue
        payload = json.loads(file_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"{file_path} 根元素必须为 JSON 对象。")
        payload["content_hash"] = compute_config_content_hash(payload)
        file_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        updated.append(file_path)
    return updated


def build_community_zip(
    *,
    source_configs_dir: Path,
    source_icons_dir: Path | None,
    output_zip: Path,
    paths: AppPaths,
) -> Path:
    """校验静态数据并打包为符合安全白名单的社区 .zip 更新包。"""
    refresh_content_hashes(source_configs_dir, include_api_profile=False)

    # 校验合并后配置与交叉引用
    load_config_bundle(
        paths,
        override_configs_dir=source_configs_dir,
        override_icons_dir=source_icons_dir,
        verify_content_hash=True,
    )

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for filename in sorted(ALLOWED_COMMUNITY_JSON_FILES):
            src = source_configs_dir / filename
            if src.is_file():
                data = json.loads(src.read_text(encoding="utf-8"))
                if data.get("data_status") == "verified":
                    raise ValueError(
                        f"社区打包脚本禁止导出 data_status='verified' 的配置：{filename}"
                    )
                zf.write(src, arcname=f"configs/{filename}")

        if source_icons_dir is not None and source_icons_dir.is_dir():
            for icon_file in sorted(source_icons_dir.iterdir()):
                if icon_file.is_file() and is_safe_icon_filename(icon_file.name):
                    validate_icon_image(icon_file, expected_extension=icon_file.suffix.lower())
                    zf.write(icon_file, arcname=f"icons/{icon_file.name}")

    return output_zip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="刷新配置 content_hash 或生成白名单社区数据包")
    parser.add_argument(
        "--refresh-repo-hashes",
        action="store_true",
        help="刷新仓库 configs/ 下全部 JSON（含 api_profile.json）的 content_hash。",
    )
    parser.add_argument("--configs-dir", type=Path, help="待打包的静态 JSON 目录")
    parser.add_argument("--icons-dir", type=Path, default=None, help="可选的图标目录")
    parser.add_argument("--output", type=Path, help="输出社区 .zip 文件路径")
    args = parser.parse_args(argv)

    paths = AppPaths.create()
    if args.refresh_repo_hashes:
        updated = refresh_content_hashes(paths.bundled_configs_dir, include_api_profile=True)
        for p in updated:
            print(f"已更新哈希：{p.name}")
        return 0

    if not args.configs_dir or not args.output:
        parser.error(
            "打包社区 zip 时必须指定 --configs-dir 与 --output，或使用 --refresh-repo-hashes。"
        )

    built = build_community_zip(
        source_configs_dir=args.configs_dir,
        source_icons_dir=args.icons_dir,
        output_zip=args.output,
        paths=paths,
    )
    print(f"社区数据包生成完成：{built}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
