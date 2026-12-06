"""Gate 2 破幕侦探卷宗分享长图测试：2x 超采样、默认隐藏 UID 零泄露、元数据剥离与字体回退。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from silver_palace.config_loader import load_config_bundle
from silver_palace.gacha.collectors.file_io import import_demo_data
from silver_palace.gacha.luck_engine import evaluate_luck
from silver_palace.gacha.stats import compute_all_pools_stats
from silver_palace.models.database import Database
from silver_palace.models.schema import GachaRecordInput
from silver_palace.paths import AppPaths
from silver_palace.sharing import gacha_card
from silver_palace.sharing.gacha_card import (
    MAX_OUTPUT_HEIGHT,
    OUTPUT_WIDTH,
    render_gacha_dossier,
    save_clean_png,
    suggest_dossier_filename,
)


def _setup_account_and_data(tmp_path: Path) -> tuple[AppPaths, object, Database, int]:
    paths = AppPaths.create(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=tmp_path / "data",
    )
    bundle = load_config_bundle(paths)
    db = Database(paths.db_path, backups_dir=paths.backups_dir)
    import_demo_data(db, paths, items_config=bundle.items)
    acct = db.get_account_by_uid("100000001")
    assert acct is not None and acct.id is not None
    return paths, bundle, db, acct.id


def test_gacha_dossier_hides_uid_by_default_and_strips_png_metadata(tmp_path: Path) -> None:
    """P2-SEC-04：默认隐藏 UID（像素、文件名、PNG 元数据零泄露）且输出 1080px 宽纯净 PNG。"""
    paths, _, db, acct_id = _setup_account_and_data(tmp_path)
    bundle = load_config_bundle(paths)

    with db:
        acct = db.get_account(acct_id)
        assert acct is not None
        # 使用一个极其独特的 UID，方便验证文件名与字节流中零泄露
        secret_uid = "987654321098"
        acct_secret = acct.model_copy(update={"uid": secret_uid})
        records = db.list_records(acct_id)

        summary = compute_all_pools_stats(records, bundle.rules)
        luck = evaluate_luck(
            account_id=acct_id,
            records=records,
            rules_config=bundle.rules,
            rules_hash=bundle.rules_hash,
            simulations=2_000,
        )

        # 默认调用（不显式传 hide_uid）必须默认隐藏 UID
        res_hidden = render_gacha_dossier(
            account=acct_secret,
            summary=summary,
            luck_report=luck,
            bundle=bundle,
            paths=paths,
        )
        assert res_hidden.uid_hidden is True
        assert res_hidden.width == OUTPUT_WIDTH
        assert 400 < res_hidden.height <= MAX_OUTPUT_HEIGHT
        assert secret_uid not in res_hidden.suggested_filename

        # 显式关闭隐藏开关时，文件名含 UID，且头部区域像素与隐藏版存在真实差异
        res_visible = render_gacha_dossier(
            account=acct_secret,
            summary=summary,
            luck_report=luck,
            bundle=bundle,
            paths=paths,
            hide_uid=False,
        )
        assert res_visible.uid_hidden is False
        assert secret_uid in res_visible.suggested_filename
        header_hidden = res_hidden.image.crop((0, 0, OUTPUT_WIDTH, 200)).tobytes()
        header_visible = res_visible.image.crop((0, 0, OUTPUT_WIDTH, 200)).tobytes()
        assert header_hidden != header_visible

        # 导出纯净 PNG 并校验元数据彻底剥离、零路径/零 UID 泄露
        out_png = tmp_path / res_hidden.suggested_filename
        save_clean_png(res_hidden.image, out_png)
        raw_png_bytes = out_png.read_bytes()
        assert secret_uid.encode("utf-8") not in raw_png_bytes
        assert b"tEXt" not in raw_png_bytes
        assert b"iTXt" not in raw_png_bytes
        assert b"zTXt" not in raw_png_bytes
        assert b"eXIf" not in raw_png_bytes

        with Image.open(out_png) as reopened:
            assert reopened.size == (OUTPUT_WIDTH, res_hidden.height)
            assert reopened.info == {}
            assert len(reopened.getexif()) == 0


def test_dossier_long_names_empty_account_and_font_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证超长角色名自动省略、空记录优雅渲染以及系统无中文字体时安全回退默认字体。"""
    paths = AppPaths.create(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=tmp_path / "data_fallback",
    )
    bundle = load_config_bundle(paths)

    with Database(paths.db_path) as db:
        acct = db.create_or_get_account(
            "123456789",
            nickname="维多利亚白银雾都超长昵称测试侦探事务所首席代表人物",
        )
        assert acct.id is not None

        # 1. 空账号渲染不报错
        empty_summary = compute_all_pools_stats([], bundle.rules)
        empty_luck = evaluate_luck(
            account_id=acct.id,
            records=[],
            rules_config=bundle.rules,
            rules_hash=bundle.rules_hash,
            simulations=500,
        )
        res_empty = render_gacha_dossier(
            account=acct,
            summary=empty_summary,
            luck_report=empty_luck,
            bundle=bundle,
            paths=paths,
        )
        assert res_empty.width == OUTPUT_WIDTH
        assert suggest_dossier_filename(acct) == res_empty.suggested_filename

        # 2. 超长名称 + 强制无系统字体回退 ImageFont.load_default()
        monkeypatch.setattr(gacha_card, "_discover_font_candidates", lambda *, bold: [])
        long_records = [
            GachaRecordInput(
                remote_id=f"long_{i}",
                pool_type="limited_drama",
                item_name=f"超长名字角色·维多利亚蒸汽钟楼银翼大侦探第{i}号终极限定版",
                item_type="character",
                rarity=5,
                is_rate_up=True,
                pulled_at="2026-12-14T08:00:00Z",
                source_order=i,
                seq_in_batch=i,
            )
            for i in range(1, 20)
        ]
        db.insert_records(acct.id, long_records)
        recs = db.list_records(acct.id)
        summary = compute_all_pools_stats(recs, bundle.rules)
        luck = evaluate_luck(
            account_id=acct.id,
            records=recs,
            rules_config=bundle.rules,
            rules_hash=bundle.rules_hash,
            simulations=500,
        )
        res_fallback = render_gacha_dossier(
            account=acct,
            summary=summary,
            luck_report=luck,
            bundle=bundle,
            paths=paths,
        )
        assert res_fallback.width == OUTPUT_WIDTH
        assert res_fallback.height <= MAX_OUTPUT_HEIGHT
