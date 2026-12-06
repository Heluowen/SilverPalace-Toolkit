"""Gate 2 去重与定序测试：分页切分同秒十连、数字 remote_id、四级定序与跨时区重置窗口。"""

from __future__ import annotations

from pathlib import Path

from silver_palace.config_loader import load_config_bundle
from silver_palace.gacha.collectors.dedup import (
    compute_server_reset_window,
    deduplicate_records,
    merge_paginated_records,
    sort_records_chronologically,
)
from silver_palace.gacha.stats import compute_pool_stats
from silver_palace.models.schema import GachaRecordInput
from silver_palace.paths import AppPaths


def _rec(
    *,
    remote_id: str | None = None,
    pulled_at: str = "2026-12-14T08:00:00Z",
    source_order: int | None = None,
    seq_in_batch: int = 0,
    source_batch_id: str = "b1",
    source_row_index: int = 0,
    item_name: str = "煤气灯便笺",
    rarity: int = 3,
    is_rate_up: bool | None = None,
) -> GachaRecordInput:
    return GachaRecordInput(
        remote_id=remote_id,
        pool_type="limited_drama",
        item_name=item_name,
        item_type="character" if rarity == 5 else "motive",
        rarity=rarity,  # type: ignore[arg-type]
        is_rate_up=is_rate_up,
        pulled_at=pulled_at,
        source_order=source_order,
        seq_in_batch=seq_in_batch,
        source_batch_id=source_batch_id,
        source_row_index=source_row_index,
    )


def test_pagination_size_5_splitting_same_second_ten_pull_preserves_pity() -> None:
    """P1-DB-03：分页大小=5 切分同秒十连（倒序返回）时，还原后保底计数与出金位置 100% 准确。"""
    # 真实抽卡顺序（1..10）：第 4 抽（索引 3）出五星，随后第 5..10 抽共垫 6 抽
    # 接口倒序分页（每页 5 条）：
    #   第 1 页（最新）：[第10抽, 第9抽, 第8抽, 第7抽, 第6抽]
    #   第 2 页（较旧）：[第5抽, 第4抽(5★), 第3抽, 第2抽, 第1抽]
    page1_desc = [
        _rec(remote_id=str(1000 + i), item_name=f"Pull_{i}", rarity=3) for i in range(10, 5, -1)
    ]
    page2_desc = [
        _rec(
            remote_id=str(1000 + i),
            item_name="亚瑟·白银" if i == 4 else f"Pull_{i}",
            rarity=5 if i == 4 else 3,
            is_rate_up=True if i == 4 else False,
        )
        for i in range(5, 0, -1)
    ]

    merged = merge_paginated_records(
        [page1_desc, page2_desc],
        response_order="desc",
        source_batch_id="http_test",
    )
    assert [r.remote_id for r in merged] == [str(1000 + i) for i in range(1, 11)]
    assert [r.seq_in_batch for r in merged] == list(range(10))

    bundle = load_config_bundle(AppPaths.create(project_root=Path(__file__).resolve().parents[1]))
    stats = compute_pool_stats("limited_drama", merged, bundle.rules)
    assert stats.total_pulls == 10
    assert stats.count_5star == 1
    assert stats.gold_events[0].pulls_used == 4
    # 出金后剩余第 5..10 抽共 6 抽已垫进度
    assert stats.pity_5star_current == 6
    assert stats.pulls_since_last_5star == 6


def test_numeric_remote_id_sorting_fixes_lexicographical_99_vs_100() -> None:
    """P1-DB-03：纯数字字符串 remote_id 严格按整数数值排序（'99' < '100'）。"""
    records = [
        _rec(remote_id="100", item_name="Item_100"),
        _rec(remote_id="99", item_name="Item_99"),
        _rec(remote_id="1000", item_name="Item_1000"),
        _rec(remote_id="9", item_name="Item_9"),
        _rec(remote_id="abc_non_numeric", item_name="Item_Alpha"),
        _rec(remote_id=None, item_name="Item_NoId"),
    ]
    ordered = sort_records_chronologically(records)
    assert [r.remote_id for r in ordered] == ["9", "99", "100", "1000", "abc_non_numeric", None]


