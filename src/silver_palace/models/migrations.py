"""基于 PRAGMA user_version 的 SQLite 前向 Schema 迁移引擎与迁移前自动在线热备份。"""

from __future__ import annotations

import logging
import os
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from silver_palace.models.schema import redact_sensitive_text

logger = logging.getLogger(__name__)

TARGET_SCHEMA_VERSION: Final[int] = 2
REQUIRED_V1_TABLES: Final[frozenset[str]] = frozenset(
    {
        "accounts",
        "gacha_records",
        "record_edit_history",
        "luck_snapshots",
        "app_settings",
    }
)
REQUIRED_V2_TABLES: Final[frozenset[str]] = REQUIRED_V1_TABLES | frozenset(
    {
        "account_roster_overrides",
        "account_stamina_state",
        "account_checklist_items",
    }
)


class DatabaseMigrationError(RuntimeError):
    """数据库 Schema 迁移失败时抛出。"""


class FutureSchemaVersionError(DatabaseMigrationError):
    """检测到数据库 user_version 高于当前软件支持版本时抛出，拒绝写入与降级。"""

    def __init__(self, found_version: int, supported_version: int) -> None:
        self.found_version = found_version
        self.supported_version = supported_version
        super().__init__(
            f"检测到不支持的未来数据库版本（user_version={found_version}，"
            f"当前软件最高支持版本 {supported_version}）。"
            "为防止数据损坏，已拒绝写入，请升级软件后再打开。"
        )


MigrationHook = Callable[[sqlite3.Connection], None]


@dataclass(frozen=True, slots=True)
class MigrationStep:
    """单个前向迁移步骤定义。"""

    version: int
    name: str
    statements: tuple[str, ...] = ()
    hook: MigrationHook | None = None


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """迁移执行结果摘要。"""

    previous_version: int
    current_version: int
    applied_versions: tuple[int, ...]
    pre_migration_backup: Path | None


