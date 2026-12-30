"""Gate 1 数据库测试：user_version 迁移、未来版本拒绝、多账号隔离、撤销、热备份与并发。"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from silver_palace.config_loader import load_config_bundle
from silver_palace.models.database import BackupValidationError, Database, DatabaseError
from silver_palace.models.migrations import (
    DEFAULT_MIGRATIONS,
    DatabaseMigrationError,
    FutureSchemaVersionError,
    MigrationStep,
)
from silver_palace.models.schema import (
    GachaRecordInput,
    LuckSnapshot,
    format_in_server_timezone,
    local_time_to_utc_iso8601,
)
from silver_palace.paths import AppPaths


def _make_record(
    *,
    remote_id: str | None = None,
    pool_type: str = "limited_drama",
    item_id: str | None = "char_arthur_silver",
    item_name: str = "亚瑟·白银",
    item_type: str = "character",
    rarity: int = 5,
    is_rate_up: bool | None = None,
    pulled_at: str = "2026-12-14T03:00:00Z",
    seq_in_batch: int = 0,
    is_manual_override: bool = False,
    raw_payload: dict[str, object] | None = None,
) -> GachaRecordInput:
    return GachaRecordInput(
        remote_id=remote_id,
        pool_type=pool_type,  # type: ignore[arg-type]
        item_id=item_id,
        item_name=item_name,
        item_type=item_type,  # type: ignore[arg-type]
        rarity=rarity,  # type: ignore[arg-type]
        is_rate_up=is_rate_up,
        pulled_at=pulled_at,
        seq_in_batch=seq_in_batch,
        is_manual_override=is_manual_override,
        raw_payload=raw_payload,
    )


# ---------------------------------------------------------------------------
# 1. Schema 初始化、v1 -> v2 迁移、失败回滚与未来版本拒绝（P1-DB-01 / P1-DB-06）
# ---------------------------------------------------------------------------


def test_empty_db_init_and_idempotent_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "silver_palace.db"
    backups_dir = tmp_path / "backups"

    with Database(db_path, backups_dir=backups_dir) as db:
        status = db.get_pragma_status()
        assert status["foreign_keys"] is True
        assert status["journal_mode"] == "wal"
        assert status["user_version"] == 2
        assert status["integrity_ok"] is True
        assert db.migration_result.applied_versions == (1, 2)

    # 重复启动幂等，无多余迁移或备份
    with Database(db_path, backups_dir=backups_dir) as db2:
        assert db2.migration_result.applied_versions == ()
        assert db2.migration_result.pre_migration_backup is None
        assert db2.get_pragma_status()["user_version"] == 2


def test_schema_migration_v1_to_v2_and_failure_rollback(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    backups_dir = tmp_path / "backups"

    # 先以 v1 旧版模式建库并写入数据，真实模拟 v1.0.x 老用户升级路径
    with Database(db_path, backups_dir=backups_dir, target_version=1) as db:
        assert db.get_pragma_status()["user_version"] == 1
        acct = db.create_or_get_account("10001", nickname="初始侦探")
        assert acct.id is not None
        db.insert_records(acct.id, [_make_record(remote_id="1")])

    # 1. 模拟 v1 -> v2 迁移中途失败：必须自动回滚，user_version 仍为 1 且无残余新表
    def _broken_hook(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE should_rollback_table (id INTEGER PRIMARY KEY)")
        raise RuntimeError("模拟 v2 迁移中途失败")

    v1_only_migrations = tuple(m for m in DEFAULT_MIGRATIONS if m.version == 1)
    broken_migrations = (
        *v1_only_migrations,
        MigrationStep(version=2, name="broken_v2", hook=_broken_hook),
    )
    with pytest.raises(DatabaseMigrationError, match="失败并已回滚"):
        Database(db_path, backups_dir=backups_dir, target_version=2, migrations=broken_migrations)

    # 校验迁移前热备份已生成，且主库仍为 v1、原数据完好、回滚表不存在
    pre_backups = list(backups_dir.glob("pre_migrate_v1_to_v2_*.db"))
    assert len(pre_backups) == 1
    with Database(db_path, backups_dir=backups_dir, target_version=1) as db_after_fail:
        assert db_after_fail.get_pragma_status()["user_version"] == 1
        acct_back = db_after_fail.get_account_by_uid("10001")
        assert acct_back is not None and acct_back.id is not None
        assert len(db_after_fail.list_records(acct_back.id)) == 1
        # 确认失败事务中的新表已彻底回滚
        check_conn = sqlite3.connect(str(db_path))
        try:
            tables = {
                r[0]
                for r in check_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            check_conn.close()
        assert "should_rollback_table" not in tables

    # 2. 使用正式内置迁移将真实 v1 老库无损升级至 v2
    with Database(db_path, backups_dir=backups_dir) as db_v2:
        assert db_v2.get_pragma_status()["user_version"] == 2
        assert db_v2.migration_result.applied_versions == (2,)
        assert db_v2.migration_result.pre_migration_backup is not None
        assert db_v2.migration_result.pre_migration_backup.is_file()
        acct_v2 = db_v2.get_account_by_uid("10001")
        assert acct_v2 is not None and acct_v2.id is not None
        assert len(db_v2.list_records(acct_v2.id)) == 1
        assert db_v2.list_roster_overrides(acct_v2.id) == []
        assert db_v2.list_stamina_states(acct_v2.id) == {}
        assert db_v2.list_checklist_items(acct_v2.id) == []

    # 3. 用只支持 v1 的旧版软件打开 v2 库 -> 抛出 FutureSchemaVersionError 拒绝写入
    with pytest.raises(FutureSchemaVersionError) as exc_info:
        Database(db_path, backups_dir=backups_dir, target_version=1)
    assert exc_info.value.found_version == 2
    assert exc_info.value.supported_version == 1

    # 4. 模拟 v2 -> v3 迁移失败亦自动回滚，主库维持 v2 完好
    broken_v3 = (
        *DEFAULT_MIGRATIONS,
        MigrationStep(version=3, name="broken_v3", hook=_broken_hook),
    )
    with pytest.raises(DatabaseMigrationError, match="失败并已回滚"):
        Database(db_path, backups_dir=backups_dir, target_version=3, migrations=broken_v3)
    with Database(db_path, backups_dir=backups_dir) as db_still_v2:
        assert db_still_v2.get_pragma_status()["user_version"] == 2


# ---------------------------------------------------------------------------
# 2. 多账号 record_hash 防碰撞、跨时区展示与规范化 item_id（P1-DB-02 / 03 / 04）
# ---------------------------------------------------------------------------


def test_multi_account_record_hash_isolation_and_idempotency(tmp_path: Path) -> None:
    with Database(tmp_path / "multi.db") as db:
        acct_a = db.create_or_get_account("10001", region="cn", server_timezone="Etc/GMT-8")
        acct_b = db.create_or_get_account("10002", region="cn", server_timezone="Etc/GMT-8")
        acct_global = db.create_or_get_account(
            "10001", region="global", server_timezone="America/New_York"
        )
        assert acct_a.id is not None and acct_b.id is not None and acct_global.id is not None

        # 三个账号写入完全相同的时间/内容/无 remote_id 记录，必须全部成功且互不冲突
        identical = [
            _make_record(
                remote_id=None,
                pulled_at="2026-12-14T02:00:00Z",
                seq_in_batch=0,
                raw_payload={"url": "https://api.example/gacha?authkey=TOPSECRET123&page=1"},
            )
        ]
        res_a = db.insert_records(acct_a.id, identical)
        res_b = db.insert_records(acct_b.id, identical)
        res_g = db.insert_records(acct_global.id, identical)
        assert res_a.inserted_count == 1
        assert res_b.inserted_count == 1
        assert res_g.inserted_count == 1

        # 同账号重复导入必须严格幂等去重
        res_a_dup = db.insert_records(acct_a.id, identical)
        assert res_a_dup.inserted_count == 0
        assert res_a_dup.skipped_count == 1

        # 校验敏感凭据在 raw_payload 落盘前自动脱敏
        recs_a = db.list_records(acct_a.id)
        assert len(recs_a) == 1
        assert recs_a[0].raw_payload is not None
        assert "TOPSECRET123" not in str(recs_a[0].raw_payload)
        assert "[REDACTED]" in str(recs_a[0].raw_payload)

        # 校验跨时区展示严格依赖账号 server_timezone，与本机时区无关
        assert format_in_server_timezone("2026-12-14T02:00:00Z", acct_a.server_timezone) == (
            "2026-12-14 10:00:00"
        )
        assert format_in_server_timezone("2026-12-14T02:00:00Z", acct_global.server_timezone) == (
            "2026-12-13 21:00:00"
        )
        assert local_time_to_utc_iso8601("2026-12-14 10:00:00", "Etc/GMT-8") == (
            "2026-12-14T02:00:00Z"
        )

        # 外键级联删除：删除账号 A 仅清空 A 的记录，不影响 B 与 global
        assert db.delete_account(acct_a.id) is True
        assert db.list_records(acct_a.id) == []
        assert len(db.list_records(acct_b.id)) == 1
        assert len(db.list_records(acct_global.id)) == 1


# ---------------------------------------------------------------------------
# 3. 批量编辑、删除、期数重算（保留手工覆盖）与原子一步撤销（P1-DB-05）
# ---------------------------------------------------------------------------


def test_batch_edit_delete_recalc_and_atomic_undo(tmp_path: Path) -> None:
    paths = AppPaths.create(
        project_root=Path(__file__).resolve().parents[1], data_dir=tmp_path / "data"
    )
    bundle = load_config_bundle(paths)

    with Database(tmp_path / "undo.db") as db:
        acct = db.create_or_get_account("20001")
        assert acct.id is not None

        # 插入两条未标注 banner_id 的记录
        ins = db.insert_records(
            acct.id,
            [
                _make_record(
                    remote_id="501",
                    pool_type="limited_drama",
                    item_id="char_ashley",
                    item_name="灰姑娘",
                    rarity=5,
                    pulled_at="2026-12-15T05:00:00Z",
                    seq_in_batch=0,
                ),
                _make_record(
                    remote_id="502",
                    pool_type="limited_drama",
                    item_id="char_cynthia_ii",
                    item_name="馨西亚二世",
                    rarity=5,
                    pulled_at="2026-12-15T05:00:00Z",
                    seq_in_batch=1,
                ),
            ],
        )
        id1, id2 = ins.inserted_ids

        # 1. 手工修正 id2（自动标记 is_manual_override=True）
        updated_cnt = db.batch_update_records(
            acct.id,
            [id2],
            updates={"banner_id": "custom_manual_banner", "is_rate_up": True},
        )
        assert updated_cnt == 1
        rec2_edited = db.get_records_by_ids(acct.id, [id2])[0]
        assert rec2_edited.is_manual_override is True
        assert rec2_edited.banner_id == "custom_manual_banner"
        assert rec2_edited.is_rate_up is True

        # 2. 按 banners.json 一键重算期数：id1 自动回填，id2 因手工覆盖标记被严格跳过！
        recalc_cnt = db.recalculate_banners(acct.id, bundle.banners)
        assert recalc_cnt == 1
        rec1_after, rec2_after = db.get_records_by_ids(acct.id, [id1, id2])
        assert rec1_after.banner_id == "banner_2026_12_limited_drama_01"
        assert rec1_after.is_rate_up is True
        assert rec2_after.banner_id == "custom_manual_banner"
        assert rec2_after.is_rate_up is True

        # 再次重算完全幂等（0 条变更）
        assert db.recalculate_banners(acct.id, bundle.banners) == 0

        # 3. 撤销重算 -> id1 回到 banner_id=None
        undone_recalc = db.undo_last_edit(acct.id)
        assert undone_recalc is not None and undone_recalc.operation_type == "recalc"
        assert db.get_records_by_ids(acct.id, [id1])[0].banner_id is None

        # 4. 批量删除两条记录 -> 再一步原子撤销精确恢复原 ID 与全部字段
        deleted_cnt = db.batch_delete_records(acct.id, [id1, id2])
        assert deleted_cnt == 2
        assert db.list_records(acct.id) == []

        undone_del = db.undo_last_edit(acct.id)
        assert undone_del is not None and undone_del.operation_type == "delete"
        restored = db.list_records(acct.id)
        assert [r.id for r in restored] == [id1, id2]
        assert restored[1].banner_id == "custom_manual_banner"

        # 5. 继续撤销更早的 batch_update -> id2 恢复为修改前状态
        undone_upd = db.undo_last_edit(acct.id)
        assert undone_upd is not None and undone_upd.operation_type == "update"
        rec2_origin = db.get_records_by_ids(acct.id, [id2])[0]
        assert rec2_origin.banner_id is None
        assert rec2_origin.is_manual_override is False

        # 6. 手动补录支持英文别名规范映射与未知项 unknown 标记，且支持一步撤销
        manual_known = db.add_manual_record(
            acct.id,
            pool_type="limited_drama",
            item_name="Cynthia II",
            rarity=5,
            pulled_at="2026-12-16T00:00:00Z",
            items_config=bundle.items,
        )
        assert manual_known.item_id == "char_cynthia_ii"
        assert manual_known.item_type == "character"
        assert manual_known.source == "manual"

        manual_unknown = db.add_manual_record(
            acct.id,
            pool_type="standard_drama",
            item_name="神秘未收录角色",
            rarity=4,
            pulled_at="2026-12-16T01:00:00Z",
            items_config=bundle.items,
        )
        assert manual_unknown.item_id is None
        assert manual_unknown.item_type == "unknown"
        assert len(db.list_records(acct.id, only_unknown=True)) == 1

        undone_ins = db.undo_last_edit(acct.id)
        assert undone_ins is not None and undone_ins.operation_type == "insert"
        assert db.list_records(acct.id, only_unknown=True) == []


# ---------------------------------------------------------------------------
# 4. SQLite 官方在线热备份、保留上限与带完整性校验的安全恢复（P2-SEC-02）
# ---------------------------------------------------------------------------


def test_online_backup_retention_and_safe_restore(tmp_path: Path) -> None:
    db_path = tmp_path / "main.db"
    backups_dir = tmp_path / "backups"

    with Database(db_path, backups_dir=backups_dir) as db:
        acct = db.create_or_get_account("30001", nickname="快照前")
        assert acct.id is not None
        db.insert_records(acct.id, [_make_record(remote_id="b1")])
        db.set_setting("theme", "dark")

        # 连续热备份 5 次，keep_last=3 仅保留最新 3 份
        created_backups = [db.backup_database(keep_last=3) for _ in range(5)]
        remaining = list(backups_dir.glob("backup_*.db"))
        assert len(remaining) == 3
        good_backup = created_backups[-1]
        assert good_backup.is_file()

        # 修改当前库状态
        db.insert_records(
            acct.id,
            [_make_record(remote_id="b2", pulled_at="2026-12-15T00:00:00Z")],
        )
        db.set_setting("theme", "light")
        assert len(db.list_records(acct.id)) == 2

        # 1. 拒绝损坏的备份文件（原库不受影响）
        corrupt_file = tmp_path / "corrupt.db"
        corrupt_file.write_bytes(b"NOT A REAL SQLITE DATABASE FILE!!!")
        with pytest.raises(BackupValidationError, match=r"损坏|非合法 SQLite"):
            db.restore_database(corrupt_file)
        assert len(db.list_records(acct.id)) == 2

        # 2. 拒绝未来版本备份文件
        future_backup = tmp_path / "future_v99.db"
        f_conn = sqlite3.connect(str(future_backup))
        try:
            f_conn.execute("CREATE TABLE dummy (id INTEGER)")
            f_conn.execute("PRAGMA user_version = 99")
            f_conn.commit()
        finally:
            f_conn.close()
        with pytest.raises(BackupValidationError, match="版本过高"):
            db.restore_database(future_backup)

        # 3. 拒绝缺少必需核心表的 SQLite 文件
        incomplete_backup = tmp_path / "incomplete.db"
        i_conn = sqlite3.connect(str(incomplete_backup))
        try:
            i_conn.execute("CREATE TABLE accounts (id INTEGER)")
            i_conn.execute("PRAGMA user_version = 1")
            i_conn.commit()
        finally:
            i_conn.close()
        with pytest.raises(BackupValidationError, match="缺少必需核心表"):
            db.restore_database(incomplete_backup)

        # 4. 恢复中途异常 -> 自动从恢复前快照回滚，当前库维持 2 条记录与 light 主题
        def _fail_mid_restore() -> None:
            raise RuntimeError("模拟恢复中断")

        with pytest.raises(RuntimeError, match="恢复过程中断并已自动回滚"):
            db.restore_database(good_backup, _post_restore_hook=_fail_mid_restore)
        assert len(db.list_records(acct.id)) == 2
        assert db.get_setting("theme") == "light"

        # 5. 正常安全恢复 -> 精准回到 1 条记录与 dark 主题，并留存 pre_restore 热备份
        pre_snap = db.restore_database(good_backup)
        assert pre_snap.is_file()
        assert len(db.list_records(acct.id)) == 1
        assert db.get_setting("theme") == "dark"

        # 6. 禁止使用当前运行中的主库路径恢复自身
        with pytest.raises(BackupValidationError, match="恢复自身"):
            db.restore_database(db_path)


def test_tricky_unicode_hash_path_and_structured_redaction_and_unknown_recalc(
    tmp_path: Path,
) -> None:
    """自查回归：中文/# 路径、非字符串/带空格凭据脱敏、未知物品重算与更新冲突回滚。"""
    paths = AppPaths.create(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=tmp_path / "白银 #1 %20 测试目录",
    )
    bundle = load_config_bundle(paths)

    with Database(paths.db_path, backups_dir=paths.backups_dir) as db:
        acct = db.create_or_get_account("990001")
        assert acct.id is not None

        # 1. 结构化脱敏：数字/None/带空格的敏感凭据均完整脱敏且保持合法 JSON
        ins = db.insert_records(
            acct.id,
            [
                _make_record(
                    remote_id="u1",
                    pool_type="limited_drama",
                    item_id=None,
                    item_name="未知五星限定候选",
                    item_type="unknown",
                    rarity=5,
                    pulled_at="2026-12-15T05:00:00Z",
                    seq_in_batch=0,
                    raw_payload={
                        "token": 123456,
                        "secret": None,
                        "authorization": "Bearer top secret with spaces",
                        "nested": {
                            "ticket": "tk_999",
                            "note": "https://api.example/x?authkey=LEAKME&page=1",
                        },
                    },
                ),
                _make_record(
                    remote_id="u2",
                    pool_type="limited_drama",
                    item_id="char_ashley",
                    item_name="灰姑娘",
                    item_type="character",
                    rarity=5,
                    pulled_at="2026-12-15T05:00:00Z",
                    seq_in_batch=0,
                ),
            ],
        )
        assert ins.inserted_count == 2
        rec_u1, rec_u2 = db.get_records_by_ids(acct.id, ins.inserted_ids)
        assert rec_u1.raw_payload == {
            "token": "[REDACTED]",
            "secret": "[REDACTED]",
            "authorization": "[REDACTED]",
            "nested": {
                "ticket": "[REDACTED]",
                "note": "https://api.example/x?authkey=[REDACTED]&page=1",
            },
        }

        # 2. 期数重算：未知物品 (item_id=None) 的 is_rate_up 保持 None（绝不擅自猜测）
        db.recalculate_banners(acct.id, bundle.banners)
        rec_u1_after, rec_u2_after = db.get_records_by_ids(acct.id, ins.inserted_ids)
        assert rec_u1_after.banner_id == "banner_2026_12_limited_drama_01"
        assert rec_u1_after.is_rate_up is None
        assert rec_u2_after.banner_id == "banner_2026_12_limited_drama_01"
        assert rec_u2_after.is_rate_up is True

        # 3. 批量修改若撞上同账号重复指纹，应抛出可读中文 DatabaseError 并回滚
        with pytest.raises(DatabaseError, match="约束冲突"):
            db.batch_update_records(
                acct.id,
                [rec_u1.id],
                updates={"item_name": "灰姑娘"},
            )

        # 4. 含中文与 # 的路径热备份与安全恢复均应正常工作
        snap = db.backup_database()
        db.batch_delete_records(acct.id, [rec_u2.id])
        assert len(db.list_records(acct.id)) == 1
        db.restore_database(snap)
        assert len(db.list_records(acct.id)) == 2