def test_four_level_tie_breaking_and_asc_without_remote_id() -> None:
    """验证四级定序优先级：source_order > remote_id > seq_in_batch > batch+row_index。"""
    # 1. Level 1 source_order 覆盖 remote_id 与 seq_in_batch
    lvl1 = [
        _rec(remote_id="1", source_order=20, seq_in_batch=0, item_name="Second"),
        _rec(remote_id="999", source_order=10, seq_in_batch=5, item_name="First"),
    ]
    assert [r.item_name for r in sort_records_chronologically(lvl1)] == ["First", "Second"]

    # 2. Level 3 & 4：无 remote_id 正序分页导入保持原始行序与连续 seq_in_batch
    page1_asc = [_rec(remote_id=None, item_name=f"A_{i}") for i in range(3)]
    page2_asc = [_rec(remote_id=None, item_name=f"A_{i}") for i in range(3, 6)]
    merged_asc = merge_paginated_records(
        [page1_asc, page2_asc], response_order="asc", source_batch_id="manual_asc"
    )
    assert [r.item_name for r in merged_asc] == [f"A_{i}" for i in range(6)]
    assert [r.seq_in_batch for r in merged_asc] == list(range(6))

    # 3. 多账号去重引擎：同账号重复过滤、跨账号相同内容不冲突
    dedup_cn = deduplicate_records(
        [*merged_asc, merged_asc[0]],
        uid="10001",
        region="cn",
    )
    assert len(dedup_cn.unique_records) == 6
    assert dedup_cn.duplicate_count == 1


def test_cross_timezone_daily_and_weekly_reset_windows_ignore_host_tz() -> None:
    """P1-DB-03：跨时区日/周重置窗口仅依赖账号 server_timezone（覆盖固定偏移与夏令时切换）。"""
    # 1. 国服 Etc/GMT-8（UTC+8，凌晨 4:00 重置）：
    #    UTC 2026-12-13T19:30:00Z = 北京时间 2026-12-14 03:30:00（周一凌晨重置前，仍属周日 12-13）
    before_reset_cn = compute_server_reset_window(
        "2026-12-13T19:30:00Z", "Etc/GMT-8", reset_hour=4, weekly_reset_weekday=0
    )
    assert before_reset_cn.game_date == "2026-12-13"
    assert before_reset_cn.next_daily_reset_utc == "2026-12-13T20:00:00Z"
    assert before_reset_cn.game_week_start_date == "2026-12-07"
    assert before_reset_cn.next_weekly_reset_utc == "2026-12-13T20:00:00Z"

    #    UTC 2026-12-13T20:05:00Z = 北京时间 2026-12-14 04:05:00（已过周一 04:00，切入新一周！）
    after_reset_cn = compute_server_reset_window(
        "2026-12-13T20:05:00Z", "Etc/GMT-8", reset_hour=4, weekly_reset_weekday=0
    )
    assert after_reset_cn.game_date == "2026-12-14"
    assert after_reset_cn.game_week_start_date == "2026-12-14"
    assert after_reset_cn.next_daily_reset_utc == "2026-12-14T20:00:00Z"
    assert after_reset_cn.next_weekly_reset_utc == "2026-12-20T20:00:00Z"

    # 2. 国际服夏令时敏感时区 America/New_York（2026-03-08 02:00 EST->EDT 弹簧前跳）：
    #    2026-03-07 10:00 EST (UTC-5) = 2026-03-07T15:00:00Z
    #    下一次 04:00 EDT (UTC-4) = 2026-03-08T08:00:00Z（而非 UTC-5 的 09:00Z）
    dst_spring = compute_server_reset_window(
        "2026-03-07T15:00:00Z", "America/New_York", reset_hour=4, weekly_reset_weekday=0
    )
    assert dst_spring.game_date == "2026-03-07"
    assert dst_spring.next_daily_reset_utc == "2026-03-08T08:00:00Z"


def test_page_desc_with_in_page_asc_and_db_numeric_remote_id_ordering(tmp_path: Path) -> None:
    """自查回归：页间倒序+同秒页内正序 seq_in_batch 单调递增；DB list_records 满足 '99'<'100'。"""
    from silver_palace.models.database import Database

    # 页 1（较新）页内正序 [100, 101]，页 2（较旧）页内正序 [98, 99]
    page1 = [_rec(remote_id="100", item_name="I100"), _rec(remote_id="101", item_name="I101")]
    page2 = [_rec(remote_id="98", item_name="I98"), _rec(remote_id="99", item_name="I99")]

    merged = merge_paginated_records([page1, page2], response_order="desc", source_batch_id="m1")
    assert [r.remote_id for r in merged] == ["98", "99", "100", "101"]
    assert [r.seq_in_batch for r in merged] == [0, 1, 2, 3]

    # 直接以乱序插入 DB（且故意让 '100' 先插入），list_records 必须返回严格数值序 '99' < '100'
    with Database(tmp_path / "order.db") as db:
        acct = db.create_or_get_account("880001")
        assert acct.id is not None
        db.insert_records(
            acct.id,
            [
                _rec(remote_id="100", item_name="I100", seq_in_batch=0),
                _rec(remote_id="99", item_name="I99", seq_in_batch=0),
            ],
        )
        listed = db.list_records(acct.id)
        assert [r.remote_id for r in listed] == ["99", "100"]
