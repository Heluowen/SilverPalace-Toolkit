"""Gate 1 安全与配置测试：Schema 交叉引用、社区 zip 6 层防御、Pillow 防炸弹、DACL 与路径安全。"""

from __future__ import annotations

import io
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from scripts.import_wiki_pack import build_community_zip

from silver_palace import config_loader
from silver_palace.config_loader import (
    CommunityPackSecurityError,
    ConfigValidationError,
    compute_config_content_hash,
    import_community_pack,
    load_config_bundle,
)
from silver_palace.paths import (
    AppPaths,
    PathSecurityError,
    ensure_user_dirs,
    ensure_within_root,
    is_unc_path,
    protect_directory_dacl,
    reject_unsafe_path,
    verify_directory_dacl,
)
from silver_palace.sharing.item_icons import (
    IconRegistry,
    IconSecurityError,
    validate_icon_image,
)


def _make_png_bytes(
    width: int = 64,
    height: int = 64,
    color: tuple[int, int, int] = (212, 175, 55),
) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_test_paths(tmp_path: Path) -> AppPaths:
    repo_root = Path(__file__).resolve().parents[1]
    return AppPaths.create(project_root=repo_root, data_dir=tmp_path / "user_data")


def _load_repo_json(name: str) -> dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[1]
    data: dict[str, Any] = json.loads((repo_root / "configs" / name).read_text(encoding="utf-8"))
    return data


