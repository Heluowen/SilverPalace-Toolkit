"""线程安全 SQLite 管理器：RLock/WAL、多账号隔离、事务化原子一步撤销与官方在线热备份恢复。"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TypeVar

from silver_palace.config_loader import BannersConfig, ItemsConfig
from silver_palace.gacha.collectors.dedup import sort_records_chronologically
from silver_palace.models.migrations import (
    DEFAULT_MIGRATIONS,
    REQUIRED_V1_TABLES,
    REQUIRED_V2_TABLES,
    TARGET_SCHEMA_VERSION,
    DatabaseMigrationError,
    FutureSchemaVersionError,
    MigrationResult,
    MigrationStep,
    get_user_version,
    online_backup_sqlite,
    run_migrations,
)
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    DEFAULT_SERVER_TIMEZONE,
    HASH_VERSION_V1,
    Account,
    ChecklistCategory,
    ChecklistItemState,
    EditHistoryEntry,
    GachaRecord,
    GachaRecordInput,
    LuckSnapshot,
    PoolType,
    RecordSourceType,
    RegionType,
    RosterOverride,
    RosterSourceType,
    StaminaPoolState,
    compute_record_hash,
    normalize_utc_iso8601,
    parse_utc_iso8601,
    redact_sensitive_mapping,
    utc_now_iso8601,
    validate_iana_timezone,
)
from silver_palace.paths import PathSecurityError, is_link_or_junction, reject_unsafe_path

logger = logging.getLogger(__name__)

_TChunk = TypeVar("_TChunk")
_SQLITE_IN_CHUNK_SIZE: Final[int] = 500
MAX_CUSTOM_CHECKLIST_ITEMS: Final[int] = 100
_BACKUP_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_V2_INDEX_NAMES: Final[frozenset[str]] = frozenset(
    {
        "idx_roster_overrides_acct",
        "idx_checklist_acct_cat",
        "idx_edit_hist_acct_undone_id",
    }
)
_VALID_ITEM_TYPES: Final[frozenset[str]] = frozenset({"character", "motive", "unknown"})
_REQUIRED_TABLE_COLUMNS: Final[dict[str, frozenset[str]]] = {
    "accounts": frozenset({"id", "uid", "nickname", "region", "server_timezone", "created_at"}),
    "gacha_records": frozenset(
        {
            "id",
            "account_id",
            "remote_id",
            "pool_type",
            "banner_id",
            "item_id",
            "raw_item_id",
            "item_name",
            "item_type",
            "rarity",
            "is_rate_up",
            "is_manual_override",
            "pulled_at",
            "source_order",
            "seq_in_batch",
            "source_batch_id",
            "source_row_index",
            "mapping_version",
            "hash_version",
            "record_hash",
            "source",
            "raw_payload",
            "created_at",
        }
    ),
    "record_edit_history": frozenset(
        {
            "id",
            "account_id",
            "operation_type",
            "affected_count",
            "before_json",
            "after_json",
            "undone",
            "created_at",
        }
    ),
    "luck_snapshots": frozenset(
        {
            "id",
            "account_id",
            "total_pulls",
            "composite_score",
            "grade",
            "title",
            "seed_used",
            "rules_hash",
            "algorithm_version",
            "snapshot_json",
            "created_at",
        }
    ),
    "app_settings": frozenset({"key", "value_json", "updated_at"}),
}
_REQUIRED_V2_TABLE_COLUMNS: Final[dict[str, frozenset[str]]] = {
    "account_roster_overrides": frozenset(
        {"account_id", "item_id", "extra_copies", "source_tag", "note", "updated_at"}
    ),
    "account_stamina_state": frozenset(
        {"account_id", "pool_key", "recorded_value", "recorded_at", "updated_at"}
    ),
    "account_checklist_items": frozenset(
        {
            "id",
            "account_id",
            "task_key",
            "title",
            "category",
            "is_custom",
            "completed_cycle_key",
            "completed_at",
            "sort_order",
            "created_at",
        }
    ),
}


def _iter_chunks(
    items: Sequence[_TChunk], chunk_size: int = _SQLITE_IN_CHUNK_SIZE
) -> Iterator[Sequence[_TChunk]]:
    """按安全块大小切片，防止 IN (...) 超出 SQLite SQLITE_MAX_VARIABLE_NUMBER（32,766）上限。"""
    for start in range(0, len(items), chunk_size):
        yield items[start : start + chunk_size]


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    """只读打开 SQLite 文件；若只读目录/介质上 WAL 无法建 -shm，则降级以 immutable=1 只读打开。"""
    base_uri = path.as_uri()
    try:
        conn = sqlite3.connect(f"{base_uri}?mode=ro", uri=True, isolation_level=None)
        conn.execute("PRAGMA schema_version").fetchone()
        return conn
    except sqlite3.OperationalError:
        return sqlite3.connect(
            f"{base_uri}?mode=ro&immutable=1",
            uri=True,
            isolation_level=None,
        )


UPDATABLE_RECORD_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "pool_type",
        "banner_id",
        "item_id",
        "raw_item_id",
        "item_name",
        "item_type",
        "rarity",
        "is_rate_up",
        "is_manual_override",
    }
)
HASH_AFFECTING_FIELDS: Final[frozenset[str]] = frozenset({"pool_type", "item_name", "rarity"})


class DatabaseError(RuntimeError):
    """数据库业务读写或恢复校验失败时抛出。"""


class BackupValidationError(DatabaseError):
    """备份文件损坏、缺少核心表或 Schema 版本不兼容时抛出。"""


@dataclass(frozen=True, slots=True)
class InsertRecordsResult:
    """批量插入破幕记录的去重统计摘要。"""

    inserted_count: int
    skipped_count: int
    inserted_ids: tuple[int, ...]


def _row_to_account(row: sqlite3.Row) -> Account:
    return Account(
        id=int(row["id"]),
        uid=str(row["uid"]),
        nickname=str(row["nickname"]),
        region=row["region"],
        server_timezone=str(row["server_timezone"]),
        created_at=str(row["created_at"]),
    )


def _row_to_record_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "account_id": int(row["account_id"]),
        "remote_id": row["remote_id"],
        "pool_type": row["pool_type"],
        "banner_id": row["banner_id"],
        "item_id": row["item_id"],
        "raw_item_id": row["raw_item_id"],
        "item_name": row["item_name"],
        "item_type": row["item_type"],
        "rarity": int(row["rarity"]),
        "is_rate_up": row["is_rate_up"],
        "is_manual_override": int(row["is_manual_override"]),
        "pulled_at": row["pulled_at"],
        "source_order": row["source_order"],
        "seq_in_batch": int(row["seq_in_batch"]),
        "source_batch_id": row["source_batch_id"],
        "source_row_index": int(row["source_row_index"]),
        "mapping_version": row["mapping_version"],
        "hash_version": int(row["hash_version"]),
        "record_hash": row["record_hash"],
        "source": row["source"],
        "raw_payload": row["raw_payload"],
        "created_at": row["created_at"],
    }


def _row_to_gacha_record(row: sqlite3.Row) -> GachaRecord:
    raw_payload_text = row["raw_payload"]
    parsed_payload: dict[str, Any] | None = None
    if isinstance(raw_payload_text, str) and raw_payload_text:
        loaded = json.loads(raw_payload_text)
        if isinstance(loaded, dict):
            parsed_payload = loaded

    is_rate_up_val = row["is_rate_up"]
    return GachaRecord(
        id=int(row["id"]),
        account_id=int(row["account_id"]),
        remote_id=row["remote_id"],
        pool_type=row["pool_type"],
        banner_id=row["banner_id"],
        item_id=row["item_id"],
        raw_item_id=row["raw_item_id"],
        item_name=str(row["item_name"]),
        item_type=row["item_type"],
        rarity=row["rarity"],
        is_rate_up=None if is_rate_up_val is None else bool(is_rate_up_val),
        is_manual_override=bool(row["is_manual_override"]),
        pulled_at=str(row["pulled_at"]),
        source_order=row["source_order"],
        seq_in_batch=int(row["seq_in_batch"]),
        source_batch_id=str(row["source_batch_id"]),
        source_row_index=int(row["source_row_index"]),
        mapping_version=str(row["mapping_version"]),
        hash_version=int(row["hash_version"]),
        record_hash=str(row["record_hash"]),
        source=row["source"],
        raw_payload=parsed_payload,
        created_at=str(row["created_at"]),
    )


def _row_to_edit_entry(row: sqlite3.Row) -> EditHistoryEntry:
    return EditHistoryEntry(
        id=int(row["id"]),
        account_id=int(row["account_id"]),
        operation_type=row["operation_type"],
        affected_count=int(row["affected_count"]),
        before_json=str(row["before_json"]),
        after_json=str(row["after_json"]),
        undone=bool(row["undone"]),
        created_at=str(row["created_at"]),
    )


def _serialize_raw_payload(payload: dict[str, Any] | None) -> str | None:
    if payload is None:
        return None
    safe_obj = redact_sensitive_mapping(payload)
    return json.dumps(safe_obj, ensure_ascii=False, sort_keys=True)


class Database:
    """线程安全本地 SQLite 管理器（全部写操作统一经 RLock 与事务边界执行）。"""

    def __init__(
        self,
        db_path: Path,
        *,
        backups_dir: Path | None = None,
        target_version: int = TARGET_SCHEMA_VERSION,
        migrations: Sequence[MigrationStep] = DEFAULT_MIGRATIONS,
    ) -> None:
        safe_db_path = reject_unsafe_path(db_path, allow_missing=True).resolve()
        safe_db_path.parent.mkdir(parents=True, exist_ok=True)
        safe_backups_dir: Path | None
        if backups_dir is not None:
            resolved_backups = reject_unsafe_path(backups_dir, allow_missing=True).resolve()
            resolved_backups.mkdir(parents=True, exist_ok=True)
            safe_backups_dir = resolved_backups
        else:
            safe_backups_dir = None

        self._db_path = safe_db_path
        self._backups_dir = safe_backups_dir
        self._target_version = target_version
        self._migrations = tuple(migrations)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._closed = False

        # 先以只读/零写副作用方式检测未来版本（严禁对未来版本执行 WAL 切换或任何写操作）
        if self._db_path.is_file() and self._db_path.stat().st_size > 0:
            probe_conn = _open_sqlite_readonly(self._db_path)
            try:
                existing_version = get_user_version(probe_conn)
            finally:
                probe_conn.close()
            if existing_version > self._target_version:
                raise FutureSchemaVersionError(existing_version, self._target_version)

        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row

        try:
            self._configure_pragmas()
            self._migration_result = run_migrations(
                self._conn,
                db_path=self._db_path,
                backup_dir=self._backups_dir,
                target_version=self._target_version,
                migrations=self._migrations,
            )
        except Exception:
            self._conn.close()
            self._closed = True
            raise

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def migration_result(self) -> MigrationResult:
        return self._migration_result

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError("数据库连接已关闭。")

    def close(self) -> None:
        """线程安全关闭数据库连接。"""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """对外暴露的受 RLock 保护统一事务上下文（供跨账号批量原子导入等组合操作使用）。"""
        with self._transaction() as conn:
            yield conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """受 RLock 保护的统一事务入口（支持 SAVEPOINT、BaseException 与 COMMIT 失败回滚）。"""
        with self._lock:
            self._ensure_open()
            is_outer = self._tx_depth == 0
            savepoint_name = f"sp_{self._tx_depth}"
            if is_outer:
                self._conn.execute("BEGIN IMMEDIATE")
            else:
                self._conn.execute(f"SAVEPOINT {savepoint_name}")
            self._tx_depth += 1
            try:
                yield self._conn
            except BaseException:
                self._tx_depth -= 1
                if is_outer:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                elif self._conn.in_transaction:
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
                    self._conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
                raise
            else:
                self._tx_depth -= 1
                if is_outer:
                    try:
                        self._conn.execute("COMMIT")
                    except BaseException:
                        if self._conn.in_transaction:
                            self._conn.execute("ROLLBACK")
                        raise
                elif self._conn.in_transaction:
                    self._conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")

    def get_pragma_status(self) -> dict[str, Any]:
        """返回关键完整性与并发 PRAGMA 状态（供健康检查与测试验证）。"""
        with self._lock:
            self._ensure_open()
            fk = int(self._conn.execute("PRAGMA foreign_keys").fetchone()[0])
            jm = str(self._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            uv = get_user_version(self._conn)
            integrity = str(self._conn.execute("PRAGMA integrity_check").fetchone()[0]).lower()
            return {
                "foreign_keys": fk == 1,
                "journal_mode": jm,
                "user_version": uv,
                "integrity_ok": integrity == "ok",
            }

    # ------------------------------------------------------------------
    # 多账号 CRUD（强隔离）
    # ------------------------------------------------------------------

    def create_or_get_account(
        self,
        uid: str,
        *,
        region: RegionType = "cn",
        nickname: str = "白银侦探",
        server_timezone: str = DEFAULT_SERVER_TIMEZONE,
    ) -> Account:
        """创建或获取指定 (uid, region) 的账号档案。"""
        candidate = Account(
            uid=uid,
            region=region,
            nickname=nickname,
            server_timezone=server_timezone,
        )
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE uid = ? AND region = ?",
                (candidate.uid, candidate.region),
            ).fetchone()
            if row is not None:
                return _row_to_account(row)

            cur = conn.execute(
                """
                INSERT INTO accounts (uid, nickname, region, server_timezone, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    candidate.uid,
                    candidate.nickname,
                    candidate.region,
                    candidate.server_timezone,
                    candidate.created_at,
                ),
            )
            account_id = int(cur.lastrowid or 0)
            created = conn.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            if created is None:
                raise DatabaseError(f"创建账号后无法读取记录：id={account_id}")
            return _row_to_account(created)

    def get_account(self, account_id: int) -> Account | None:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            return None if row is None else _row_to_account(row)

    def get_account_by_uid(self, uid: str, *, region: RegionType = "cn") -> Account | None:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE uid = ? AND region = ?",
                (uid.strip(), region),
            ).fetchone()
            return None if row is None else _row_to_account(row)

    def list_accounts(self) -> list[Account]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()
            return [_row_to_account(r) for r in rows]

    def update_account(
        self,
        account_id: int,
        *,
        nickname: str | None = None,
        server_timezone: str | None = None,
    ) -> Account:
        with self._transaction() as conn:
            existing = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if existing is None:
                raise DatabaseError(f"账号不存在：id={account_id}")

            new_nickname = existing["nickname"] if nickname is None else nickname.strip()
            if not new_nickname:
                raise DatabaseError("账号昵称不能为空。")
            new_tz = (
                existing["server_timezone"]
                if server_timezone is None
                else validate_iana_timezone(server_timezone)
            )
            conn.execute(
                "UPDATE accounts SET nickname = ?, server_timezone = ? WHERE id = ?",
                (new_nickname, new_tz, account_id),
            )
            updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if updated is None:
                raise DatabaseError(f"更新账号后无法读取记录：id={account_id}")
            return _row_to_account(updated)

    def delete_account(self, account_id: int) -> bool:
        with self._transaction() as conn:
            cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # 破幕记录写入、查询与手动补录
    # ------------------------------------------------------------------

    def insert_records(
        self,
        account_id: int,
        records: Sequence[GachaRecordInput],
        *,
        record_edit_log: bool = False,
    ) -> InsertRecordsResult:
        """向指定账号批量写入破幕记录（表级账号内幂等去重，跨账号零碰撞）。"""
        if not records:
            return InsertRecordsResult(inserted_count=0, skipped_count=0, inserted_ids=())

        with self._transaction() as conn:
            acct_row = conn.execute(
                "SELECT id, uid, region FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            if acct_row is None:
                raise DatabaseError(f"目标账号不存在：account_id={account_id}")

            uid = str(acct_row["uid"])
            region = str(acct_row["region"])

            existing_by_hash: dict[str, dict[str, Any]] = {}
            existing_by_remote: dict[str, dict[str, Any]] = {}
            for r in conn.execute(
                """
                SELECT id, record_hash, remote_id, item_id, item_type,
                       is_rate_up, is_manual_override, mapping_version
                FROM gacha_records
                WHERE account_id = ?
                """,
                (account_id,),
            ).fetchall():
                meta = {
                    "id": int(r["id"]),
                    "remote_id": r["remote_id"],
                    "item_id": r["item_id"],
                    "item_type": str(r["item_type"]),
                    "is_rate_up": r["is_rate_up"],
                    "is_manual_override": int(r["is_manual_override"]),
                    "mapping_version": str(r["mapping_version"]),
                }
                existing_by_hash[str(r["record_hash"])] = meta
                if r["remote_id"] is not None:
                    existing_by_remote[str(r["remote_id"])] = meta

            inserted_ids: list[int] = []
            skipped = 0
            now_utc = utc_now_iso8601()

            for rec in records:
                effective_seq = rec.seq_in_batch
                dup_meta: dict[str, Any] | None = None

                # 优先按官方 remote_id 判重；若 remote_id 确系不同但 record_hash 碰撞，
                # 递增 seq_in_batch 避免静默吞掉同秒同名记录
                if rec.remote_id is not None:
                    dup_meta = existing_by_remote.get(rec.remote_id)

                record_hash = compute_record_hash(
                    uid=uid,
                    region=region,
                    pool_type=rec.pool_type,
                    pulled_at=rec.pulled_at,
                    seq_in_batch=effective_seq,
                    item_name=rec.item_name,
                    rarity=rec.rarity,
                    hash_version=HASH_VERSION_V1,
                )

                if dup_meta is None:
                    hash_hit = existing_by_hash.get(record_hash)
                    if hash_hit is not None:
                        if rec.remote_id is not None and hash_hit["remote_id"] is not None:
                            # 不同官方 remote_id 绝非重复，分配空闲 seq_in_batch 避免指纹撞车
                            while record_hash in existing_by_hash:
                                effective_seq += 1
                                record_hash = compute_record_hash(
                                    uid=uid,
                                    region=region,
                                    pool_type=rec.pool_type,
                                    pulled_at=rec.pulled_at,
                                    seq_in_batch=effective_seq,
                                    item_name=rec.item_name,
                                    rarity=rec.rarity,
                                    hash_version=HASH_VERSION_V1,
                                )
                        else:
                            dup_meta = hash_hit

                if dup_meta is not None:
                    # 旧版升级后重新同步/导入同记录时，无损回填之前缺失的规范字段
                    if dup_meta["is_manual_override"] == 0:
                        new_remote_id = (
                            rec.remote_id
                            if dup_meta["remote_id"] is None and rec.remote_id is not None
                            else dup_meta["remote_id"]
                        )
                        new_item_id = (
                            rec.item_id
                            if dup_meta["item_id"] is None and rec.item_id is not None
                            else dup_meta["item_id"]
                        )
                        new_item_type = (
                            rec.item_type
                            if dup_meta["item_type"] == "unknown" and rec.item_type != "unknown"
                            else dup_meta["item_type"]
                        )
                        new_is_rate_up = (
                            int(rec.is_rate_up)
                            if dup_meta["is_rate_up"] is None and rec.is_rate_up is not None
                            else dup_meta["is_rate_up"]
                        )
                        new_map_ver = (
                            rec.mapping_version
                            if new_item_id != dup_meta["item_id"]
                            else dup_meta["mapping_version"]
                        )
                        if (
                            new_remote_id != dup_meta["remote_id"]
                            or new_item_id != dup_meta["item_id"]
                            or new_item_type != dup_meta["item_type"]
                            or new_is_rate_up != dup_meta["is_rate_up"]
                        ):
                            conn.execute(
                                """
                                UPDATE gacha_records
                                SET remote_id = ?, item_id = ?, item_type = ?,
                                    is_rate_up = ?, mapping_version = ?
                                WHERE id = ? AND account_id = ?
                                """,
                                (
                                    new_remote_id,
                                    new_item_id,
                                    new_item_type,
                                    new_is_rate_up,
                                    new_map_ver,
                                    dup_meta["id"],
                                    account_id,
                                ),
                            )
                            dup_meta["remote_id"] = new_remote_id
                            dup_meta["item_id"] = new_item_id
                            dup_meta["item_type"] = new_item_type
                            dup_meta["is_rate_up"] = new_is_rate_up
                            dup_meta["mapping_version"] = new_map_ver
                            if new_remote_id is not None:
                                existing_by_remote[str(new_remote_id)] = dup_meta
                    skipped += 1
                    continue

                is_rate_up_db = None if rec.is_rate_up is None else int(rec.is_rate_up)
                cur = conn.execute(
                    """
                    INSERT INTO gacha_records (
                        account_id, remote_id, pool_type, banner_id, item_id, raw_item_id,
                        item_name, item_type, rarity, is_rate_up, is_manual_override,
                        pulled_at, source_order, seq_in_batch, source_batch_id,
                        source_row_index, mapping_version, hash_version, record_hash,
                        source, raw_payload, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        rec.remote_id,
                        rec.pool_type,
                        rec.banner_id,
                        rec.item_id,
                        rec.raw_item_id,
                        rec.item_name,
                        rec.item_type,
                        rec.rarity,
                        is_rate_up_db,
                        int(rec.is_manual_override),
                        rec.pulled_at,
                        rec.source_order,
                        effective_seq,
                        rec.source_batch_id,
                        rec.source_row_index,
                        rec.mapping_version,
                        HASH_VERSION_V1,
                        record_hash,
                        rec.source,
                        _serialize_raw_payload(rec.raw_payload),
                        now_utc,
                    ),
                )
                new_id = int(cur.lastrowid or 0)
                inserted_ids.append(new_id)
                new_meta = {
                    "id": new_id,
                    "remote_id": rec.remote_id,
                    "item_id": rec.item_id,
                    "item_type": rec.item_type,
                    "is_rate_up": is_rate_up_db,
                    "is_manual_override": int(rec.is_manual_override),
                    "mapping_version": rec.mapping_version,
                }
                existing_by_hash[record_hash] = new_meta
                if rec.remote_id is not None:
                    existing_by_remote[rec.remote_id] = new_meta

            if record_edit_log and inserted_ids:
                after_rows: list[dict[str, Any]] = []
                for id_chunk in _iter_chunks(inserted_ids):
                    placeholders = ",".join("?" for _ in id_chunk)
                    after_rows.extend(
                        _row_to_record_dict(r)
                        for r in conn.execute(
                            f"SELECT * FROM gacha_records WHERE id IN ({placeholders})"  # noqa: S608
                            " ORDER BY id ASC",
                            list(id_chunk),
                        ).fetchall()
                    )
                after_rows.sort(key=lambda item: int(item["id"]))
                conn.execute(
                    """
                    INSERT INTO record_edit_history (
                        account_id, operation_type, affected_count,
                        before_json, after_json, undone, created_at
                    ) VALUES (?, 'insert', ?, '[]', ?, 0, ?)
                    """,
                    (
                        account_id,
                        len(inserted_ids),
                        json.dumps(after_rows, ensure_ascii=False),
                        now_utc,
                    ),
                )

            return InsertRecordsResult(
                inserted_count=len(inserted_ids),
                skipped_count=skipped,
                inserted_ids=tuple(inserted_ids),
            )

    def get_next_seq_in_batch(self, account_id: int, pool_type: PoolType, pulled_at: str) -> int:
        """查询同账号同卡池同秒已占用的最大 seq_in_batch + 1，用于手动/新手池补录防碰撞。"""
        pulled_utc = normalize_utc_iso8601(pulled_at)
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                """
                SELECT MAX(seq_in_batch) FROM gacha_records
                WHERE account_id = ? AND pool_type = ? AND pulled_at = ?
                """,
                (account_id, pool_type, pulled_utc),
            ).fetchone()
            if row is None or row[0] is None:
                return 0
            return int(row[0]) + 1

    def add_manual_record(
        self,
        account_id: int,
        *,
        pool_type: PoolType,
        item_name: str,
        rarity: int,
        pulled_at: str,
        items_config: ItemsConfig | None = None,
        banner_id: str | None = None,
        is_rate_up: bool | None = None,
        seq_in_batch: int | None = None,
        remote_id: str | None = None,
    ) -> GachaRecord:
        """手动补录单条破幕记录（自动分配同秒递增序号、规范化 item_id 并记录可撤销日志）。"""
        if rarity not in (3, 4, 5):
            raise DatabaseError(f"非法的稀有度：{rarity}（仅支持 3/4/5）")

        resolved_item_id: str | None = None
        resolved_item_type: str = "unknown"
        mapping_version = "manual"
        if items_config is not None:
            matched = items_config.resolve_item(item_name=item_name)
            if matched is not None:
                resolved_item_id = matched.item_id
                resolved_item_type = matched.item_type
                mapping_version = items_config.content_hash

        pulled_utc = normalize_utc_iso8601(pulled_at)
        effective_seq = (
            self.get_next_seq_in_batch(account_id, pool_type, pulled_utc)
            if seq_in_batch is None
            else int(seq_in_batch)
        )
        batch_id = f"manual_{uuid.uuid4().hex[:12]}"
        record_input = GachaRecordInput(
            remote_id=remote_id,
            pool_type=pool_type,
            banner_id=banner_id,
            item_id=resolved_item_id,
            item_name=item_name,
            item_type=resolved_item_type,  # type: ignore[arg-type]
            rarity=rarity,  # type: ignore[arg-type]
            is_rate_up=is_rate_up,
            is_manual_override=True,
            pulled_at=pulled_utc,
            seq_in_batch=effective_seq,
            source_batch_id=batch_id,
            source_row_index=0,
            mapping_version=mapping_version,
            source="manual",
        )
        result = self.insert_records(account_id, [record_input], record_edit_log=True)
        if not result.inserted_ids:
            raise DatabaseError("手动补录记录与已有记录完全重复，未重复写入。")

        records = self.get_records_by_ids(account_id, result.inserted_ids)
        if len(records) != 1:
            raise DatabaseError("手动补录写入后未能读取唯一记录。")
        return records[0]

    def get_records_by_ids(self, account_id: int, record_ids: Sequence[int]) -> list[GachaRecord]:
        if not record_ids:
            return []
        with self._lock:
            self._ensure_open()
            rows: list[sqlite3.Row] = []
            for id_chunk in _iter_chunks(record_ids):
                placeholders = ",".join("?" for _ in id_chunk)
                rows.extend(
                    self._conn.execute(
                        f"""
                        SELECT * FROM gacha_records
                        WHERE account_id = ? AND id IN ({placeholders})
                        ORDER BY id ASC
                        """,  # noqa: S608
                        [account_id, *id_chunk],
                    ).fetchall()
                )
            rows.sort(key=lambda r: int(r["id"]))
            return [_row_to_gacha_record(r) for r in rows]

    def list_records(
        self,
        account_id: int,
        *,
        pool_type: PoolType | None = None,
        rarity: int | None = None,
        source: RecordSourceType | None = None,
        only_unknown: bool = False,
    ) -> list[GachaRecord]:
        """查询指定账号的破幕记录列表（支持多条件筛选）。"""
        clauses = ["account_id = ?"]
        params: list[Any] = [account_id]
        if pool_type is not None:
            clauses.append("pool_type = ?")
            params.append(pool_type)
        if rarity is not None:
            clauses.append("rarity = ?")
            params.append(rarity)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if only_unknown:
            clauses.append("(item_id IS NULL OR item_type = 'unknown')")

        where_sql = " AND ".join(clauses)
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                f"SELECT * FROM gacha_records WHERE {where_sql}",  # noqa: S608
                params,
            ).fetchall()
            # 统一应用四级确定性定序（确保纯数字 remote_id 按整数数值比较："99" < "100"）
            return sort_records_chronologically([_row_to_gacha_record(r) for r in rows])

    # ------------------------------------------------------------------
    # 批量修改、删除、期数重算与事务化原子一步撤销（P1-DB-05）
    # ------------------------------------------------------------------

    def batch_update_records(
        self,
        account_id: int,
        record_ids: Sequence[int],
        *,
        updates: dict[str, Any],
        mark_manual_override: bool = True,
    ) -> int:
        """在单事务内批量修改记录并写入操作快照，支持原子一步撤销。"""
        if not record_ids or not updates:
            return 0

        illegal = set(updates) - UPDATABLE_RECORD_FIELDS
        if illegal:
            raise DatabaseError(f"包含不允许批量修改的字段：{sorted(illegal)}")

        # 写库前严格校验全部更新字段合法性，杜绝写入非法空/超长 item_name 锁死账号读取
        normalized_updates: dict[str, Any] = {}
        for key, val in updates.items():
            if key == "item_name":
                if not isinstance(val, str):
                    raise DatabaseError("item_name 必须为非空字符串。")
                cleaned_name = val.strip()
                if not cleaned_name or len(cleaned_name) > 128:
                    raise DatabaseError("item_name 不能为空且长度不可超过 128 个字符。")
                normalized_updates[key] = cleaned_name
            elif key == "pool_type":
                if val not in ALL_POOL_TYPES:
                    raise DatabaseError(f"非法的 pool_type：'{val}'")
                normalized_updates[key] = val
            elif key == "item_type":
                if val not in _VALID_ITEM_TYPES:
                    raise DatabaseError(f"非法的 item_type：'{val}'")
                normalized_updates[key] = val
            elif key == "rarity":
                if isinstance(val, bool) or val not in (3, 4, 5):
                    raise DatabaseError(f"非法的 rarity：'{val}'（仅支持 3/4/5）")
                normalized_updates[key] = int(val)
            elif key in ("banner_id", "item_id", "raw_item_id"):
                if val is None:
                    normalized_updates[key] = None
                elif isinstance(val, str):
                    cleaned_opt = val.strip()
                    normalized_updates[key] = cleaned_opt or None
                else:
                    raise DatabaseError(f"字段 '{key}' 必须为字符串或 None。")
            elif key == "is_rate_up":
                normalized_updates[key] = None if val is None else int(bool(val))
            elif key == "is_manual_override":
                normalized_updates[key] = int(bool(val))

        unique_ids = list(dict.fromkeys(int(rid) for rid in record_ids))

        with self._transaction() as conn:
            acct_row = conn.execute(
                "SELECT uid, region FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            if acct_row is None:
                raise DatabaseError(f"账号不存在：account_id={account_id}")
            uid = str(acct_row["uid"])
            region = str(acct_row["region"])

            before_raw_rows: list[sqlite3.Row] = []
            for id_chunk in _iter_chunks(unique_ids):
                placeholders = ",".join("?" for _ in id_chunk)
                before_raw_rows.extend(
                    conn.execute(
                        f"""
                        SELECT * FROM gacha_records
                        WHERE account_id = ? AND id IN ({placeholders})
                        ORDER BY id ASC
                        """,  # noqa: S608
                        [account_id, *id_chunk],
                    ).fetchall()
                )
            if not before_raw_rows:
                return 0
            before_raw_rows.sort(key=lambda r: int(r["id"]))

            before_snapshots = [_row_to_record_dict(r) for r in before_raw_rows]
            recompute_hash = bool(set(normalized_updates) & HASH_AFFECTING_FIELDS)

            for row_dict in before_snapshots:
                merged = dict(row_dict)
                merged.update(normalized_updates)

                if mark_manual_override and "is_manual_override" not in normalized_updates:
                    merged["is_manual_override"] = 1

                if recompute_hash:
                    merged["record_hash"] = compute_record_hash(
                        uid=uid,
                        region=region,
                        pool_type=str(merged["pool_type"]),
                        pulled_at=str(merged["pulled_at"]),
                        seq_in_batch=int(merged["seq_in_batch"]),
                        item_name=str(merged["item_name"]),
                        rarity=int(merged["rarity"]),
                        hash_version=int(merged["hash_version"]),
                    )

                try:
                    conn.execute(
                        """
                        UPDATE gacha_records
                        SET pool_type = ?, banner_id = ?, item_id = ?, raw_item_id = ?,
                            item_name = ?, item_type = ?, rarity = ?, is_rate_up = ?,
                            is_manual_override = ?, record_hash = ?
                        WHERE id = ? AND account_id = ?
                        """,
                        (
                            merged["pool_type"],
                            merged["banner_id"],
                            merged["item_id"],
                            merged["raw_item_id"],
                            merged["item_name"],
                            merged["item_type"],
                            merged["rarity"],
                            merged["is_rate_up"],
                            merged["is_manual_override"],
                            merged["record_hash"],
                            merged["id"],
                            account_id,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise DatabaseError(
                        f"批量修改导致记录约束冲突（可能与同账号已有记录重复）：{exc}"
                    ) from exc

            after_snapshots: list[dict[str, Any]] = []
            for id_chunk in _iter_chunks(unique_ids):
                placeholders = ",".join("?" for _ in id_chunk)
                after_snapshots.extend(
                    _row_to_record_dict(r)
                    for r in conn.execute(
                        f"""
                        SELECT * FROM gacha_records
                        WHERE account_id = ? AND id IN ({placeholders})
                        ORDER BY id ASC
                        """,  # noqa: S608
                        [account_id, *id_chunk],
                    ).fetchall()
                )
            after_snapshots.sort(key=lambda item: int(item["id"]))
            conn.execute(
                """
                INSERT INTO record_edit_history (
                    account_id, operation_type, affected_count,
                    before_json, after_json, undone, created_at
                ) VALUES (?, 'update', ?, ?, ?, 0, ?)
                """,
                (
                    account_id,
                    len(before_snapshots),
                    json.dumps(before_snapshots, ensure_ascii=False),
                    json.dumps(after_snapshots, ensure_ascii=False),
                    utc_now_iso8601(),
                ),
            )
            return len(before_snapshots)

    def batch_delete_records(self, account_id: int, record_ids: Sequence[int]) -> int:
        """在单事务内批量删除记录并写入完整撤销快照，支持原子一步撤销。"""
        if not record_ids:
            return 0
        unique_ids = list(dict.fromkeys(int(rid) for rid in record_ids))
        with self._transaction() as conn:
            before_raw_rows: list[sqlite3.Row] = []
            for id_chunk in _iter_chunks(unique_ids):
                placeholders = ",".join("?" for _ in id_chunk)
                before_raw_rows.extend(
                    conn.execute(
                        f"""
                        SELECT * FROM gacha_records
                        WHERE account_id = ? AND id IN ({placeholders})
                        ORDER BY id ASC
                        """,  # noqa: S608
                        [account_id, *id_chunk],
                    ).fetchall()
                )
            if not before_raw_rows:
                return 0
            before_raw_rows.sort(key=lambda r: int(r["id"]))

            before_snapshots = [_row_to_record_dict(r) for r in before_raw_rows]
            for id_chunk in _iter_chunks(unique_ids):
                placeholders = ",".join("?" for _ in id_chunk)
                conn.execute(
                    f"DELETE FROM gacha_records WHERE account_id = ? AND id IN ({placeholders})",  # noqa: S608
                    [account_id, *id_chunk],
                )
            conn.execute(
                """
                INSERT INTO record_edit_history (
                    account_id, operation_type, affected_count,
                    before_json, after_json, undone, created_at
                ) VALUES (?, 'delete', ?, ?, '[]', 0, ?)
                """,
                (
                    account_id,
                    len(before_snapshots),
                    json.dumps(before_snapshots, ensure_ascii=False),
                    utc_now_iso8601(),
                ),
            )
            return len(before_snapshots)

    def recalculate_banners(
        self,
        account_id: int,
        banners_config: BannersConfig,
        *,
        items_config: ItemsConfig | None = None,
        force_overwrite_rate_up: bool = False,
    ) -> int:
        """幂等重算账号记录的 item_id/banner_id/is_rate_up（保留未收录期数与官方 UP）。"""
        banner_by_id = {b.banner_id: b for b in banners_config.banners}
        # 预解析卡池时间范围：优先匹配有明确结束时间的限时池，同池按开始时间降序匹配最新一期
        parsed_banners = sorted(
            [
                (
                    banner,
                    parse_utc_iso8601(banner.start_at),
                    parse_utc_iso8601(banner.end_at) if banner.end_at else None,
                )
                for banner in banners_config.banners
            ],
            key=lambda item: (item[2] is None, -item[1].timestamp()),
        )

        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM gacha_records
                WHERE account_id = ? AND is_manual_override = 0
                ORDER BY id ASC
                """,
                (account_id,),
            ).fetchall()

            before_changed: list[dict[str, Any]] = []
            after_changed: list[dict[str, Any]] = []

            for row in rows:
                row_dict = _row_to_record_dict(row)
                pulled_dt = parse_utc_iso8601(str(row_dict["pulled_at"]))
                pool_type = str(row_dict["pool_type"])

                # 1. 若传入词典且旧记录尚未解析出规范 item_id，先按名称/别名回填
                new_item_id = row_dict["item_id"]
                new_item_type = str(row_dict["item_type"])
                new_mapping_version = str(row_dict["mapping_version"])
                if items_config is not None and (new_item_id is None or new_item_type == "unknown"):
                    matched_item = items_config.resolve_item(
                        item_id=new_item_id, item_name=str(row_dict["item_name"])
                    )
                    if matched_item is not None:
                        new_item_id = matched_item.item_id
                        new_item_type = matched_item.item_type
                        new_mapping_version = items_config.content_hash

                # 2. 优先按记录已有 banner_id 精确匹配（防止双卡池并行串判），否则按时间窗口匹配
                matched_banner = None
                existing_bid = row_dict["banner_id"]
                if isinstance(existing_bid, str) and existing_bid in banner_by_id:
                    cand = banner_by_id[existing_bid]
                    if cand.pool_type == pool_type:
                        matched_banner = cand

                if matched_banner is None:
                    for banner, start_dt, end_dt in parsed_banners:
                        if banner.pool_type != pool_type:
                            continue
                        if pulled_dt >= start_dt and (end_dt is None or pulled_dt <= end_dt):
                            matched_banner = banner
                            break

                # 未收录未来/自定义期数时保留既有 banner_id，绝不无条件清空为 None
                new_banner_id = (
                    matched_banner.banner_id if matched_banner is not None else existing_bid
                )

                # 保留官方采集源已核验的 is_rate_up（0/1），仅在缺失、verified 配置或显式强制时重算
                existing_rate_up: int | None = row_dict["is_rate_up"]
                new_is_rate_up: int | None = existing_rate_up
                is_server_verified_up = (
                    existing_rate_up is not None
                    and str(row_dict["source"]) in ("http_cache", "http_manual_url")
                    and banners_config.data_status != "verified"
                    and not force_overwrite_rate_up
                )
                if matched_banner is not None and not is_server_verified_up:
                    rarity = int(row_dict["rarity"])
                    if rarity == 5:
                        if matched_banner.up_5star_ids and new_item_id is not None:
                            new_is_rate_up = 1 if new_item_id in matched_banner.up_5star_ids else 0
                    elif rarity == 4:
                        if matched_banner.up_4star_ids and new_item_id is not None:
                            new_is_rate_up = 1 if new_item_id in matched_banner.up_4star_ids else 0
                    elif matched_banner.up_5star_ids or matched_banner.up_4star_ids:
                        new_is_rate_up = 0

                if (
                    row_dict["item_id"] != new_item_id
                    or row_dict["item_type"] != new_item_type
                    or row_dict["mapping_version"] != new_mapping_version
                    or row_dict["banner_id"] != new_banner_id
                    or row_dict["is_rate_up"] != new_is_rate_up
                ):
                    before_changed.append(row_dict)
                    updated = dict(row_dict)
                    updated["item_id"] = new_item_id
                    updated["item_type"] = new_item_type
                    updated["mapping_version"] = new_mapping_version
                    updated["banner_id"] = new_banner_id
                    updated["is_rate_up"] = new_is_rate_up
                    after_changed.append(updated)
                    conn.execute(
                        """
                        UPDATE gacha_records
                        SET item_id = ?, item_type = ?, mapping_version = ?,
                            banner_id = ?, is_rate_up = ?
                        WHERE id = ? AND account_id = ?
                        """,
                        (
                            new_item_id,
                            new_item_type,
                            new_mapping_version,
                            new_banner_id,
                            new_is_rate_up,
                            row_dict["id"],
                            account_id,
                        ),
                    )

            if before_changed:
                conn.execute(
                    """
                    INSERT INTO record_edit_history (
                        account_id, operation_type, affected_count,
                        before_json, after_json, undone, created_at
                    ) VALUES (?, 'recalc', ?, ?, ?, 0, ?)
                    """,
                    (
                        account_id,
                        len(before_changed),
                        json.dumps(before_changed, ensure_ascii=False),
                        json.dumps(after_changed, ensure_ascii=False),
                        utc_now_iso8601(),
                    ),
                )
            return len(before_changed)

    def list_edit_history(
        self, account_id: int, *, include_undone: bool = True
    ) -> list[EditHistoryEntry]:
        with self._lock:
            self._ensure_open()
            sql = "SELECT * FROM record_edit_history WHERE account_id = ?"
            if not include_undone:
                sql += " AND undone = 0"
            sql += " ORDER BY id DESC"
            rows = self._conn.execute(sql, (account_id,)).fetchall()
            return [_row_to_edit_entry(r) for r in rows]

    def discard_last_edit(self, account_id: int) -> EditHistoryEntry | None:
        """跳过并标记一条因后续重导/删除冲突而失效的撤销历史项，防止撤销栈永久卡死。"""
        with self._transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM record_edit_history
                WHERE account_id = ? AND undone = 0
                ORDER BY id DESC
                LIMIT 1
                """,
                (account_id,),
            ).fetchone()
            if row is None:
                return None
            entry = _row_to_edit_entry(row)
            conn.execute("UPDATE record_edit_history SET undone = 1 WHERE id = ?", (entry.id,))
            return entry.model_copy(update={"undone": True})

    def undo_last_edit(self, account_id: int) -> EditHistoryEntry | None:
        """原子一步撤销指定账号最近一次未撤销的历史操作（insert / update / delete / recalc）。"""
        with self._transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM record_edit_history
                WHERE account_id = ? AND undone = 0
                ORDER BY id DESC
                LIMIT 1
                """,
                (account_id,),
            ).fetchone()
            if row is None:
                return None

            entry = _row_to_edit_entry(row)
            before_rows: list[dict[str, Any]] = json.loads(entry.before_json)
            after_rows: list[dict[str, Any]] = json.loads(entry.after_json)

            try:
                if entry.operation_type == "insert":
                    ids_to_remove = [int(item["id"]) for item in after_rows]
                    for id_chunk in _iter_chunks(ids_to_remove):
                        placeholders = ",".join("?" for _ in id_chunk)
                        conn.execute(
                            f"DELETE FROM gacha_records "  # noqa: S608
                            f"WHERE account_id = ? AND id IN ({placeholders})",
                            [account_id, *id_chunk],
                        )
                elif entry.operation_type == "delete":
                    for snap in before_rows:
                        conn.execute(
                            """
                            INSERT INTO gacha_records (
                                id, account_id, remote_id, pool_type, banner_id, item_id,
                                raw_item_id, item_name, item_type, rarity, is_rate_up,
                                is_manual_override, pulled_at, source_order, seq_in_batch,
                                source_batch_id, source_row_index, mapping_version,
                                hash_version, record_hash, source, raw_payload, created_at
                            ) VALUES (
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                            )
                            """,
                            (
                                snap["id"],
                                account_id,
                                snap["remote_id"],
                                snap["pool_type"],
                                snap["banner_id"],
                                snap["item_id"],
                                snap["raw_item_id"],
                                snap["item_name"],
                                snap["item_type"],
                                snap["rarity"],
                                snap["is_rate_up"],
                                snap["is_manual_override"],
                                snap["pulled_at"],
                                snap["source_order"],
                                snap["seq_in_batch"],
                                snap["source_batch_id"],
                                snap["source_row_index"],
                                snap["mapping_version"],
                                snap["hash_version"],
                                snap["record_hash"],
                                snap["source"],
                                snap["raw_payload"],
                                snap["created_at"],
                            ),
                        )
                elif entry.operation_type in ("update", "recalc"):
                    for snap in before_rows:
                        cur = conn.execute(
                            """
                            UPDATE gacha_records
                            SET remote_id = ?, pool_type = ?, banner_id = ?, item_id = ?,
                                raw_item_id = ?, item_name = ?, item_type = ?, rarity = ?,
                                is_rate_up = ?, is_manual_override = ?, pulled_at = ?,
                                source_order = ?, seq_in_batch = ?, source_batch_id = ?,
                                source_row_index = ?, mapping_version = ?, hash_version = ?,
                                record_hash = ?, source = ?, raw_payload = ?, created_at = ?
                            WHERE id = ? AND account_id = ?
                            """,
                            (
                                snap["remote_id"],
                                snap["pool_type"],
                                snap["banner_id"],
                                snap["item_id"],
                                snap["raw_item_id"],
                                snap["item_name"],
                                snap["item_type"],
                                snap["rarity"],
                                snap["is_rate_up"],
                                snap["is_manual_override"],
                                snap["pulled_at"],
                                snap["source_order"],
                                snap["seq_in_batch"],
                                snap["source_batch_id"],
                                snap["source_row_index"],
                                snap["mapping_version"],
                                snap["hash_version"],
                                snap["record_hash"],
                                snap["source"],
                                snap["raw_payload"],
                                snap["created_at"],
                                snap["id"],
                                account_id,
                            ),
                        )
                        if cur.rowcount != 1:
                            raise DatabaseError(
                                "无法撤销：部分目标记录已被后续操作删除，事务已完整回滚。"
                            )
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(
                    "无法撤销：记录与后续重新导入的数据发生主键或唯一指纹冲突（已回滚，可选择跳过该条失效撤销项）。"
                ) from exc

            conn.execute(
                "UPDATE record_edit_history SET undone = 1 WHERE id = ?",
                (entry.id,),
            )
            return entry.model_copy(update={"undone": True})

    # ------------------------------------------------------------------
    # 欧非快照与全局设置
    # ------------------------------------------------------------------

    def save_luck_snapshot(self, snapshot: LuckSnapshot) -> LuckSnapshot:
        with self._transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO luck_snapshots (
                    account_id, total_pulls, composite_score, grade, title,
                    seed_used, rules_hash, algorithm_version, snapshot_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot.account_id,
                    snapshot.total_pulls,
                    snapshot.composite_score,
                    snapshot.grade,
                    snapshot.title,
                    snapshot.seed_used,
                    snapshot.rules_hash,
                    snapshot.algorithm_version,
                    snapshot.snapshot_json,
                    snapshot.created_at,
                ),
            )
            return snapshot.model_copy(update={"id": int(cur.lastrowid or 0)})

    def list_luck_snapshots(self, account_id: int, *, limit: int = 20) -> list[LuckSnapshot]:
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                """
                SELECT * FROM luck_snapshots
                WHERE account_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (account_id, limit),
            ).fetchall()
            return [
                LuckSnapshot(
                    id=int(r["id"]),
                    account_id=int(r["account_id"]),
                    total_pulls=int(r["total_pulls"]),
                    composite_score=float(r["composite_score"]),
                    grade=str(r["grade"]),
                    title=str(r["title"]),
                    seed_used=int(r["seed_used"]),
                    rules_hash=str(r["rules_hash"]),
                    algorithm_version=str(r["algorithm_version"]),
                    snapshot_json=str(r["snapshot_json"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    def set_setting(self, key: str, value: Any) -> None:
        cleaned_key = key.strip()
        if not cleaned_key:
            raise DatabaseError("设置键名不能为空。")
        serialized = json.dumps(value, ensure_ascii=False)
        now = utc_now_iso8601()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (cleaned_key, serialized, now),
            )

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT value_json FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return default
            return json.loads(str(row["value_json"]))

    # ------------------------------------------------------------------
    # SQLite 官方在线热备份与带完整校验的安全恢复（P2-SEC-02）
    # ------------------------------------------------------------------

    def backup_database(
        self,
        backup_dir: Path | None = None,
        *,
        keep_last: int = 10,
        prefix: str = "backup",
    ) -> Path:
        """调用 SQLite 官方在线备份 API 生成热备份，并按 keep_last 清理旧备份。"""
        target_dir = backup_dir if backup_dir is not None else self._backups_dir
        if target_dir is None:
            raise DatabaseError("未配置备份目录，请传入 backup_dir 或在初始化时提供 backups_dir。")
        if keep_last < 1:
            raise DatabaseError("keep_last 必须 >= 1。")
        if not _BACKUP_PREFIX_RE.fullmatch(prefix):
            raise DatabaseError(
                f"非法的备份文件前缀：'{prefix}'（仅允许字母、数字、下划线与连字符）。"
            )

        safe_dir = reject_unsafe_path(target_dir, allow_missing=True).resolve()
        safe_dir.mkdir(parents=True, exist_ok=True)

        ts = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%S_%fZ")
        dest_file = safe_dir / f"{prefix}_{ts}_{uuid.uuid4().hex[:8]}.db"

        with self._lock:
            self._ensure_open()
            online_backup_sqlite(self._conn, dest_file)

            # 在锁内清理超出保留数量的同前缀旧备份（显式保护 dest_file，并容忍并发删除）
            candidates_with_mtime: list[tuple[int, str, Path]] = []
            dest_resolved = dest_file.resolve()
            for p in safe_dir.glob(f"{prefix}_*.db"):
                try:
                    if p.resolve() == dest_resolved:
                        continue
                    candidates_with_mtime.append((p.stat().st_mtime_ns, p.name, p))
                except FileNotFoundError:
                    continue
            candidates_with_mtime.sort(key=lambda item: (item[0], item[1]), reverse=True)
            for _, _, stale in candidates_with_mtime[keep_last - 1 :]:
                stale.unlink(missing_ok=True)

        return dest_file

    def _validate_backup_file(self, backup_path: Path) -> int:
        """只读深度校验备份文件：完整性、外键、禁触发器/视图/虚表、版本与全部 5 张核心表列。"""
        try:
            safe_backup = reject_unsafe_path(backup_path, allow_missing=False).resolve()
        except PathSecurityError as exc:
            raise BackupValidationError(f"备份路径不安全：{exc}") from exc

        if not safe_backup.is_file() or safe_backup.stat().st_size == 0:
            raise BackupValidationError("备份文件不存在或为空文件。")

        conn: sqlite3.Connection | None = None
        try:
            conn = _open_sqlite_readonly(safe_backup)
            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
            if not integrity_rows or str(integrity_rows[0][0]).lower() != "ok":
                details = "; ".join(str(r[0]) for r in integrity_rows)
                raise BackupValidationError(f"备份文件完整性校验失败：{details}")

            version = get_user_version(conn)
            if version <= 0:
                raise BackupValidationError("备份文件缺少有效的 Schema 版本号（user_version=0）。")
            if version > self._target_version:
                raise BackupValidationError(
                    f"备份文件版本过高（user_version={version} > "
                    f"当前支持 {self._target_version}），拒绝恢复。"
                )

            # 拒绝恶意 TRIGGER / VIEW / VIRTUAL TABLE，并对表名实施严格白名单校验
            schema_objects = conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
            tables: set[str] = set()
            indexes: set[str] = set()
            for obj_type, obj_name, obj_sql in schema_objects:
                t_low = str(obj_type or "").lower()
                n_str = str(obj_name or "")
                sql_up = str(obj_sql or "").upper()
                if t_low in ("trigger", "view"):
                    raise BackupValidationError(
                        f"安全拦截：备份文件包含非预期的数据库对象 {t_low} '{n_str}'。"
                    )
                if t_low == "table":
                    if "CREATE VIRTUAL TABLE" in sql_up:
                        raise BackupValidationError(
                            f"安全拦截：备份文件包含非预期的虚拟表 '{n_str}'。"
                        )
                    tables.add(n_str)
                elif t_low == "index":
                    indexes.add(n_str)

            required_tables = REQUIRED_V2_TABLES if version >= 2 else REQUIRED_V1_TABLES
            missing_tables = sorted(required_tables - tables)
            if missing_tables:
                raise BackupValidationError(f"备份文件缺少必需核心表：{', '.join(missing_tables)}")

            allowed_tables = required_tables | {"sqlite_sequence"}
            extra_tables = sorted(tables - allowed_tables)
            if extra_tables:
                raise BackupValidationError(
                    f"安全拦截：备份文件包含非预期的未知表：{', '.join(extra_tables)}"
                )
            if version == 1:
                stray_v2_idx = sorted(indexes & _V2_INDEX_NAMES)
                if stray_v2_idx:
                    raise BackupValidationError(
                        f"安全拦截：v1 备份文件包含异常预置 v2 索引：{', '.join(stray_v2_idx)}"
                    )

            col_checks = dict(_REQUIRED_TABLE_COLUMNS)
            if version >= 2:
                col_checks.update(_REQUIRED_V2_TABLE_COLUMNS)
            for table_name, req_cols in col_checks.items():
                tinfo = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
                actual_cols = {str(r[1]) for r in tinfo}
                missing_cols = sorted(req_cols - actual_cols)
                if missing_cols:
                    raise BackupValidationError(
                        f"备份文件表 '{table_name}' 结构残缺，"
                        f"缺少必需字段：{', '.join(missing_cols)}"
                    )
                if version >= 2 and table_name == "account_roster_overrides":
                    pk_cols = {str(r[1]) for r in tinfo if int(r[5]) > 0}
                    if pk_cols != {"account_id", "item_id"}:
                        raise BackupValidationError(
                            "备份文件表 'account_roster_overrides' 缺少必需联合主键约束。"
                        )
                elif version >= 2 and table_name == "account_stamina_state":
                    pk_cols = {str(r[1]) for r in tinfo if int(r[5]) > 0}
                    if pk_cols != {"account_id", "pool_key"}:
                        raise BackupValidationError(
                            "备份文件表 'account_stamina_state' 缺少必需联合主键约束。"
                        )
                elif version >= 2 and table_name == "account_checklist_items":
                    has_uniq = False
                    for idx_row in conn.execute("PRAGMA index_list(account_checklist_items)"):
                        if int(idx_row[2]) != 1:
                            continue
                        idx_name = str(idx_row[1]).replace('"', '""')
                        idx_cols = {
                            str(c[2])
                            for c in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
                        }
                        if idx_cols == {"account_id", "task_key"}:
                            has_uniq = True
                            break
                    if not has_uniq:
                        raise BackupValidationError(
                            "备份文件表 'account_checklist_items' 缺少必需唯一键约束。"
                        )

            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise BackupValidationError(
                    f"备份文件存在 {len(fk_violations)} 处外键约束断裂（孤儿记录），拒绝恢复。"
                )
            return version
        except sqlite3.DatabaseError as exc:
            raise BackupValidationError(f"备份文件损坏或非合法 SQLite 数据库：{exc}") from exc
        finally:
            if conn is not None:
                conn.close()

    def restore_database(
        self,
        backup_path: Path,
        *,
        pre_restore_backup_dir: Path | None = None,
        _post_restore_hook: Any = None,
    ) -> Path:
        """安全恢复数据库：锁内隔离复制并执行深度校验，自动热备份当前库，失败自动回滚。

        返回恢复前自动创建的当前库快照路径。
        """
        try:
            safe_backup = reject_unsafe_path(backup_path, allow_missing=False).resolve()
        except PathSecurityError as exc:
            raise BackupValidationError(f"备份路径不安全：{exc}") from exc
        if safe_backup == self._db_path:
            raise BackupValidationError("不能使用当前正在运行的数据库文件恢复自身。")

        snap_dir = reject_unsafe_path(
            pre_restore_backup_dir or self._backups_dir or (self._db_path.parent / "backups"),
            allow_missing=True,
        ).resolve()
        snap_dir.mkdir(parents=True, exist_ok=True)

        with self._lock:
            self._ensure_open()
            if self._conn.in_transaction:
                raise DatabaseError("存在未提交事务，禁止在事务内执行数据库恢复。")

            # 0. 先隔离复制到私有临时目录，对同一冻结副本完成校验与恢复（彻底消除 TOCTOU）
            staging_dir = Path(tempfile.mkdtemp(prefix=".restore_stage_", dir=str(snap_dir)))
            staged_backup = staging_dir / "candidate.db"
            try:
                try:
                    shutil.copy2(safe_backup, staged_backup)
                    # 若源备份伴随 WAL/SHM，先校验无符号链接/联接后再带入确保可读完整快照
                    for suffix in ("-wal", "-shm"):
                        sidecar = safe_backup.with_name(safe_backup.name + suffix)
                        if sidecar.exists() or sidecar.is_symlink():
                            if is_link_or_junction(sidecar):
                                raise BackupValidationError(
                                    f"安全拦截：备份旁路文件 '{sidecar.name}' 为符号链接或联接。"
                                )
                            try:
                                reject_unsafe_path(sidecar, allow_missing=False)
                            except PathSecurityError as exc:
                                raise BackupValidationError(
                                    f"安全拦截：备份旁路文件路径不安全：{exc}"
                                ) from exc
                            if sidecar.is_file():
                                dst_sidecar = staged_backup.with_name(staged_backup.name + suffix)
                                shutil.copy2(sidecar, dst_sidecar)
                except BackupValidationError:
                    raise
                except OSError as exc:
                    raise BackupValidationError(f"无法读取备份文件：{exc}") from exc

                backup_version = self._validate_backup_file(staged_backup)

                # 先在隔离 staging 副本上预迁移并复检，避免异常备份污染活库或遗留孤儿备份
                applied_versions: tuple[int, ...] = ()
                if backup_version < self._target_version:
                    stage_conn: sqlite3.Connection | None = None
                    try:
                        stage_conn = sqlite3.connect(str(staged_backup), isolation_level=None)
                        stage_conn.execute("PRAGMA foreign_keys = ON")
                        mig_res = run_migrations(
                            stage_conn,
                            db_path=staged_backup,
                            backup_dir=None,
                            target_version=self._target_version,
                            migrations=self._migrations,
                        )
                        applied_versions = mig_res.applied_versions
                        integrity_stage = str(
                            stage_conn.execute("PRAGMA integrity_check").fetchone()[0]
                        ).lower()
                        if integrity_stage != "ok":
                            raise BackupValidationError(
                                f"备份预迁移后完整性复检失败：{integrity_stage}"
                            )
                        fk_stage = stage_conn.execute("PRAGMA foreign_key_check").fetchall()
                        if fk_stage:
                            raise BackupValidationError(
                                f"备份预迁移后存在 {len(fk_stage)} 处外键断裂，拒绝恢复。"
                            )
                    except (DatabaseMigrationError, sqlite3.Error) as exc:
                        raise BackupValidationError(
                            f"旧版备份预迁移至 v{self._target_version} 失败：{exc}"
                        ) from exc
                    finally:
                        if stage_conn is not None:
                            stage_conn.close()

                # 1. 恢复前强制自动热备份当前库
                pre_snapshot = self.backup_database(snap_dir, keep_last=20, prefix="pre_restore")

                # 2. 通过 SQLite 官方在线备份 API 将迁就绪的隔离副本写入当前库，失败则回滚
                src_conn: sqlite3.Connection | None = None
                try:
                    src_conn = _open_sqlite_readonly(staged_backup)
                    src_conn.backup(self._conn)
                    src_conn.close()
                    src_conn = None

                    self._configure_pragmas()
                    self._migration_result = MigrationResult(
                        previous_version=backup_version,
                        current_version=get_user_version(self._conn),
                        applied_versions=applied_versions,
                        pre_migration_backup=pre_snapshot,
                    )

                    if callable(_post_restore_hook):
                        _post_restore_hook()

                    integrity = str(
                        self._conn.execute("PRAGMA integrity_check").fetchone()[0]
                    ).lower()
                    if integrity != "ok":
                        raise DatabaseError(f"恢复后完整性复检失败：{integrity}")
                except Exception as exc:
                    if src_conn is not None:
                        src_conn.close()
                    if self._conn.in_transaction:
                        try:
                            self._conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    # 自动回滚至恢复前热备份快照
                    rollback_conn = _open_sqlite_readonly(pre_snapshot)
                    try:
                        rollback_conn.backup(self._conn)
                        self._configure_pragmas()
                    finally:
                        rollback_conn.close()
                    if isinstance(
                        exc, (BackupValidationError, DatabaseError, DatabaseMigrationError)
                    ):
                        raise
                    raise DatabaseError(f"恢复过程中断并已自动回滚至原库：{exc}") from exc

                return pre_snapshot
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # v1.1 图鉴非抽卡持有覆盖（account_roster_overrides）
    # ------------------------------------------------------------------
    def _assert_account_exists(self, conn: sqlite3.Connection, account_id: int) -> None:
        row = conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise DatabaseError(f"账号不存在：account_id={account_id}")

    def list_roster_overrides(self, account_id: int) -> list[RosterOverride]:
        """列出指定账号的全部非抽卡持有补录记录。"""
        with self._lock:
            self._ensure_open()
            try:
                rows = self._conn.execute(
                    """
                    SELECT account_id, item_id, extra_copies, source_tag, note, updated_at
                    FROM account_roster_overrides
                    WHERE account_id = ?
                    ORDER BY item_id ASC
                    """,
                    (account_id,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise DatabaseError(f"读取图鉴补录记录失败：{exc}") from exc
            return [
                RosterOverride(
                    account_id=int(r["account_id"]),
                    item_id=str(r["item_id"]),
                    extra_copies=int(r["extra_copies"]),
                    source_tag=r["source_tag"],
                    note=str(r["note"]),
                    updated_at=str(r["updated_at"]),
                )
                for r in rows
            ]

    def upsert_roster_override(
        self,
        account_id: int,
        item_id: str,
        *,
        extra_copies: int,
        source_tag: RosterSourceType = "event",
        note: str = "",
    ) -> RosterOverride | None:
        """新增或更新非抽卡持有补录；当 extra_copies == 0 且备注为空时自动移除该覆盖。"""
        # 先经 Pydantic 模型全量校验参数与枚举（防止短路删除跳过非法入参校验）
        entry = RosterOverride(
            account_id=account_id,
            item_id=item_id.strip(),
            extra_copies=extra_copies,
            source_tag=source_tag,
            note=note.strip(),
            updated_at=utc_now_iso8601(),
        )
        if entry.extra_copies == 0 and not entry.note:
            self.delete_roster_override(entry.account_id, entry.item_id)
            return None

        try:
            with self._transaction() as conn:
                self._assert_account_exists(conn, entry.account_id)
                conn.execute(
                    """
                    INSERT INTO account_roster_overrides (
                        account_id, item_id, extra_copies, source_tag, note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, item_id) DO UPDATE SET
                        extra_copies = excluded.extra_copies,
                        source_tag = excluded.source_tag,
                        note = excluded.note,
                        updated_at = excluded.updated_at
                    """,
                    (
                        entry.account_id,
                        entry.item_id,
                        entry.extra_copies,
                        entry.source_tag,
                        entry.note,
                        entry.updated_at,
                    ),
                )
        except sqlite3.Error as exc:
            raise DatabaseError(f"保存图鉴补录失败：{exc}") from exc
        return entry

    def delete_roster_override(self, account_id: int, item_id: str) -> bool:
        """移除指定账号某件物品的非抽卡持有覆盖。"""
        clean_id = item_id.strip()
        if not clean_id:
            return False
        try:
            with self._transaction() as conn:
                cur = conn.execute(
                    """
                    DELETE FROM account_roster_overrides
                    WHERE account_id = ? AND item_id = ?
                    """,
                    (account_id, clean_id),
                )
                return cur.rowcount > 0
        except sqlite3.Error as exc:
            raise DatabaseError(f"清除图鉴补录失败：{exc}") from exc

    # ------------------------------------------------------------------
    # v1.1 双体力池校准锚点（account_stamina_state）
    # ------------------------------------------------------------------
    def list_stamina_states(self, account_id: int) -> dict[str, StaminaPoolState]:
        """读取指定账号全部体力池的最近一次校准锚点。"""
        with self._lock:
            self._ensure_open()
            try:
                rows = self._conn.execute(
                    """
                    SELECT account_id, pool_key, recorded_value, recorded_at, updated_at
                    FROM account_stamina_state
                    WHERE account_id = ?
                    ORDER BY pool_key ASC
                    """,
                    (account_id,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise DatabaseError(f"读取体力校准锚点失败：{exc}") from exc
            return {
                str(r["pool_key"]): StaminaPoolState(
                    account_id=int(r["account_id"]),
                    pool_key=str(r["pool_key"]),
                    recorded_value=int(r["recorded_value"]),
                    recorded_at=str(r["recorded_at"]),
                    updated_at=str(r["updated_at"]),
                )
                for r in rows
            }

    def upsert_stamina_state(
        self,
        account_id: int,
        pool_key: str,
        *,
        recorded_value: int,
        recorded_at: str | None = None,
    ) -> StaminaPoolState:
        """写入或刷新指定账号某体力池的校准锚点（时间戳统一 UTC ISO-8601）。"""
        now_utc = utc_now_iso8601()
        state = StaminaPoolState(
            account_id=account_id,
            pool_key=pool_key,
            recorded_value=recorded_value,
            recorded_at=recorded_at if recorded_at is not None else now_utc,
            updated_at=now_utc,
        )
        try:
            with self._transaction() as conn:
                self._assert_account_exists(conn, state.account_id)
                conn.execute(
                    """
                    INSERT INTO account_stamina_state (
                        account_id, pool_key, recorded_value, recorded_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, pool_key) DO UPDATE SET
                        recorded_value = excluded.recorded_value,
                        recorded_at = excluded.recorded_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        state.account_id,
                        state.pool_key,
                        state.recorded_value,
                        state.recorded_at,
                        state.updated_at,
                    ),
                )
        except sqlite3.Error as exc:
            raise DatabaseError(f"保存体力校准状态失败：{exc}") from exc
        return state

    # ------------------------------------------------------------------
    # v1.1 每日/每周清账清单（account_checklist_items）
    # ------------------------------------------------------------------
    def list_checklist_items(self, account_id: int) -> list[ChecklistItemState]:
        """读取指定账号的全部日常/周常清单进度与自定义项。"""
        with self._lock:
            self._ensure_open()
            try:
                rows = self._conn.execute(
                    """
                    SELECT id, account_id, task_key, title, category, is_custom,
                           completed_cycle_key, completed_at, sort_order, created_at
                    FROM account_checklist_items
                    WHERE account_id = ?
                    ORDER BY category ASC, sort_order ASC, id ASC
                    """,
                    (account_id,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise DatabaseError(f"读取清账清单失败：{exc}") from exc
            return [
                ChecklistItemState(
                    id=int(r["id"]),
                    account_id=int(r["account_id"]),
                    task_key=str(r["task_key"]),
                    title=str(r["title"]),
                    category=r["category"],
                    is_custom=bool(r["is_custom"]),
                    completed_cycle_key=(
                        str(r["completed_cycle_key"])
                        if r["completed_cycle_key"] is not None
                        else None
                    ),
                    completed_at=(
                        str(r["completed_at"]) if r["completed_at"] is not None else None
                    ),
                    sort_order=int(r["sort_order"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    def set_checklist_completion(
        self,
        account_id: int,
        task_key: str,
        *,
        title: str,
        category: ChecklistCategory,
        completed_cycle_key: str | None,
        is_custom: bool = False,
        sort_order: int = 0,
    ) -> ChecklistItemState:
        """设置清单项在当前周期的完成态（传 None 或空白表示取消勾选）。"""
        now_utc = utc_now_iso8601()
        clean_cycle = completed_cycle_key.strip() if completed_cycle_key is not None else None
        effective_cycle = clean_cycle or None
        completed_at = now_utc if effective_cycle is not None else None
        validated = ChecklistItemState(
            account_id=account_id,
            task_key=task_key,
            title=title,
            category=category,
            is_custom=is_custom,
            completed_cycle_key=effective_cycle,
            completed_at=completed_at,
            sort_order=sort_order,
            created_at=now_utc,
        )
        try:
            with self._transaction() as conn:
                self._assert_account_exists(conn, validated.account_id)
                existing = conn.execute(
                    """
                    SELECT is_custom FROM account_checklist_items
                    WHERE account_id = ? AND task_key = ?
                    """,
                    (validated.account_id, validated.task_key),
                ).fetchone()
                if existing is not None and bool(existing["is_custom"]) != validated.is_custom:
                    raise DatabaseError(
                        f"清单任务键 '{validated.task_key}' 类型冲突"
                        "（系统默认项与自定义项不可混用）。"
                    )
                conn.execute(
                    """
                    INSERT INTO account_checklist_items (
                        account_id, task_key, title, category, is_custom,
                        completed_cycle_key, completed_at, sort_order, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, task_key) DO UPDATE SET
                        title = CASE
                            WHEN account_checklist_items.is_custom = 1
                            THEN account_checklist_items.title
                            ELSE excluded.title
                        END,
                        category = CASE
                            WHEN account_checklist_items.is_custom = 1
                            THEN account_checklist_items.category
                            ELSE excluded.category
                        END,
                        sort_order = CASE
                            WHEN account_checklist_items.is_custom = 1
                            THEN account_checklist_items.sort_order
                            ELSE excluded.sort_order
                        END,
                        completed_cycle_key = excluded.completed_cycle_key,
                        completed_at = excluded.completed_at
                    """,
                    (
                        validated.account_id,
                        validated.task_key,
                        validated.title,
                        validated.category,
                        1 if validated.is_custom else 0,
                        validated.completed_cycle_key,
                        validated.completed_at,
                        validated.sort_order,
                        validated.created_at,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT id, account_id, task_key, title, category, is_custom,
                           completed_cycle_key, completed_at, sort_order, created_at
                    FROM account_checklist_items
                    WHERE account_id = ? AND task_key = ?
                    """,
                    (validated.account_id, validated.task_key),
                ).fetchone()
                if row is None:
                    raise DatabaseError("写入清单状态后未能读取对应记录。")
                return ChecklistItemState(
                    id=int(row["id"]),
                    account_id=int(row["account_id"]),
                    task_key=str(row["task_key"]),
                    title=str(row["title"]),
                    category=row["category"],
                    is_custom=bool(row["is_custom"]),
                    completed_cycle_key=(
                        str(row["completed_cycle_key"])
                        if row["completed_cycle_key"] is not None
                        else None
                    ),
                    completed_at=(
                        str(row["completed_at"]) if row["completed_at"] is not None else None
                    ),
                    sort_order=int(row["sort_order"]),
                    created_at=str(row["created_at"]),
                )
        except sqlite3.Error as exc:
            raise DatabaseError(f"更新清账清单失败：{exc}") from exc

    def add_custom_checklist_item(
        self,
        account_id: int,
        *,
        title: str,
        category: ChecklistCategory,
    ) -> ChecklistItemState:
        """为指定账号新增一条自定义日常/周常清单任务（单账号上限 100 条防膨胀）。"""
        now_utc = utc_now_iso8601()
        task_key = f"custom_{category}_{uuid.uuid4().hex[:12]}"
        validated = ChecklistItemState(
            account_id=account_id,
            task_key=task_key,
            title=title,
            category=category,
            is_custom=True,
            completed_cycle_key=None,
            completed_at=None,
            sort_order=1000,
            created_at=now_utc,
        )
        try:
            with self._transaction() as conn:
                self._assert_account_exists(conn, validated.account_id)
                cnt_row = conn.execute(
                    """
                    SELECT COUNT(*) FROM account_checklist_items
                    WHERE account_id = ? AND is_custom = 1
                    """,
                    (validated.account_id,),
                ).fetchone()
                if cnt_row is not None and int(cnt_row[0]) >= MAX_CUSTOM_CHECKLIST_ITEMS:
                    raise DatabaseError(
                        f"单账号自定义清账项数量已达上限（{MAX_CUSTOM_CHECKLIST_ITEMS} 条），"
                        "请先清理不再需要的旧任务。"
                    )
                cur = conn.execute(
                    """
                    INSERT INTO account_checklist_items (
                        account_id, task_key, title, category, is_custom,
                        completed_cycle_key, completed_at, sort_order, created_at
                    ) VALUES (?, ?, ?, ?, 1, NULL, NULL, ?, ?)
                    """,
                    (
                        validated.account_id,
                        validated.task_key,
                        validated.title,
                        validated.category,
                        validated.sort_order,
                        validated.created_at,
                    ),
                )
                return validated.model_copy(update={"id": int(cur.lastrowid or 0)})
        except sqlite3.Error as exc:
            raise DatabaseError(f"添加自定义清账项失败：{exc}") from exc

    def delete_custom_checklist_item(self, account_id: int, task_key: str) -> bool:
        """删除指定账号的一条自定义清单任务（禁止误删系统默认任务）。"""
        clean_key = task_key.strip()
        if not clean_key:
            return False
        try:
            with self._transaction() as conn:
                cur = conn.execute(
                    """
                    DELETE FROM account_checklist_items
                    WHERE account_id = ? AND task_key = ? AND is_custom = 1
                    """,
                    (account_id, clean_key),
                )
                return cur.rowcount > 0
        except sqlite3.Error as exc:
            raise DatabaseError(f"删除自定义清账项失败：{exc}") from exc