V1_DDL_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE accounts (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        uid             TEXT NOT NULL,
        nickname        TEXT NOT NULL DEFAULT '白银侦探',
        region          TEXT NOT NULL DEFAULT 'cn' CHECK(region IN ('cn', 'global')),
        server_timezone TEXT NOT NULL DEFAULT 'Etc/GMT-8',
        created_at      TEXT NOT NULL,
        UNIQUE(uid, region)
    )
    """,
    """
    CREATE TABLE gacha_records (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id         INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        remote_id          TEXT,
        pool_type          TEXT NOT NULL CHECK(pool_type IN (
                               'limited_drama', 'limited_monologue',
                               'standard_drama', 'standard_monologue', 'debut_drama'
                           )),
        banner_id          TEXT,
        item_id            TEXT,
        raw_item_id        TEXT,
        item_name          TEXT NOT NULL
            CHECK(length(trim(item_name)) > 0 AND length(item_name) <= 128),
        item_type          TEXT NOT NULL CHECK(item_type IN ('character', 'motive', 'unknown')),
        rarity             INTEGER NOT NULL CHECK(rarity IN (3, 4, 5)),
        is_rate_up         INTEGER CHECK(is_rate_up IN (0, 1)),
        is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK(is_manual_override IN (0, 1)),
        pulled_at          TEXT NOT NULL,
        source_order       INTEGER,
        seq_in_batch       INTEGER NOT NULL DEFAULT 0 CHECK(seq_in_batch >= 0),
        source_batch_id    TEXT NOT NULL DEFAULT '',
        source_row_index   INTEGER NOT NULL DEFAULT 0 CHECK(source_row_index >= 0),
        mapping_version    TEXT NOT NULL DEFAULT '1.0',
        hash_version       INTEGER NOT NULL DEFAULT 1,
        record_hash        TEXT NOT NULL,
        source             TEXT NOT NULL DEFAULT 'import' CHECK(source IN (
                               'http_cache', 'http_manual_url', 'import', 'manual', 'demo'
                           )),
        raw_payload        TEXT,
        created_at         TEXT NOT NULL,
        UNIQUE(account_id, record_hash)
    )
    """,
    """
    CREATE UNIQUE INDEX idx_records_acct_remote
        ON gacha_records(account_id, remote_id) WHERE remote_id IS NOT NULL
    """,
    """
    CREATE INDEX idx_records_acct_pool_time
        ON gacha_records(account_id, pool_type, pulled_at, seq_in_batch)
    """,
    """
    CREATE INDEX idx_records_acct_item_id
        ON gacha_records(account_id, item_id) WHERE item_id IS NOT NULL
    """,
    """
    CREATE TABLE record_edit_history (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id     INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        operation_type TEXT NOT NULL CHECK(
            operation_type IN ('update', 'delete', 'insert', 'recalc')
        ),
        affected_count INTEGER NOT NULL CHECK(affected_count >= 0),
        before_json    TEXT NOT NULL,
        after_json     TEXT NOT NULL,
        undone         INTEGER NOT NULL DEFAULT 0 CHECK(undone IN (0, 1)),
        created_at     TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_edit_hist_acct_time
        ON record_edit_history(account_id, created_at DESC)
    """,
    """
    CREATE TABLE luck_snapshots (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id        INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        total_pulls       INTEGER NOT NULL CHECK(total_pulls >= 0),
        composite_score   REAL NOT NULL,
        grade             TEXT NOT NULL,
        title             TEXT NOT NULL,
        seed_used         INTEGER NOT NULL,
        rules_hash        TEXT NOT NULL,
        algorithm_version TEXT NOT NULL,
        snapshot_json     TEXT NOT NULL,
        created_at        TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_snapshots_acct_time
        ON luck_snapshots(account_id, created_at)
    """,
    """
    CREATE TABLE app_settings (
        key         TEXT PRIMARY KEY,
        value_json  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )
    """,
)

V2_DDL_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE account_roster_overrides (
        account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        item_id      TEXT NOT NULL
            CHECK(length(trim(item_id)) > 0 AND length(item_id) <= 128),
        extra_copies INTEGER NOT NULL DEFAULT 1
            CHECK(extra_copies >= 0 AND extra_copies <= 99),
        source_tag   TEXT NOT NULL DEFAULT 'event'
            CHECK(source_tag IN ('story', 'event', 'shop', 'manual')),
        note         TEXT NOT NULL DEFAULT '' CHECK(length(note) <= 256),
        updated_at   TEXT NOT NULL,
        PRIMARY KEY (account_id, item_id)
    )
    """,
    """
    CREATE INDEX idx_edit_hist_acct_undone_id
        ON record_edit_history(account_id, undone, id DESC)
    """,
    """
    CREATE TABLE account_stamina_state (
        account_id     INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        pool_key       TEXT NOT NULL
            CHECK(length(trim(pool_key)) > 0 AND length(pool_key) <= 64),
        recorded_value INTEGER NOT NULL
            CHECK(recorded_value >= 0 AND recorded_value <= 9999),
        recorded_at    TEXT NOT NULL,
        updated_at     TEXT NOT NULL,
        PRIMARY KEY (account_id, pool_key)
    )
    """,
    """
    CREATE TABLE account_checklist_items (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id          INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        task_key            TEXT NOT NULL
            CHECK(length(trim(task_key)) > 0 AND length(task_key) <= 128),
        title               TEXT NOT NULL
            CHECK(length(trim(title)) > 0 AND length(title) <= 128),
        category            TEXT NOT NULL CHECK(category IN ('daily', 'weekly')),
        is_custom           INTEGER NOT NULL DEFAULT 0 CHECK(is_custom IN (0, 1)),
        completed_cycle_key TEXT,
        completed_at        TEXT,
        sort_order          INTEGER NOT NULL DEFAULT 0,
        created_at          TEXT NOT NULL,
        UNIQUE(account_id, task_key)
    )
    """,
    """
    CREATE INDEX idx_checklist_acct_cat
        ON account_checklist_items(account_id, category, sort_order, id)
    """,
)

DEFAULT_MIGRATIONS: Final[tuple[MigrationStep, ...]] = (
    MigrationStep(
        version=1,
        name="init_v1_core_schema",
        statements=V1_DDL_STATEMENTS,
    ),
    MigrationStep(
        version=2,
        name="add_v11_codex_and_schedule_tables",
        statements=V2_DDL_STATEMENTS,
    ),
)


def get_user_version(conn: sqlite3.Connection) -> int:
    """读取 SQLite PRAGMA user_version。"""
    row = conn.execute("PRAGMA user_version").fetchone()
    if row is None:
        return 0
    return int(row[0])


def online_backup_sqlite(source_conn: sqlite3.Connection, dest_path: Path) -> Path:
    """使用 SQLite 官方在线备份 API 将数据库快照原子写入 dest_path（绝不直接拷贝 WAL 文件）。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f".{dest_path.name}.{uuid.uuid4().hex}.tmp"
    dst_conn: sqlite3.Connection | None = None
    try:
        dst_conn = sqlite3.connect(str(tmp_path), isolation_level=None)
        source_conn.backup(dst_conn)
        dst_conn.close()
        dst_conn = None
        os.replace(tmp_path, dest_path)
        return dest_path
    except Exception:
        if dst_conn is not None:
            dst_conn.close()
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def run_migrations(
    conn: sqlite3.Connection,
    *,
    db_path: Path,
    backup_dir: Path | None = None,
    target_version: int = TARGET_SCHEMA_VERSION,
    migrations: Sequence[MigrationStep] = DEFAULT_MIGRATIONS,
) -> MigrationResult:
    """按 PRAGMA user_version 执行前向事务迁移。

    - 若 current_version > target_version：抛出 FutureSchemaVersionError，拒绝写入；
    - 若 0 < current_version < target_version：迁移前自动调用在线热备份 API；
    - 迁移全程在显式事务中执行，失败自动回滚并保留原库与脱敏错误日志。
    """
    current_version = get_user_version(conn)
    if current_version > target_version:
        raise FutureSchemaVersionError(current_version, target_version)

    if current_version == target_version:
        return MigrationResult(
            previous_version=current_version,
            current_version=current_version,
            applied_versions=(),
            pre_migration_backup=None,
        )

    pending = sorted(
        (step for step in migrations if current_version < step.version <= target_version),
        key=lambda s: s.version,
    )
    expected_versions = list(range(current_version + 1, target_version + 1))
    actual_versions = [step.version for step in pending]
    if actual_versions != expected_versions:
        raise DatabaseMigrationError(
            f"迁移脚本版本链不完整：期望 {expected_versions}，实际提供 {actual_versions}。"
        )

    pre_backup_path: Path | None = None
    if current_version > 0 and db_path.is_file() and backup_dir is not None:
        ts = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_name = (
            f"pre_migrate_v{current_version}_to_v{target_version}_{ts}_{uuid.uuid4().hex[:8]}.db"
        )
        pre_backup_path = online_backup_sqlite(conn, backup_dir / backup_name)

    applied: list[int] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for step in pending:
            for sql in step.statements:
                conn.execute(sql)
            if step.hook is not None:
                step.hook(conn)
            conn.execute(f"PRAGMA user_version = {int(step.version)}")
            applied.append(step.version)
        conn.execute("COMMIT")
    except Exception as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        safe_msg = redact_sensitive_text(str(exc))
        logger.error("数据库迁移失败并已自动回滚：%s", safe_msg)
        raise DatabaseMigrationError(
            f"数据库从 v{current_version} 迁移至 v{target_version} 失败并已回滚：{safe_msg}"
        ) from exc

    return MigrationResult(
        previous_version=current_version,
        current_version=get_user_version(conn),
        applied_versions=tuple(applied),
        pre_migration_backup=pre_backup_path,
    )