def _write_json_with_hash(path: Path, payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload["content_hash"] = compute_config_content_hash(payload)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 配置 Schema、数学合法性与跨文件交叉引用校验（P0-05 / P1-GC-01 / P2-SEC-01）
# ---------------------------------------------------------------------------


def test_default_config_bundle_loads_and_flags_preview(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)
    bundle = load_config_bundle(paths, verify_content_hash=True)

    assert bundle.has_preview_data is True
    assert bundle.api_profile.enabled is True
    assert bundle.api_profile.require_https is True
    assert "pd-release-cn-gacha.happyelement.com.cn" in bundle.api_profile.allowed_hosts
    assert len(bundle.rules.pools) == 5
    assert bundle.rules.currency.per_pull == 360
    assert bundle.rules.pools["limited_drama"].hard_pity == 100
    assert bundle.rules.pools["limited_drama"].base_rate_5star == pytest.approx(0.008)
    assert bundle.rules.pools["limited_drama"].base_rate_4star == pytest.approx(0.06)
    assert bundle.rules.pools["limited_drama"].base_rate_3star == pytest.approx(0.932)
    assert bundle.rules.pools["limited_drama"].comprehensive_rate_5star == pytest.approx(0.018)
    assert bundle.rules.pools["limited_drama"].comprehensive_rate_4star == pytest.approx(0.13)
    assert bundle.rules.pools["limited_drama"].pity_4star_up == 20
    assert bundle.rules.pools["limited_monologue"].hard_pity == 80
    assert bundle.rules.pools["standard_drama"].hard_pity == 80
    assert bundle.rules.pools["standard_monologue"].hard_pity == 80
    assert bundle.rules.pools["debut_drama"].max_pulls == 50
    assert bundle.rules_hash.startswith("sha256:")
    # 内置全部 13 位真实角色 + 40 张动机卡图标已打包，校验零缺图告警
    assert len(bundle.items.items) >= 53
    assert bundle.warnings == ()

    # 应用专属液银火漆图标就位
    assert (paths.bundled_icons_dir / "app_icon.png").is_file()
    assert (paths.bundled_assets_dir / "app_icon.ico").is_file()

    registry = IconRegistry(paths)
    real_img, used_placeholder = registry.load_icon(
        "char_cynthia_ii.webp", label="馨西亚二世", rarity=5
    )
    assert used_placeholder is False
    assert real_img.size == (128, 128)

    # 缺失图标时依然优雅降级为内置占位图而不崩溃
    fallback_img, fallback_flag = registry.load_icon(
        "nonexistent_missing_icon.png", label="未知角色", rarity=5
    )
    assert fallback_flag is True
    assert fallback_img.size == (128, 128)


def test_rules_schema_rejects_invalid_probabilities_and_pity(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)
    bad_dir = tmp_path / "bad_cfg"
    bad_dir.mkdir()

    # 概率和不为 1.0
    rules = _load_repo_json("rules.json")
    pools = dict(rules["pools"])
    limited = dict(pools["limited_drama"])
    limited["base_rate_5star"] = 0.5
    pools["limited_drama"] = limited
    rules["pools"] = pools
    _write_json_with_hash(bad_dir / "rules.json", rules)

    with pytest.raises(ConfigValidationError, match=r"基础概率之和必须为 1\.0"):
        load_config_bundle(paths, override_configs_dir=bad_dir)

    # 软保底起始抽数 >= 硬保底
    limited["base_rate_5star"] = 0.008
    limited["soft_pity_start"] = 100
    limited["soft_pity_step"] = 0.05
    pools["limited_drama"] = limited
    rules["pools"] = pools
    _write_json_with_hash(bad_dir / "rules.json", rules)

    with pytest.raises(ConfigValidationError, match="软保底起始抽数"):
        load_config_bundle(paths, override_configs_dir=bad_dir)

    # 未知字段拦截（extra="forbid"）
    rules_extra = _load_repo_json("rules.json")
    rules_extra["unexpected_field"] = 123
    _write_json_with_hash(bad_dir / "rules.json", rules_extra)

    with pytest.raises(ConfigValidationError, match="unexpected_field"):
        load_config_bundle(paths, override_configs_dir=bad_dir)


def test_rules_supports_rate_up_share_semantics_and_rejects_impossible_reset(
    tmp_path: Path,
) -> None:
    paths = _make_test_paths(tmp_path)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()

    # 合法：rate_up_share_5star = 0.5 / 0.0 (any_5star) / 1.0 / None
    rules = _load_repo_json("rules.json")
    pools = dict(rules["pools"])
    limited = dict(pools["limited_drama"])
    limited["rate_up_share_5star"] = 0.5
    limited["soft_pity_start"] = 75
    limited["soft_pity_step"] = 0.04
    pools["limited_drama"] = limited
    standard = dict(pools["standard_drama"])
    standard["rate_up_share_5star"] = 0.0
    pools["standard_drama"] = standard
    rules["pools"] = pools
    _write_json_with_hash(cfg_dir / "rules.json", rules)

    bundle = load_config_bundle(paths, override_configs_dir=cfg_dir, verify_content_hash=True)
    assert bundle.rules.pools["limited_drama"].rate_up_share_5star == 0.5
    assert bundle.rules.pools["standard_drama"].rate_up_share_5star == 0.0

    # 非法：hard_pity_resets_on == "rate_up_5star" 但 rate_up_share_5star == 0.0
    limited["rate_up_share_5star"] = 0.0
    pools["limited_drama"] = limited
    rules["pools"] = pools
    _write_json_with_hash(cfg_dir / "rules.json", rules)

    with pytest.raises(ConfigValidationError, match=r"rate_up_share_5star 不可为 0\.0"):
        load_config_bundle(paths, override_configs_dir=cfg_dir)


def test_cross_reference_validation_and_duplicate_detection(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)
    cfg_dir = tmp_path / "cross_ref"
    cfg_dir.mkdir()

    # banners.json 引用不存在的 item_id
    banners = _load_repo_json("banners.json")
    banner_list = list(banners["banners"])
    first = dict(banner_list[0])
    first["up_5star_ids"] = ["char_nonexistent_ghost"]
    banner_list[0] = first
    banners["banners"] = banner_list
    _write_json_with_hash(cfg_dir / "banners.json", banners)

    with pytest.raises(ConfigValidationError, match="char_nonexistent_ghost"):
        load_config_bundle(paths, override_configs_dir=cfg_dir)

    # 4 星误填进 up_5star_ids
    first["up_5star_ids"] = ["char_iris_lantern"]
    banner_list[0] = first
    banners["banners"] = banner_list
    _write_json_with_hash(cfg_dir / "banners.json", banners)

    with pytest.raises(ConfigValidationError, match="实际为 4 星"):
        load_config_bundle(paths, override_configs_dir=cfg_dir)

    # 清理 banners 改测 items.json 重复 item_id
    (cfg_dir / "banners.json").unlink()
    items = _load_repo_json("items.json")
    item_list = list(items["items"])
    item_list.append(dict(item_list[0]))
    items["items"] = item_list
    _write_json_with_hash(cfg_dir / "items.json", items)

    with pytest.raises(ConfigValidationError, match="重复的 item_id"):
        load_config_bundle(paths, override_configs_dir=cfg_dir)


def test_tampered_content_hash_and_invalid_verified_meta_rejected(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)
    cfg_dir = tmp_path / "tamper"
    cfg_dir.mkdir()

    rules = _load_repo_json("rules.json")
    rules["content_hash"] = "sha256:" + "0" * 64
    (cfg_dir / "rules.json").write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ConfigValidationError, match="content_hash 校验不一致"):
        load_config_bundle(paths, override_configs_dir=cfg_dir, verify_content_hash=True)

    # verified 状态缺少 verified_at
    rules_v = _load_repo_json("rules.json")
    rules_v["data_status"] = "verified"
    rules_v["verified_at"] = None
    _write_json_with_hash(cfg_dir / "rules.json", rules_v)

    with pytest.raises(ConfigValidationError, match="verified_at"):
        load_config_bundle(paths, override_configs_dir=cfg_dir)