# ---------------------------------------------------------------------------
# 5. 多线程并发读写完整性测试与欧非快照持久化（P1-DB-06）
# ---------------------------------------------------------------------------


def test_multithreaded_concurrent_read_write_and_snapshots(tmp_path: Path) -> None:
    with Database(tmp_path / "concurrent.db") as db:
        accounts = [db.create_or_get_account(f"5000{i}", nickname=f"侦探{i}") for i in range(4)]
        errors: list[Exception] = []

        def _worker(worker_idx: int) -> None:
            try:
                acct = accounts[worker_idx % len(accounts)]
                assert acct.id is not None
                batch = [
                    _make_record(
                        remote_id=f"w{worker_idx}_r{j}",
                        pulled_at="2026-12-14T04:00:00Z",
                        seq_in_batch=worker_idx * 100 + j,
                        item_name="煤气灯便笺",
                        item_id="motive_gaslight_memo",
                        item_type="motive",
                        rarity=3,
                    )
                    for j in range(15)
                ]
                db.insert_records(acct.id, batch)
                db.set_setting(f"worker_{worker_idx}", {"ok": True})
                _ = db.list_records(acct.id)
            except Exception as exc:  # pragma: no cover - 断言无异常
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        # 8 个线程均匀分到 4 个账号，每账号 2 * 15 = 30 条记录，零串号零丢失
        for acct in accounts:
            assert acct.id is not None
            recs = db.list_records(acct.id)
            assert len(recs) == 30
            assert all(r.account_id == acct.id for r in recs)

        # 验证 luck_snapshots 读写
        first_acct_id = accounts[0].id
        assert first_acct_id is not None
        saved = db.save_luck_snapshot(
            LuckSnapshot(
                account_id=first_acct_id,
                total_pulls=30,
                composite_score=66.5,
                grade="A",
                title="敏锐破幕特派员",
                seed_used=123456789,
                rules_hash="sha256:test",
                algorithm_version="1.0",
                snapshot_json='{"u_gold": 70.0}',
            )
        )
        assert saved.id is not None
        snaps = db.list_luck_snapshots(first_acct_id)
        assert len(snaps) == 1
        assert snaps[0].seed_used == 123456789


