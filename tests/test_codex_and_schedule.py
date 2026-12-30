"""v1.1 专项测试：Schema v2 迁移、图鉴百科聚合与补录、双体力池推算、跨时区重置与双新页 UI。"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from silver_palace.app import create_main_window
from silver_palace.codex.catalog import (
    build_codex_catalog,
    filter_codex_entries,
    list_codex_elements,
)
from silver_palace.config_loader import (
    CommunityPackSecurityError,
    ConfigValidationError,
    ServerResetRules,
    StaminaPoolRule,
    compute_config_content_hash,
    import_community_pack,
    load_config_bundle,
)
from silver_palace.models.database import Database
from silver_palace.models.schema import (
    GachaRecord,
    GachaRecordInput,
    RosterOverride,
    StaminaPoolState,
)
from silver_palace.paths import AppPaths, ensure_user_dirs
from silver_palace.schedule.stamina_engine import (
    adjust_stamina_value,
    compute_server_cycles,
    compute_stamina_projection,
    evaluate_checklist,
    format_duration_cn,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _make_record_model(
    *,
    account_id: int = 1,
    item_id: str | None = "char_ashley",
    item_name: str = "灰姑娘",
    item_type: str = "character",
    rarity: int = 5,
    pulled_at: str = "2026-12-14T08:00:00Z",
) -> GachaRecord:
    return GachaRecord(
        id=1,
        account_id=account_id,
        remote_id=None,
        pool_type="limited_drama",
        banner_id=None,
        item_id=item_id,
        raw_item_id=None,
        item_name=item_name,
        item_type=item_type,  # type: ignore[arg-type]
        rarity=rarity,  # type: ignore[arg-type]
        is_rate_up=True,
        is_manual_override=False,
        pulled_at=pulled_at,
        source_order=1,
        seq_in_batch=0,
        source_batch_id="test",
        source_row_index=0,
        mapping_version="1.0",
        hash_version=1,
        record_hash="a" * 64,
        source="import",
        raw_payload=None,
        created_at=pulled_at,
    )


# ---------------------------------------------------------------------------
# 1. Schema v2 仓储 CRUD、外键级联删除与 v1 旧备份无损恢复自动升级
# ---------------------------------------------------------------------------


def test_v2_crud_cascade_delete_and_v1_backup_restore_auto_upgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "silver_v2.db"
    backups_dir = tmp_path / "backups"

    # 1. 先以 v1 模式创建老库并生成一份 v1.0.x 格式热备份
    with Database(db_path, backups_dir=backups_dir, target_version=1) as db_v1:
        acct1 = db_v1.create_or_get_account("880001", nickname="老侦探")
        assert acct1.id is not None
        db_v1.insert_records(
            acct1.id,
            [
                GachaRecordInput(
                    remote_id="legacy_1",
                    pool_type="limited_drama",
                    item_id="char_ashley",
                    item_name="灰姑娘",
                    item_type="character",
                    rarity=5,
                    pulled_at="2026-12-14T08:00:00Z",
                )
            ],
        )
        v1_backup = db_v1.backup_database(prefix="legacy_v1")
        assert v1_backup.is_file()

    # 2. 用 v2 打开自动迁移，写入图鉴补录、双体力池与日周清单，并验证多账号级联删除隔离
    with Database(db_path, backups_dir=backups_dir) as db:
        assert db.get_pragma_status()["user_version"] == 2
        acct_a = db.get_account_by_uid("880001")
        assert acct_a is not None and acct_a.id is not None
        acct_b = db.create_or_get_account("880002", nickname="二号侦探")
        assert acct_b.id is not None

        # 图鉴补录写入、覆盖更新、空覆盖自动清理
        ov = db.upsert_roster_override(
            acct_a.id,
            "char_cynthia_ii",
            extra_copies=1,
            source_tag="event",
            note="十四日签到白送",
        )
        assert ov is not None and ov.extra_copies == 1
        assert len(db.list_roster_overrides(acct_a.id)) == 1
        assert (
            db.upsert_roster_override(acct_a.id, "char_cynthia_ii", extra_copies=0, note="") is None
        )
        assert db.list_roster_overrides(acct_a.id) == []

        db.upsert_roster_override(acct_a.id, "char_alf", extra_copies=2, source_tag="story")
        db.upsert_roster_override(acct_b.id, "char_alf", extra_copies=1, source_tag="manual")

        # 双体力池锚点写入与更新
        st_v = db.upsert_stamina_state(
            acct_a.id,
            "vitality",
            recorded_value=145,
            recorded_at="2026-12-24T06:00:00Z",
        )
        assert st_v.recorded_value == 145
        db.upsert_stamina_state(acct_b.id, "vitality", recorded_value=90)
        assert set(db.list_stamina_states(acct_a.id)) == {"vitality"}

        # 日周清单勾选 + 自定义项新增与默认项防误删
        db.set_checklist_completion(
            acct_a.id,
            "daily_commission",
            title="每日委托",
            category="daily",
            completed_cycle_key="2026-12-24",
            is_custom=False,
        )
        assert db.delete_custom_checklist_item(acct_a.id, "daily_commission") is False
        custom = db.add_custom_checklist_item(acct_a.id, title="刷灰姑娘突破本", category="daily")
        assert custom.is_custom is True
        assert db.delete_custom_checklist_item(acct_a.id, custom.task_key) is True
        db.add_custom_checklist_item(acct_a.id, title="打周常首领", category="weekly")
        db.add_custom_checklist_item(acct_b.id, title="二号自定义", category="weekly")

        # 删除账号 A -> 级联清除 A 的全部 v2 附表，B 保持完好
        assert db.delete_account(acct_a.id) is True
        assert db.list_roster_overrides(acct_a.id) == []
        assert db.list_stamina_states(acct_a.id) == {}
        assert db.list_checklist_items(acct_a.id) == []
        assert len(db.list_roster_overrides(acct_b.id)) == 1
        assert len(db.list_stamina_states(acct_b.id)) == 1
        assert len(db.list_checklist_items(acct_b.id)) == 1

        # 3. 恢复早先 v1.0.x 备份 -> 必须校验通过并自动升级至 v2 且保留原始记录
        pre_snap = db.restore_database(v1_backup)
        assert pre_snap.is_file()
        assert db.get_pragma_status()["user_version"] == 2
        restored_acct = db.get_account_by_uid("880001")
        assert restored_acct is not None and restored_acct.id is not None
        assert len(db.list_records(restored_acct.id)) == 1
        assert db.list_roster_overrides(restored_acct.id) == []


# ---------------------------------------------------------------------------
# 2. 图鉴百科聚合引擎与多维筛选
# ---------------------------------------------------------------------------


def test_codex_catalog_aggregation_aliases_overrides_and_filters(tmp_path: Path) -> None:
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "codex_data")
    bundle = load_config_bundle(paths, verify_content_hash=True)

    # 校验内置 20 名公测首发角色百科元数据全部加载且与 items.json 对齐
    assert len(bundle.codex_meta.entries) >= 20
    assert bundle.codex_meta.by_id()["char_ashley"].signature_motive_id == "motive_12053001"

    records = [
        _make_record_model(
            item_id="char_ashley",
            item_name="灰姑娘",
            pulled_at="2026-12-14T08:00:00Z",
        ),
        # 模拟国际服旧记录缺失 item_id，仅凭英文别名 Cynthia II 仍正确归一化聚合
        _make_record_model(
            item_id=None,
            item_name="Cynthia II",
            pulled_at="2026-12-15T09:00:00Z",
        ),
        _make_record_model(
            item_id="char_cynthia_ii",
            item_name="馨西亚二世",
            pulled_at="2026-12-16T10:00:00Z",
        ),
        # 未知物品记录应计入 unmatched_record_count 而非报错
        _make_record_model(
            item_id=None,
            item_name="神秘未收录原型体",
            item_type="unknown",
            rarity=5,
            pulled_at="2026-12-16T11:00:00Z",
        ),
    ]
    overrides = [
        RosterOverride(
            account_id=1,
            item_id="char_detective",
            extra_copies=1,
            source_tag="story",
            note="主线初始自带",
        ),
        RosterOverride(
            account_id=1,
            item_id="char_cynthia_ii",
            extra_copies=1,
            source_tag="event",
            note="活动自选补充",
        ),
    ]

    entries, summary = build_codex_catalog(bundle.items, bundle.codex_meta, records, overrides)
    by_id = {e.item_id: e for e in entries}

    assert summary.unmatched_record_count == 1
    assert summary.owned_items == 3
    assert summary.owned_characters == 3
    assert summary.owned_motives == 0
    assert summary.total_characters >= 20
    assert summary.total_motives >= 10

    cynthia = by_id["char_cynthia_ii"]
    assert cynthia.gacha_count == 2
    assert cynthia.extra_copies == 1
    assert cynthia.total_copies == 3
    assert cynthia.resonance_rank == 2
    assert cynthia.first_obtained_at == "2026-12-15T09:00:00Z"
    assert cynthia.last_obtained_at == "2026-12-16T10:00:00Z"

    detective = by_id["char_detective"]
    assert detective.owned is True
    assert detective.gacha_count == 0
    assert detective.extra_copies == 1
    assert detective.resonance_rank == 0

    # 多维筛选校验
    elements = list_codex_elements(entries)
    assert len(elements) >= 4
    owned_chars = filter_codex_entries(entries, item_type="character", ownership="owned")
    assert {e.item_id for e in owned_chars} == {
        "char_ashley",
        "char_cynthia_ii",
        "char_detective",
    }
    limited_5 = filter_codex_entries(entries, rarity=5, limited_only=True)
    assert any(e.item_id == "char_ashley" for e in limited_5)
    assert all(e.is_limited and e.rarity == 5 for e in limited_5)

    en_hits = filter_codex_entries(entries, query="Cinderella")
    assert any(e.item_id == "char_ashley" for e in en_hits)


# ---------------------------------------------------------------------------
# 3. 双体力池实时推算、溢出预警与服务器时区日/周周期重置
# ---------------------------------------------------------------------------


def test_stamina_projection_exact_math_and_overflow_handling() -> None:
    vitality_rule = StaminaPoolRule(
        pool_key="vitality",
        display_name="活力",
        max_value=240,
        regen_minutes=6,
        stage_cost=30,
        refill_item_name="稳定剂",
        refill_item_amount=60,
        description="日常刷本主力体力",
    )
    free_time_rule = StaminaPoolRule(
        pool_key="free_time",
        display_name="闲暇时间",
        max_value=300,
        regen_minutes=24,
        stage_cost=30,
        refill_item_name="行程表",
        refill_item_amount=60,
        description="城市事务与社交玩法体力",
    )
    now = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

    # 1. 未校准态
    uninit = compute_stamina_projection(
        vitality_rule, None, now_utc=now, server_timezone="Etc/GMT-8"
    )
    assert uninit.has_anchor is False
    assert uninit.current_value == 0
    assert uninit.overflow_warning is False

    # 2. 活力精准推算：锚点 100 经 31 分钟（5 点 + 1 分钟）-> 105，下 1 点 300s，距回满 48540s
    v_state = StaminaPoolState(
        account_id=1,
        pool_key="vitality",
        recorded_value=100,
        recorded_at="2026-12-24T09:29:00Z",
    )
    v_proj = compute_stamina_projection(
        vitality_rule, v_state, now_utc=now, server_timezone="Etc/GMT-8"
    )
    assert v_proj.current_value == 105
    assert v_proj.seconds_to_next_point == 300
    assert v_proj.seconds_to_full == 300 + 134 * 360
    assert v_proj.remaining_stages == 3
    assert v_proj.overflow_warning is False

    # 3. 距回满不足 2 小时触发溢出预警（225/240 仅差 15 点 = 90 分钟 <= 120 分钟）
    near_full = compute_stamina_projection(
        vitality_rule,
        StaminaPoolState(
            account_id=1,
            pool_key="vitality",
            recorded_value=225,
            recorded_at="2026-12-24T10:00:00Z",
        ),
        now_utc=now,
        server_timezone="Etc/GMT-8",
    )
    assert near_full.is_capped is False
    assert near_full.overflow_warning is True
    assert near_full.seconds_to_full == 15 * 360

    # 4. 闲暇时间 24 分钟/点，经过 48 小时自然回满 300 停涨不溢出
    ft_full = compute_stamina_projection(
        free_time_rule,
        StaminaPoolState(
            account_id=1,
            pool_key="free_time",
            recorded_value=200,
            recorded_at="2026-12-22T10:00:00Z",
        ),
        now_utc=now,
        server_timezone="Etc/GMT-8",
    )
    assert ft_full.current_value == 300
    assert ft_full.is_capped is True
    assert ft_full.overflow_warning is True

    # 5. 使用稳定剂超上限（260/240）后保留真实数值且不自然增长
    overcap = compute_stamina_projection(
        vitality_rule,
        StaminaPoolState(
            account_id=1,
            pool_key="vitality",
            recorded_value=260,
            recorded_at="2026-12-24T00:00:00Z",
        ),
        now_utc=now,
        server_timezone="Etc/GMT-8",
    )
    assert overcap.current_value == 260
    assert overcap.is_capped is True
    assert adjust_stamina_value(overcap, -30) == 230
    assert adjust_stamina_value(v_proj, -999) == 0
    assert format_duration_cn(90_061).startswith("1 天 01 小时")


def test_server_timezone_daily_weekly_reset_and_checklist_auto_rollover(tmp_path: Path) -> None:
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "sched_data")
    bundle = load_config_bundle(paths, verify_content_hash=True)
    rules = ServerResetRules(daily_reset_hour=4, daily_reset_minute=0, weekly_reset_weekday=0)

    # 国服 (Etc/GMT-8)：2026-12-21 周一 03:59:59 (= UTC 12-20 19:59:59) 仍在上一天 & 上一周
    before_mon_reset = compute_server_cycles(
        datetime(2026, 12, 20, 19, 59, 59, tzinfo=UTC), "Etc/GMT-8", rules
    )
    after_mon_reset = compute_server_cycles(
        datetime(2026, 12, 20, 20, 0, 0, tzinfo=UTC), "Etc/GMT-8", rules
    )
    assert before_mon_reset.daily_cycle_key == "2026-12-20"
    assert before_mon_reset.seconds_to_daily_reset == 1
    assert before_mon_reset.seconds_to_weekly_reset == 1
    assert after_mon_reset.daily_cycle_key == "2026-12-21"
    assert after_mon_reset.weekly_cycle_key != before_mon_reset.weekly_cycle_key

    # 同一个 UTC 时刻在国服 (UTC+8) 与美服 (America/New_York, UTC-5) 必须各自独立处于不同日周期
    shared_utc = datetime(2026, 12, 24, 21, 0, 0, tzinfo=UTC)  # CN: 12-25 05:00; NY: 12-24 16:00
    cn_cycle = compute_server_cycles(shared_utc, "Etc/GMT-8", rules)
    ny_cycle = compute_server_cycles(shared_utc, "America/New_York", rules)
    assert cn_cycle.daily_cycle_key == "2026-12-25"
    assert ny_cycle.daily_cycle_key == "2026-12-24"

    # 日周清账自动跨期重置校验
    with Database(tmp_path / "chk.db") as db:
        acct = db.create_or_get_account("50001")
        assert acct.id is not None
        db.set_checklist_completion(
            acct.id,
            "daily_active_commissions",
            title="拿满每日活跃奖励 / 城中漫游",
            category="daily",
            completed_cycle_key="2026-12-21",
        )
        db.set_checklist_completion(
            acct.id,
            "weekly_boss_bounty",
            title="完成周常 Boss / 高难赏金清账",
            category="weekly",
            completed_cycle_key=after_mon_reset.weekly_cycle_key,
        )
        stored = db.list_checklist_items(acct.id)

    day1 = {
        x.task_key: x
        for x in evaluate_checklist(
            bundle.schedule.default_tasks,
            stored,
            daily_cycle_key="2026-12-21",
            weekly_cycle_key=after_mon_reset.weekly_cycle_key,
        )
    }
    assert day1["daily_active_commissions"].completed is True
    assert day1["weekly_boss_bounty"].completed is True

    # 次日 04:00 后：日常自动清零重置，周常保持已完成
    day2 = {
        x.task_key: x
        for x in evaluate_checklist(
            bundle.schedule.default_tasks,
            stored,
            daily_cycle_key="2026-12-22",
            weekly_cycle_key=after_mon_reset.weekly_cycle_key,
        )
    }
    assert day2["daily_active_commissions"].completed is False
    assert day2["weekly_boss_bounty"].completed is True

    # 次周一 04:00 后：周常同步自动清零重置
    next_week = {
        x.task_key: x
        for x in evaluate_checklist(
            bundle.schedule.default_tasks,
            stored,
            daily_cycle_key="2026-12-28",
            weekly_cycle_key="2026-W53",
        )
    }
    assert next_week["weekly_boss_bounty"].completed is False


# ---------------------------------------------------------------------------
# 4. 社区数据包白名单热更新 codex_meta.json & schedule.json 与安全拦截
# ---------------------------------------------------------------------------


def test_community_pack_override_for_codex_and_schedule_and_rejection(tmp_path: Path) -> None:
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "pack_data")
    ensure_user_dirs(paths, apply_dacl=False)

    # 1. 合法覆盖包：社区包须声明 data_status='preview'，更新 codex_meta.json 与 schedule.json
    codex_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "data_status": "preview",
        "source": "community-pack-test",
        "verified_at": None,
        "entries": [
            {
                "item_id": "char_ashley",
                "identity": "灰姑娘·社区校准版",
                "element": "燃烧",
                "combat_role": "主力输出",
                "faction": "白银城",
                "obtain_hint": "限时剧目 UP",
                "signature_motive_id": "motive_12053001",
                "summary": "社区包热更新验证成功。",
            }
        ],
    }
    codex_payload["content_hash"] = compute_config_content_hash(codex_payload)

    schedule_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "data_status": "preview",
        "source": "community-pack-test",
        "verified_at": None,
        "reset_rules": {
            "daily_reset_hour": 4,
            "daily_reset_minute": 0,
            "weekly_reset_weekday": 0,
        },
        "stamina_pools": [
            {
                "pool_key": "vitality",
                "display_name": "活力（社区校准）",
                "max_value": 240,
                "regen_minutes": 6,
                "stage_cost": 30,
                "refill_item_name": "稳定剂",
                "refill_item_amount": 60,
                "description": "社区包校准描述",
            }
        ],
        "default_tasks": [
            {
                "task_key": "daily_test",
                "title": "社区定制日常",
                "category": "daily",
                "description": "测试任务",
            }
        ],
    }
    schedule_payload["content_hash"] = compute_config_content_hash(schedule_payload)

    good_zip = tmp_path / "good_v11_pack.zip"
    with zipfile.ZipFile(good_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("codex_meta.json", json.dumps(codex_payload, ensure_ascii=False))
        zf.writestr("schedule.json", json.dumps(schedule_payload, ensure_ascii=False))

    res = import_community_pack(good_zip, paths)
    assert set(res.applied_json_files) == {"codex_meta.json", "schedule.json"}
    assert res.bundle.codex_meta.by_id()["char_ashley"].identity == "灰姑娘·社区校准版"
    assert res.bundle.schedule.stamina_pools[0].display_name == "活力（社区校准）"

    # 1b. 安全红线：未核验社区包擅自伪造 data_status='verified' 必须被拦截
    spoofed_codex = dict(codex_payload)
    spoofed_codex["data_status"] = "verified"
    spoofed_codex["verified_at"] = "2026-12-25T00:00:00Z"
    spoofed_codex["content_hash"] = compute_config_content_hash(spoofed_codex)
    spoofed_zip = tmp_path / "spoofed_verified.zip"
    with zipfile.ZipFile(spoofed_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("codex_meta.json", json.dumps(spoofed_codex, ensure_ascii=False))
    with pytest.raises(CommunityPackSecurityError, match="verified"):
        import_community_pack(spoofed_zip, paths)

    # 2. 非法交叉引用：signature_motive_id 指向角色而非动机 -> 拒绝且保留原配置不受污染
    bad_codex = dict(codex_payload)
    bad_codex["entries"] = [
        {
            "item_id": "char_ashley",
            "identity": "错误专武",
            "element": "燃烧",
            "combat_role": "输出",
            "faction": "白银城",
            "obtain_hint": "UP",
            "signature_motive_id": "char_cynthia_ii",
            "summary": "故意引用角色作专武",
        }
    ]
    bad_codex["content_hash"] = compute_config_content_hash(bad_codex)
    bad_zip = tmp_path / "bad_codex_ref.zip"
    with zipfile.ZipFile(bad_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("codex_meta.json", json.dumps(bad_codex, ensure_ascii=False))

    with pytest.raises(ConfigValidationError, match="非 motive"):
        import_community_pack(bad_zip, paths)

    # 确认线上覆盖目录仍保持此前合法版本
    reloaded = load_config_bundle(paths, verify_content_hash=True)
    assert reloaded.codex_meta.by_id()["char_ashley"].identity == "灰姑娘·社区校准版"

    # 3. 仍严禁社区包挟带 api_profile.json
    evil_zip = tmp_path / "evil_api_profile.zip"
    with zipfile.ZipFile(evil_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("schedule.json", json.dumps(schedule_payload, ensure_ascii=False))
        zf.writestr("api_profile.json", "{}")
    with pytest.raises(CommunityPackSecurityError, match="高敏采集配置"):
        import_community_pack(evil_zip, paths)


# ---------------------------------------------------------------------------
# 5. 双新页面（图鉴百科 + 体力日程）无头 Qt 交互冒烟
# ---------------------------------------------------------------------------


def test_codex_and_schedule_pages_headless_ui_interactions(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "v11_ui_data")
    window = create_main_window(paths=paths, theme_mode="dark", scale_factor=1.0)
    qtbot.addWidget(window)
    window.show()
    window.state.import_demo_records()
    qtbot.wait(30)

    # --- 图鉴百科页交互 ---
    window.navigate_to("codex")
    qtbot.wait(20)
    codex = window.codex_page
    assert codex._summary is not None
    initial_owned = codex._summary.owned_items
    assert initial_owned > 0

    # 选中未持有的角色进行非抽卡补录 -> KPI 收集数 +1 -> 清除补录 -> 恢复原值
    unowned_char = next(e for e in codex._all_entries if e.item_type == "character" and not e.owned)
    codex.select_item(unowned_char.item_id)
    codex.extra_copies_spin.setValue(1)
    codex.override_note_edit.setText("活动签到赠送测试")
    assert codex.save_current_override() is True
    qtbot.wait(15)
    assert codex._summary is not None
    assert codex._summary.owned_items == initial_owned + 1
    assert codex.clear_current_override() is True
    qtbot.wait(15)
    assert codex._summary is not None
    assert codex._summary.owned_items == initial_owned

    # 角色推荐专武一键跳转
    codex.select_item("char_ashley")
    assert codex.jump_sig_motive_btn.isHidden() is False
    codex._on_jump_signature_motive()
    assert codex._selected_item_id == "motive_12053001"

    # --- 体力日程页交互 ---
    window.navigate_to("schedule")
    qtbot.wait(20)
    sched = window.schedule_page
    assert "vitality" in sched._pool_cards
    assert "free_time" in sched._pool_cards

    assert sched.calibrate_stamina_pool("vitality", 120) is True
    assert sched._projections["vitality"].current_value == 120
    assert sched._projections["vitality"].remaining_stages == 4

    assert sched.adjust_stamina_pool("vitality", -30) is True
    assert sched._projections["vitality"].current_value == 90

    assert sched.adjust_stamina_pool("vitality", 60) is True
    assert sched._projections["vitality"].current_value == 150

    # 新增与删除自定义清账项
    sched.custom_title_edit.setText("测试自定义周常")
    sched.custom_cat_combo.setCurrentIndex(1)
    assert sched.add_custom_task_action() is True
    qtbot.wait(15)
    acct = window.state.current_account
    assert acct is not None and acct.id is not None
    customs = [x for x in window.state.db.list_checklist_items(acct.id) if x.is_custom]
    assert len(customs) == 1 and customs[0].title == "测试自定义周常"
    sched._on_delete_custom_task(customs[0].task_key, customs[0].title)
    assert [x for x in window.state.db.list_checklist_items(acct.id) if x.is_custom] == []

    # 深浅主题切换 + R1 PlainText 与无「预览数据」文案回归断言
    window.toggle_theme()
    qtbot.wait(15)
    for page in (codex, sched):
        for lbl in page.findChildren(QLabel):
            assert lbl.textFormat() == Qt.TextFormat.PlainText
            assert "预览数据" not in lbl.text()
    window.toggle_theme()
    window.close()


def test_v11_audit_hardening_tickets_dst_backup_dos_and_sync_guards(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """代码审计回归：弹药名、DST 单调性、备份白名单、社区包上限、更新器防降级与 UI 安全。"""
    import sqlite3
    import sys

    from silver_palace.config_loader import ScheduleConfig
    from silver_palace.gacha.collectors.proxy_collector import _verify_same_user_loopback_peer
    from silver_palace.gacha.stats import plan_pulls
    from silver_palace.models.database import (
        MAX_CUSTOM_CHECKLIST_ITEMS,
        BackupValidationError,
        DatabaseError,
    )
    from silver_palace.models.schema import Account, ChecklistItemState
    from silver_palace.sharing.gacha_card import _sanitize_dossier_nickname
    from silver_palace.ui.safe_text import set_plain_tooltip
    from silver_palace.updater import _PORTABLE_SWAP_PS1_SCRIPT, _extract_asset_semver

    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "audit_v11")
    bundle = load_config_bundle(paths, verify_content_hash=True)

    # 1. 公测 160 晶体/抽 + 四类破幕弹药官方命名
    assert bundle.rules.currency.per_pull == 160
    assert bundle.rules.currency.ticket_name_for("limited_drama") == "审视弹"
    assert bundle.rules.currency.ticket_name_for("limited_monologue") == "解谜弹"
    assert bundle.rules.currency.ticket_name_for("standard_drama") == "演绎弹"
    assert bundle.rules.currency.ticket_name_for("standard_monologue") == "演绎弹"
    assert bundle.rules.currency.ticket_name_for("debut_drama") == "演绎弹"

    # 2. DST 秋季回拨（fold）单调性：America/New_York 2026-11-01 reset=01:30 绝不倒退或卡 0 秒
    dst_rules = ServerResetRules(daily_reset_hour=1, daily_reset_minute=30, weekly_reset_weekday=0)
    c1 = compute_server_cycles(
        datetime(2026, 11, 1, 5, 45, 0, tzinfo=UTC), "America/New_York", dst_rules
    )
    c2 = compute_server_cycles(
        datetime(2026, 11, 1, 6, 15, 0, tzinfo=UTC), "America/New_York", dst_rules
    )
    assert c1.daily_cycle_key == "2026-11-01"
    assert c2.daily_cycle_key == "2026-11-01"
    assert c2.seconds_to_daily_reset > 80_000

    # 3. 备份校验拦截 user_version=1 预置恶意 v2 表；v2 CRUD 拒绝不存在账号且转 DatabaseError
    db_path = tmp_path / "sec_v2.db"
    backups_dir = tmp_path / "sec_backups"
    with Database(db_path, backups_dir=backups_dir, target_version=1) as db1:
        db1.create_or_get_account("70001")
        v1_snap = db1.backup_database(prefix="forged_v1")

    # 往 v1 快照偷偷注入畸形 account_roster_overrides 表
    conn = sqlite3.connect(str(v1_snap))
    try:
        conn.execute("CREATE TABLE account_roster_overrides (bad_col TEXT)")
        conn.commit()
    finally:
        conn.close()

    with Database(db_path, backups_dir=backups_dir) as db:
        before_pre_migs = set(backups_dir.glob("pre_migrate_*"))
        with pytest.raises(BackupValidationError, match="未知表"):
            db.restore_database(v1_snap)
        # 校验恶意恢复拦截未产生任何多余孤儿 pre_migrate_* 文件
        assert set(backups_dir.glob("pre_migrate_*")) == before_pre_migs

        with pytest.raises(DatabaseError, match="账号不存在"):
            db.upsert_roster_override(999999, "char_ashley", extra_copies=1)
        with pytest.raises(DatabaseError, match="账号不存在"):
            db.upsert_stamina_state(999999, "vitality", recorded_value=100)
        with pytest.raises(DatabaseError, match="账号不存在"):
            db.add_custom_checklist_item(999999, title="孤儿任务", category="daily")

        # 空白周期键归 None & 自定义任务上限
        chk_blank = ChecklistItemState(
            account_id=1, task_key="daily_test", title="测试", completed_cycle_key="   "
        )
        assert chk_blank.completed_cycle_key is None
        acct = db.get_account_by_uid("70001")
        assert acct is not None and acct.id is not None
        for idx in range(MAX_CUSTOM_CHECKLIST_ITEMS):
            db.add_custom_checklist_item(acct.id, title=f"任务{idx}", category="daily")
        with pytest.raises(DatabaseError, match="上限"):
            db.add_custom_checklist_item(acct.id, title="超出上限", category="daily")

    # 4. 社区包 schedule.json 防 DoS 上限与保留前缀 custom_ 拦截
    bad_sched_raw: dict[str, Any] = {
        "schema_version": "1.0",
        "data_status": "preview",
        "source": "dos-test",
        "verified_at": None,
        "stamina_pools": [
            {
                "pool_key": "vitality",
                "display_name": "活力",
                "max_value": 240,
                "regen_minutes": 6,
            }
        ],
        "default_tasks": [
            {
                "task_key": "custom_collide",
                "title": "碰撞默认键",
                "category": "daily",
            }
        ],
    }
    bad_sched_raw["content_hash"] = compute_config_content_hash(bad_sched_raw)
    with pytest.raises(ValueError, match="custom_"):
        ScheduleConfig.model_validate(bad_sched_raw)

    # 5. 更新器预发布防降级 & PowerShell 脚本锁定 SP_UPDATE_ROBOCOPY
    assert (
        _extract_asset_semver("SilverPalace-Toolkit-v1.1.0-beta.1-win64-Setup.exe")
        == "1.1.0-beta.1"
    )
    assert _extract_asset_semver("SilverPalace-Toolkit-v1.1.0-win64-Setup.exe") == "1.1.0"
    assert "SP_UPDATE_ROBOCOPY" in _PORTABLE_SWAP_PS1_SCRIPT
    assert "& robocopy.exe" not in _PORTABLE_SWAP_PS1_SCRIPT

    # 6. 战报长图变长掩码 UID 昵称清洗 & 代理 Fail-Closed SID
    acct_masked = Account(id=1, uid="100000001", nickname="侦探 10*****01")
    assert _sanitize_dossier_nickname(acct_masked, hide_uid=True) == "白银侦探"
    if sys.platform == "win32":
        assert _verify_same_user_loopback_peer("127.0.0.1", 12345, 54321, None) is False

    # 7. 新手池满抽规划 remaining_pool_cap 精确暴露 & 向量化 DP 多目标单调性
    debut_done = plan_pulls("debut_drama", bundle.rules, tickets=50, already_pulled=50)
    assert debut_done.remaining_pool_cap == 0
    assert debut_done.hit_probability == 0.0
    p_150 = plan_pulls("limited_drama", bundle.rules, tickets=150, target_copies=2)
    p_200 = plan_pulls("limited_drama", bundle.rules, tickets=200, target_copies=2)
    assert 0.0 < p_150.hit_probability < p_200.hit_probability == 1.0

    # 8. UI Tooltip 安全纯文本 + 动态弹药名切换 + is_sync_busy 全页写库互斥锁
    window = create_main_window(paths=paths, theme_mode="dark", scale_factor=1.0)
    qtbot.addWidget(window)
    window.show()
    window.state.import_demo_records()
    qtbot.wait(20)

    probe_lbl = QLabel(window)
    set_plain_tooltip(probe_lbl, '<b>恶意</b> & <img src="file:///x">')
    assert "&lt;b&gt;恶意&lt;/b&gt;" in probe_lbl.toolTip()
    assert "&amp;" in probe_lbl.toolTip()

    window.analytics_page.select_pool("limited_drama")
    assert "审视弹" in window.analytics_page._tickets_label.text()
    window.analytics_page.select_pool("limited_monologue")
    assert "解谜弹" in window.analytics_page._tickets_label.text()
    window.analytics_page.select_pool("standard_drama")
    assert "演绎弹" in window.analytics_page._tickets_label.text()

    window.state.set_sync_busy(True)
    assert window.codex_page.save_current_override() is False
    assert window.codex_page.clear_current_override() is False
    assert window.schedule_page.calibrate_stamina_pool("vitality", 100) is False
    assert window.schedule_page.add_custom_task_action() is False
    assert window.collector_page.submit_manual_record() is False
    assert window.history_page.undo_last_action() is False
    window.state.set_sync_busy(False)
    window.close()