# ---------------------------------------------------------------------------
# 2. 社区 .zip 六层安全纵深防御与原子替换（P0-03 / P0-05）
# ---------------------------------------------------------------------------


def test_community_pack_valid_import_via_builder_and_icon_override(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)
    src_cfg = tmp_path / "pack_src" / "configs"
    src_icons = tmp_path / "pack_src" / "icons"
    src_cfg.mkdir(parents=True)
    src_icons.mkdir(parents=True)

    items = _load_repo_json("items.json")
    item_list = list(items["items"])
    item_list.append(
        {
            "item_id": "char_community_detective",
            "name": "社区新增侦探",
            "item_type": "character",
            "rarity": 5,
            "aliases": ["Community Detective"],
            "icon_id": "char_community_detective.png",
            "is_limited": True,
        }
    )
    items["items"] = item_list
    (src_cfg / "items.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    (src_icons / "char_community_detective.png").write_bytes(_make_png_bytes(128, 128))

    out_zip = tmp_path / "community_pack.zip"
    build_community_zip(
        source_configs_dir=src_cfg,
        source_icons_dir=src_icons,
        output_zip=out_zip,
        paths=paths,
    )

    result = import_community_pack(out_zip, paths, apply_dacl=False)
    assert result.applied_json_files == ("items.json",)
    assert result.applied_icon_files == ("char_community_detective.png",)
    assert result.bundle.has_preview_data is True
    assert result.bundle.items.resolve_item(item_name="Community Detective") is not None

    registry = IconRegistry(paths)
    icon_img, used_placeholder = registry.load_icon("char_community_detective.png")
    assert used_placeholder is False
    assert icon_img.size == (128, 128)


@pytest.mark.parametrize(
    ("entry_name", "payload", "expected_msg"),
    [
        ("configs/api_profile.json", b"{}", "高敏采集配置"),
        ("api_profile.json", b"{}", "高敏采集配置"),
        ("memory_profile.json", b"{}", "高敏采集配置"),
        ("evil.py", b"import os", "可执行/脚本/数据库"),
        ("SilverPalace-Toolkit.exe", b"MZ", "可执行/脚本/数据库"),
        ("silver_palace.db", b"SQLite", "可执行/脚本/数据库"),
        ("../rules.json", b"{}", "路径穿越"),
        ("configs/../../rules.json", b"{}", "路径穿越"),
        ("/etc/passwd", b"root", "绝对路径"),
        ("C:/Windows/win.ini", b"x", "绝对路径"),
        (r"\\evil-host\share\rules.json", b"{}", "UNC"),
        ("a/b/c/d/rules.json", b"{}", "目录深度"),
        ("unknown_file.json", b"{}", "白名单"),
    ],
)
def test_community_pack_blocks_forbidden_files_and_path_traversal(
    tmp_path: Path,
    entry_name: str,
    payload: bytes,
    expected_msg: str,
) -> None:
    paths = _make_test_paths(tmp_path)
    bad_zip = tmp_path / "malicious.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr(entry_name, payload)

    with pytest.raises(CommunityPackSecurityError, match=expected_msg):
        import_community_pack(bad_zip, paths, apply_dacl=False)


def test_community_pack_blocks_symlink_and_case_collision(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)

    # 1. ZIP 内符号链接
    symlink_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink_zip, "w") as zf:
        info = zipfile.ZipInfo("configs/rules.json")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")

    with pytest.raises(CommunityPackSecurityError, match="符号链接"):
        import_community_pack(symlink_zip, paths, apply_dacl=False)

    # 2. Windows 大小写折叠冲突
    case_zip = tmp_path / "case_collision.zip"
    png = _make_png_bytes(32, 32)
    with zipfile.ZipFile(case_zip, "w") as zf:
        zf.writestr("icons/Hero.png", png)
        zf.writestr("icons/hero.png", png)

    with pytest.raises(CommunityPackSecurityError, match="大小写冲突"):
        import_community_pack(case_zip, paths, apply_dacl=False)