def test_debut_pool_backfill_builder_db_insert_and_atomic_undo(tmp_path: Path) -> None:
    """v1.0.2：新手池临界留档提醒、50 抽/残余抽数快速补录构造、规范映射与一步原子撤销。"""
    from silver_palace.gacha.debut_backfill import (
        build_debut_pool_backfill_records,
        build_debut_pool_notice,
        list_debut_five_star_candidates,
    )

    paths = AppPaths.create(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=tmp_path / "debut_data",
    )
    bundle = load_config_bundle(paths)

    assert build_debut_pool_notice(0) is None
    mid_notice = build_debut_pool_notice(40)
    assert mid_notice is not None and "40/50" in mid_notice and "剩余 10 抽" in mid_notice
    assert build_debut_pool_notice(50) is None

    candidates = list_debut_five_star_candidates(bundle.items)
    assert "馨西亚二世" in candidates

    # 边界校验拦截非法参数
    with pytest.raises(ValueError, match="1～50"):
        build_debut_pool_backfill_records(total_pulls=51, pulled_at_utc="2026-12-16T00:00:00Z")
    with pytest.raises(ValueError, match="四星数量"):
        build_debut_pool_backfill_records(
            total_pulls=10,
            five_star_name="馨西亚二世",
            four_star_count=10,
            pulled_at_utc="2026-12-16T00:00:00Z",
        )

    # 1. 构造 50 抽完整补录（第 38 抽出馨西亚二世 + 5 个 4★ 占位）
    recs = build_debut_pool_backfill_records(
        total_pulls=50,
        pulled_at_utc="2026-12-16T00:00:00Z",
        five_star_name="Cynthia II",
        five_star_pull_index=38,
        four_star_count=5,
        is_estimated_pity=False,
        items_config=bundle.items,
    )
    assert len(recs) == 50
    assert [r.seq_in_batch for r in recs] == list(range(50))
    assert recs[37].rarity == 5
    assert recs[37].item_id == "char_cynthia_ii"
    assert recs[37].item_name == "馨西亚二世"
    assert sum(1 for r in recs if r.rarity == 4) == 5
    assert sum(1 for r in recs if r.rarity == 3) == 44
    assert all(r.pool_type == "debut_drama" and r.is_manual_override for r in recs)

    # 2. 写入数据库并验证一步原子撤销整批 50 条记录
    with Database(paths.db_path, backups_dir=paths.backups_dir) as db:
        acct = db.create_or_get_account("1000211454")
        assert acct.id is not None
        res = db.insert_records(acct.id, recs, record_edit_log=True)
        assert res.inserted_count == 50
        assert res.skipped_count == 0
        assert len(db.list_records(acct.id, pool_type="debut_drama")) == 50

        undone = db.undo_last_edit(acct.id)
        assert undone is not None
        assert undone.affected_count == 50
        assert db.list_records(acct.id, pool_type="debut_drama") == []