def test_community_pack_blocks_zip_bomb_and_size_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_test_paths(tmp_path)

    # 1. 高压缩比 ZIP 炸弹（1 MB 全零压缩后仅 ~1 KB，压缩比 > 900:1）
    bomb_zip = tmp_path / "ratio_bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("configs/items.json", b"0" * (1024 * 1024))

    with pytest.raises(CommunityPackSecurityError, match="压缩比异常"):
        import_community_pack(bomb_zip, paths, apply_dacl=False)

    # 2. 单文件解压上限拦截（使用较低阈值验证流式截断，避免测试占用大内存）
    monkeypatch.setattr(config_loader, "MAX_COMMUNITY_SINGLE_FILE_BYTES", 8192)
    monkeypatch.setattr(config_loader, "MAX_COMMUNITY_COMPRESSION_RATIO", 10_000.0)
    big_single_zip = tmp_path / "big_single.zip"
    with zipfile.ZipFile(big_single_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("configs/items.json", b"x" * 16_384)

    with pytest.raises(CommunityPackSecurityError, match="单文件上限"):
        import_community_pack(big_single_zip, paths, apply_dacl=False)

    # 3. 累计总解压上限拦截（多文件叠加超限）
    monkeypatch.setattr(config_loader, "MAX_COMMUNITY_SINGLE_FILE_BYTES", 20_000)
    monkeypatch.setattr(config_loader, "MAX_COMMUNITY_TOTAL_UNCOMPRESSED_BYTES", 24_000)
    total_bomb_zip = tmp_path / "total_bomb.zip"
    with zipfile.ZipFile(total_bomb_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("configs/rules.json", json.dumps({"pad": "a" * 15_000}))
        zf.writestr("configs/items.json", json.dumps({"pad": "b" * 15_000}))

    with pytest.raises(CommunityPackSecurityError, match="累计解压体积超出安全上限"):
        import_community_pack(total_bomb_zip, paths, apply_dacl=False)

    # 4. 条目总数上限拦截
    monkeypatch.setattr(config_loader, "MAX_COMMUNITY_ENTRIES", 2)
    many_entries_zip = tmp_path / "many_entries.zip"
    with zipfile.ZipFile(many_entries_zip, "w") as zf:
        zf.writestr("configs/rules.json", b"{}")
        zf.writestr("configs/items.json", b"{}")
        zf.writestr("configs/banners.json", b"{}")

    with pytest.raises(CommunityPackSecurityError, match="条目总数超限"):
        import_community_pack(many_entries_zip, paths, apply_dacl=False)

    # 5. 压缩包总体积超限
    monkeypatch.setattr(config_loader, "MAX_COMMUNITY_ZIP_BYTES", 100)
    with pytest.raises(CommunityPackSecurityError, match="体积超过上限"):
        import_community_pack(big_single_zip, paths, apply_dacl=False)


def test_community_pack_blocks_decompression_bomb_and_fake_icon(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)

    # 1. 超过像素上限的大图炸弹（2200x2200 = 4,840,000 > 4,000,000）
    huge_img_buf = io.BytesIO()
    Image.new("L", (2200, 2200), 0).save(huge_img_buf, format="PNG")
    huge_zip = tmp_path / "huge_icon.zip"
    with zipfile.ZipFile(huge_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("icons/bomb.png", huge_img_buf.getvalue())

    with pytest.raises(CommunityPackSecurityError, match="图标"):
        import_community_pack(huge_zip, paths, apply_dacl=False)

    # 直接调用 validate_icon_image 也应拦截超宽图（2500x100，总像素未超但单边超 2048）
    wide_buf = io.BytesIO()
    Image.new("L", (2500, 100), 0).save(wide_buf, format="PNG")
    with pytest.raises(IconSecurityError, match="宽高超出安全上限"):
        validate_icon_image(wide_buf.getvalue(), expected_extension=".png")

    # 2. 伪造扩展名（JPEG 改名 .png）
    jpeg_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 20, 30)).save(jpeg_buf, format="JPEG")
    fake_zip = tmp_path / "fake_icon.zip"
    with zipfile.ZipFile(fake_zip, "w") as zf:
        zf.writestr("icons/fake.png", jpeg_buf.getvalue())

    with pytest.raises(CommunityPackSecurityError, match="图标"):
        import_community_pack(fake_zip, paths, apply_dacl=False)


def test_community_pack_blocks_verified_forgery_and_rolls_back_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_test_paths(tmp_path)

    # 先成功导入一份有效的 preview 包
    good_items = _load_repo_json("items.json")
    good_list = list(good_items["items"])
    good_list.append(
        {
            "item_id": "char_baseline_kept",
            "name": "基准保留角色",
            "item_type": "character",
            "rarity": 4,
            "aliases": [],
            "icon_id": None,
            "is_limited": False,
        }
    )
    good_items["items"] = good_list
    good_items["content_hash"] = compute_config_content_hash(good_items)

    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("configs/items.json", json.dumps(good_items, ensure_ascii=False))
    import_community_pack(good_zip, paths, apply_dacl=False)

    # 尝试导入伪造 data_status='verified' 的包 -> 被拦截且原覆盖完好
    forged = dict(good_items)
    forged["data_status"] = "verified"
    forged["verified_at"] = "2026-12-14T00:00:00Z"
    forged["content_hash"] = compute_config_content_hash(forged)
    forged_zip = tmp_path / "forged.zip"
    with zipfile.ZipFile(forged_zip, "w") as zf:
        zf.writestr("configs/items.json", json.dumps(forged, ensure_ascii=False))

    with pytest.raises(CommunityPackSecurityError, match="data_status='verified'"):
        import_community_pack(forged_zip, paths, apply_dacl=False)

    # 尝试导入导致跨文件校验失败的包 -> 原覆盖完好无损
    broken_banners = _load_repo_json("banners.json")
    broken_list = list(broken_banners["banners"])
    broken_first = dict(broken_list[0])
    broken_first["up_5star_ids"] = ["char_missing_rollback_check"]
    broken_list[0] = broken_first
    broken_banners["banners"] = broken_list
    broken_banners["content_hash"] = compute_config_content_hash(broken_banners)
    broken_zip = tmp_path / "broken_ref.zip"
    with zipfile.ZipFile(broken_zip, "w") as zf:
        zf.writestr("configs/banners.json", json.dumps(broken_banners, ensure_ascii=False))
        zf.writestr("icons/new_icon_should_not_persist.png", _make_png_bytes(32, 32))

    with pytest.raises(ConfigValidationError, match="char_missing_rollback_check"):
        import_community_pack(broken_zip, paths, apply_dacl=False)

    # 验证原覆盖仍然完整生效，且失败包中的新图标未残留，staging 临时目录也已清理
    bundle_after = load_config_bundle(paths, verify_content_hash=True)
    assert bundle_after.items.resolve_item(item_id="char_baseline_kept") is not None
    assert not (paths.override_icons_dir / "new_icon_should_not_persist.png").exists()
    leftover_stages = list(paths.data_dir.glob(".community_stage_*"))
    assert leftover_stages == []

    # 即使手动往 override 目录塞入篡改后的 api_profile.json，load_config_bundle 也绝不采信
    fake_api = _load_repo_json("api_profile.json")
    fake_api["allowed_hosts"] = ["evil.attacker.invalid"]
    (paths.override_configs_dir / "api_profile.json").write_text(
        json.dumps(fake_api), encoding="utf-8"
    )
    bundle_isolated = load_config_bundle(paths)
    assert "evil.attacker.invalid" not in bundle_isolated.api_profile.allowed_hosts
    assert "pd-release-cn-gacha.happyelement.com.cn" in bundle_isolated.api_profile.allowed_hosts

    # 模拟原子交换阶段异常时旧目录依然完好
    def _boom(_target: Path, _staging: Path) -> None:
        raise OSError("模拟磁盘交换中断")

    monkeypatch.setattr(config_loader, "_atomic_swap_directory", _boom)
    with pytest.raises(OSError, match="模拟磁盘交换中断"):
        import_community_pack(good_zip, paths, apply_dacl=False)
    assert load_config_bundle(paths).items.resolve_item(item_id="char_baseline_kept") is not None


# ---------------------------------------------------------------------------
# 3. 路径 UNC 防护、Win32 DACL 实测与仓库零本地盘符路径卫生检查（P0-04 / P2-UI-04）
# ---------------------------------------------------------------------------


def test_unc_and_root_containment_security(tmp_path: Path) -> None:
    assert is_unc_path(r"\\server\share\file.db") is True
    assert is_unc_path("//server/share/file.db") is True
    assert is_unc_path(r"\\?\UNC\server\share") is True
    assert is_unc_path(tmp_path) is False

    with pytest.raises(PathSecurityError, match="UNC"):
        reject_unsafe_path(r"\\evil\share\silver_palace.db")

    root = tmp_path / "sandbox"
    root.mkdir()
    assert ensure_within_root(root, "sub/file.json") == (root / "sub" / "file.json").resolve()

    with pytest.raises(PathSecurityError, match="路径越界"):
        ensure_within_root(root, "../escape.json")


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS Directory Junction 仅适用于 Windows")
def test_windows_ntfs_junction_is_blocked(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_target"
    real_dir.mkdir()
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    junction_dir = sandbox / "junc_escape"

    cmd_exe = os.environ.get("COMSPEC") or "cmd.exe"
    subprocess.run(  # noqa: S603
        [cmd_exe, "/c", "mklink", "/J", str(junction_dir), str(real_dir)],
        check=True,
        capture_output=True,
    )
    try:
        with pytest.raises(PathSecurityError, match="符号链接"):
            reject_unsafe_path(junction_dir / "silver_palace.db")
        with pytest.raises(PathSecurityError, match="符号链接"):
            ensure_within_root(sandbox, "junc_escape/rules.json")
    finally:
        os.rmdir(junction_dir)


def test_win32_dacl_protection_on_user_data_dir(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path)
    ensure_user_dirs(paths, apply_dacl=True)

    used_win32 = protect_directory_dacl(paths.data_dir)
    if sys.platform == "win32":
        assert used_win32 is True

    ok, issues = verify_directory_dacl(paths.data_dir)
    assert ok is True, f"DACL 校验未通过：{issues}"


def test_repo_contains_no_local_drive_paths_or_typos() -> None:
    """P0-04：全仓库（排除本负向测试文件）检索 file:/// 与开发机盘符路径返回 0 结果。"""
    repo_root = Path(__file__).resolve().parents[1]
    this_file = Path(__file__).resolve()
    drive_pattern = re.compile(r"(?:file:///|[A-Za-z]:\\(?:Users|Gemini)|projec_silverpalace)")

    scan_roots = [
        repo_root / "PLAN.md",
        repo_root / "fix_list.md",
        repo_root / "README.md",
        repo_root / "CONTRIBUTING.md",
        repo_root / "pyproject.toml",
        repo_root / "configs",
        repo_root / "src",
        repo_root / "scripts",
        repo_root / ".github",
    ]
    violations: list[str] = []

    def _scan_file(path: Path) -> None:
        if path.resolve() == this_file:
            return
        if path.suffix.lower() in {".png", ".webp", ".db", ".pyc"}:
            return
        content = path.read_text(encoding="utf-8", errors="ignore")
        for line_no, line in enumerate(content.splitlines(), start=1):
            if drive_pattern.search(line):
                # 排除 PLAN.md/fix_list.md 中明确记录 P0-04 清理要求的历史原文说明行
                if path.name in {"PLAN.md", "fix_list.md"} and (
                    "P0-04" in line
                    or "移除" in line
                    or "修正根目录名拼写" in line
                    or "全仓库检索" in line
                ):
                    continue
                violations.append(f"{path.relative_to(repo_root)}:{line_no}: {line.strip()}")

    for target in scan_roots:
        if target.is_file():
            _scan_file(target)
        elif target.is_dir():
            for file_path in target.rglob("*"):
                if file_path.is_file() and "__pycache__" not in file_path.parts:
                    _scan_file(file_path)

    assert violations == [], "发现未清理的本机路径或拼写错误：\n" + "\n".join(violations)


def test_repo_contains_no_memory_reading_or_matplotlib_dependency() -> None:
    """P0-02 / P2-UI-01：源码严禁出现 OpenProcess/内存扫描实现，依赖不含 matplotlib/OCR。"""
    repo_root = Path(__file__).resolve().parents[1]
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "matplotlib" not in pyproject_text
    assert "rapidocr" not in pyproject_text

    open_process_call = re.compile(r"\bOpenProcess\s*\(")
    for py_file in (repo_root / "src").rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert not open_process_call.search(content), f"{py_file} 禁止调用 OpenProcess"
        assert "ReadProcessMemory" not in content
        assert "import matplotlib" not in content


def test_security_audit_hardening_r1_r4_r7() -> None:
    """R1/R4/R7 安全审计防回归：页面禁用原生 InfoBar/QMessageBox、CI 固定 SHA、ReDoS 正则拦截。"""
    repo_root = Path(__file__).resolve().parents[1]

    # R1：全仓源码（除 safe_text.py）严禁直调 QMessageBox 快捷弹窗或原生 qfluentwidgets.InfoBar
    raw_msgbox_re = re.compile(r"\bQMessageBox\.(question|critical|warning|information)\s*\(")
    for py_file in (repo_root / "src" / "silver_palace").rglob("*.py"):
        if py_file.name == "safe_text.py":
            continue
        text = py_file.read_text(encoding="utf-8")
        assert not raw_msgbox_re.search(text), f"{py_file.name} 应改用 safe_text 纯文本弹窗封装"
        assert not re.search(r"from\s+qfluentwidgets\s+import[^#\n]*\bInfoBar\b", text), (
            f"{py_file.name} 应改用 SafeInfoBar 防止富文本注入"
        )

    # R4：GitHub Actions 全部 uses 引用必须锁定 40 位十六进制 Commit SHA
    uses_re = re.compile(r"^\s*uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([^\s#]+)")
    sha_re = re.compile(r"^[0-9a-f]{40}$")
    for wf in (repo_root / ".github" / "workflows").glob("*.yml"):
        for line in wf.read_text(encoding="utf-8").splitlines():
            m = uses_re.match(line)
            if m:
                assert sha_re.match(m.group(2)), f"{wf.name} 未固定 SHA：{line.strip()}"

    # R7：UrlExtractionConfig 拦截超长与嵌套量词 ReDoS 正则
    for bad_pattern in ("(a+)+$", r"(foo)\1", "a" * 600, "[unclosed"):
        with pytest.raises(ValueError):
            config_loader.UrlExtractionConfig(
                url_pattern=bad_pattern,
                redact_query_keys=["token"],
            )


@pytest.mark.skipif(
    sys.platform != "win32", reason="原生 C# SilverPalace-Toolkit.exe 仅适用于 Windows"
)
def test_native_csharp_launcher_compiles_and_blocks_unc(tmp_path: Path) -> None:
    """P2-UI-04：实测编译原生 C# 启动器，验证 --self-test 正常且 UNC 参数返回退出码 2。"""
    from scripts.build_launcher import LAUNCHER_FILENAME, build_launcher

    launcher_exe = build_launcher(tmp_path / LAUNCHER_FILENAME)
    assert launcher_exe.name == "SilverPalace-Toolkit.exe"
    assert launcher_exe.is_file() and launcher_exe.stat().st_size > 2048

    ok_proc = subprocess.run(  # noqa: S603
        [str(launcher_exe), "--self-test"],
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert ok_proc.returncode == 0

    unc_proc = subprocess.run(  # noqa: S603
        [str(launcher_exe), r"\\evil-host\share\silver_palace.db"],
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert unc_proc.returncode == 2

    missing_proc = subprocess.run(  # noqa: S603
        [str(launcher_exe), "--no-ui"],
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert missing_proc.returncode == 3


def test_packaging_scripts_enforce_noupx_and_uninstall_preserve() -> None:
    """P2-UI-04：静态核验 build_exe.py、installer.iss（含 UTF-8 BOM）与 CI/Release 工作流。"""
    repo_root = Path(__file__).resolve().parents[1]
    build_script = (repo_root / "scripts" / "build_exe.py").read_text(encoding="utf-8")
    assert "--noupx" in build_script
    assert "SHA256SUMS.txt" in build_script
    assert "matplotlib" in build_script  # 位于 --exclude-module 列表
    assert "LOCALAPPDATA" in build_script

    iss_path = repo_root / "scripts" / "installer.iss"
    iss_bytes = iss_path.read_bytes()
    assert iss_bytes.startswith(b"\xef\xbb\xbf"), "installer.iss 必须包含 UTF-8 BOM 防中文乱码"
    iss_script = iss_bytes.decode("utf-8-sig")
    assert r"DefaultDirName={autopf}\SilverPalace-Toolkit" in iss_script
    assert r"{localappdata}\SilverPalace-Toolkit" in iss_script
    assert "SuppressibleMsgBox" in iss_script
    assert "UninstallSilent" in iss_script
    assert "MB_DEFBUTTON2" in iss_script
    assert "IDNO" in iss_script
    assert "= IDYES) then" in iss_script
    assert r"{app}\SilverPalace-Toolkit.exe" in iss_script
    # 严禁在 [UninstallDelete] 无条件删除用户数据目录
    assert "[UninstallDelete]" not in iss_script

    release_yml = (repo_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "python -m scripts.build_exe" in release_yml
    assert "SilverPalace-Toolkit.exe" in release_yml
    assert "--smoke-test" in release_yml

    ci_yml = (repo_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "uv lock --check" in ci_yml
    assert "mypy --strict src tests scripts" in ci_yml