def test_duplicate_reimport_backfills_item_id_and_recalc_preserves_rate_up(tmp_path: Path) -> None:
    """回归：旧版入库缺 item_id 时，重新导入可无损回填词典 ID，重算期数不清空官方 UP 标记。"""
    paths = AppPaths.create(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=tmp_path / "data_backfill",
    )
    bundle = load_config_bundle(paths)

    # 词典同步校验：公测实机名称「地下棺椁之谜」与旧别名「地下之棺之谜」均能命中 motive_12043007
    m_live = bundle.items.resolve_item(item_name="地下棺椁之谜")
    m_old = bundle.items.resolve_item(item_name="地下之棺之谜")
    assert m_live is not None and m_live.item_id == "motive_12043007"
    assert m_old is not None and m_old.item_id == "motive_12043007"

    with Database(paths.db_path, backups_dir=paths.backups_dir) as db:
        acct = db.create_or_get_account("77889900")
        assert acct.id is not None

        # 1. 模拟旧版入库：官方 level 已给出准确 is_rate_up（False/True），但 item_id 为 None
        legacy_rows = [
            _make_record(
                remote_id=None,
                pool_type="limited_monologue",
                item_id=None,
                item_name="隐秘齿轮之谜",
                item_type="unknown",
                rarity=5,
                is_rate_up=False,
                pulled_at="2026-12-16T08:00:00Z",
                seq_in_batch=0,
            ),
            _make_record(
                remote_id=None,
                pool_type="limited_monologue",
                item_id=None,
                item_name="石中流火之谜",
                item_type="unknown",
                rarity=5,
                is_rate_up=True,
                pulled_at="2026-12-16T08:05:00Z",
                seq_in_batch=0,
            ),
            _make_record(
                remote_id=None,
                pool_type="limited_monologue",
                item_id=None,
                item_name="未收录神秘武器",
                item_type="unknown",
                rarity=5,
                is_rate_up=False,
                pulled_at="2026-12-16T08:10:00Z",
                seq_in_batch=0,
            ),
        ]
        ins1 = db.insert_records(acct.id, legacy_rows)
        assert ins1.inserted_count == 3

        # 2. 不带词典执行期数重算 -> 未识别物品的官方 is_rate_up=False/True 绝不可被清空为 None
        db.recalculate_banners(acct.id, bundle.banners)
        after_no_dict = {r.item_name: r for r in db.list_records(acct.id)}
        assert after_no_dict["隐秘齿轮之谜"].is_rate_up is False
        assert after_no_dict["石中流火之谜"].is_rate_up is True
        assert after_no_dict["未收录神秘武器"].is_rate_up is False

        # 3. 带词典重算 -> 自动补齐已知武器 item_id / item_type，同时保留官方 is_rate_up
        db.recalculate_banners(acct.id, bundle.banners, items_config=bundle.items)
        after_dict = {r.item_name: r for r in db.list_records(acct.id)}
        assert after_dict["隐秘齿轮之谜"].item_id == "motive_12053003"
        assert after_dict["隐秘齿轮之谜"].item_type == "motive"
        assert after_dict["隐秘齿轮之谜"].is_rate_up is False
        assert after_dict["石中流火之谜"].item_id == "motive_12053001"
        assert after_dict["石中流火之谜"].is_rate_up is True
        assert after_dict["未收录神秘武器"].is_rate_up is False

        # 4. 重复导入（含补齐后的 item_id）-> 跳过重复插入，但自动回填旧库缺失的 item_id / item_type
        ins2 = db.insert_records(
            acct.id,
            [
                _make_record(
                    remote_id=None,
                    pool_type="limited_monologue",
                    item_id=None,
                    item_name="地下棺椁之谜",
                    item_type="unknown",
                    rarity=4,
                    is_rate_up=None,
                    pulled_at="2026-12-16T09:00:00Z",
                    seq_in_batch=0,
                )
            ],
        )
        assert ins2.inserted_count == 1
        reimport = db.insert_records(
            acct.id,
            [
                _make_record(
                    remote_id=None,
                    pool_type="limited_monologue",
                    item_id="motive_12043007",
                    item_name="地下棺椁之谜",
                    item_type="motive",
                    rarity=4,
                    is_rate_up=False,
                    pulled_at="2026-12-16T09:00:00Z",
                    seq_in_batch=0,
                )
            ],
        )
        assert reimport.inserted_count == 0
        assert reimport.skipped_count == 1
        backfilled = {r.item_name: r for r in db.list_records(acct.id)}["地下棺椁之谜"]
        assert backfilled.item_id == "motive_12043007"
        assert backfilled.item_type == "motive"
        assert backfilled.is_rate_up is False
