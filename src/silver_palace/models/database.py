"""线程安全 SQLite 管理器：RLock/WAL、多账号隔离、事务化原子一步撤销与官方在线热备份恢复。"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from silver_palace.config_loader import BannersConfig, ItemsConfig
from silver_palace.gacha.collectors.dedup import sort_records_chronologically
from silver_palace.models.migrations import (
    DEFAULT_MIGRATIONS,
    REQUIRED_V1_TABLES,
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
    DEFAULT_SERVER_TIMEZONE,
    HASH_VERSION_V1,
    Account,
    EditHistoryEntry,
    GachaRecord,
    GachaRecordInput,
    LuckSnapshot,
    PoolType,
    RecordSourceType,
    RegionType,
    compute_record_hash,
    normalize_utc_iso8601,
    parse_utc_iso8601,
    redact_sensitive_mapping,
    utc_now_iso8601,
    validate_iana_timezone,
)
from silver_palace.paths import PathSecurityError, reject_unsafe_path

logger = logging.getLogger(__name__)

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
            probe_uri = f"{self._db_path.as_uri()}?mode=ro"
            probe_conn = sqlite3.connect(probe_uri, uri=True, isolation_level=None)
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
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """受 RLock 保护的统一事务入口（支持嵌套 SAVEPOINT）。"""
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
            except Exception:
                self._tx_depth -= 1
                if is_outer:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                else:
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
                    self._conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
                raise
            else:
                self._tx_depth -= 1
                if is_outer:
                    self._conn.execute("COMMIT")
                else:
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

            existing_hashes: set[str] = {
                str(r["record_hash"])
                for r in conn.execute(
                    "SELECT record_hash FROM gacha_records WHERE account_id = ?",
                    (account_id,),
                ).fetchall()
            }
            existing_remotes: set[str] = {
                str(r["remote_id"])
                for r in conn.execute(
                    """
                    SELECT remote_id FROM gacha_records
                    WHERE account_id = ? AND remote_id IS NOT NULL
                    """,
                    (account_id,),
                ).fetchall()
            }

            inserted_ids: list[int] = []
            skipped = 0
            now_utc = utc_now_iso8601()

            for rec in records:
                record_hash = compute_record_hash(
                    uid=uid,
                    region=region,
                    pool_type=rec.pool_type,
                    pulled_at=rec.pulled_at,
                    seq_in_batch=rec.seq_in_batch,
                    item_name=rec.item_name,
                    rarity=rec.rarity,
                    hash_version=HASH_VERSION_V1,
                )
                if record_hash in existing_hashes:
                    skipped += 1
                    continue
                if rec.remote_id is not None and rec.remote_id in existing_remotes:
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
                        rec.seq_in_batch,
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
                existing_hashes.add(record_hash)
                if rec.remote_id is not None:
                    existing_remotes.add(rec.remote_id)

            if record_edit_log and inserted_ids:
                placeholders = ",".join("?" for _ in inserted_ids)
                after_rows = [
                    _row_to_record_dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM gacha_records WHERE id IN ({placeholders}) ORDER BY id ASC",  # noqa: S608
                        inserted_ids,
                    ).fetchall()
                ]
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
        seq_in_batch: int = 0,
        remote_id: str | None = None,
    ) -> GachaRecord:
        """手动补录单条破幕记录（自动尝试规范化 item_id，未知项标记 unknown，并记录可撤销日志）。"""
        if rarity not in (3, 4, 5):
            raise DatabaseError(f"非法的稀有度：{rarity}（仅支持 3/4/5）")

        resolved_item_id: str | None = None
        resolved_item_type: str = "unknown"
        if items_config is not None:
            matched = items_config.resolve_item(item_name=item_name)
            if matched is not None:
                resolved_item_id = matched.item_id
                resolved_item_type = matched.item_type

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
            pulled_at=normalize_utc_iso8601(pulled_at),
            seq_in_batch=seq_in_batch,
            source_batch_id=batch_id,
            source_row_index=0,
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
            placeholders = ",".join("?" for _ in record_ids)
            rows = self._conn.execute(
                f"""
                SELECT * FROM gacha_records
                WHERE account_id = ? AND id IN ({placeholders})
                ORDER BY id ASC
                """,  # noqa: S608
                [account_id, *record_ids],
            ).fetchall()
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
                f"""
                SELECT * FROM gacha_records
                WHERE {where_sql}
                ORDER BY pulled_at ASC,
                         COALESCE(source_order, 2147483647) ASC,
                         seq_in_batch ASC,
                         source_batch_id ASC,
                         source_row_index ASC,
                         id ASC
                """,  # noqa: S608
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

        with self._transaction() as conn:
            acct_row = conn.execute(
                "SELECT uid, region FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            if acct_row is None:
                raise DatabaseError(f"账号不存在：account_id={account_id}")
            uid = str(acct_row["uid"])
            region = str(acct_row["region"])

            placeholders = ",".join("?" for _ in record_ids)
            before_raw_rows = conn.execute(
                f"""
                SELECT * FROM gacha_records
                WHERE account_id = ? AND id IN ({placeholders})
                ORDER BY id ASC
                """,  # noqa: S608
                [account_id, *record_ids],
            ).fetchall()
            if not before_raw_rows:
                return 0

            before_snapshots = [_row_to_record_dict(r) for r in before_raw_rows]
            recompute_hash = bool(set(updates) & HASH_AFFECTING_FIELDS)

            for row_dict in before_snapshots:
                merged = dict(row_dict)
                for key, val in updates.items():
                    if key == "is_rate_up":
                        merged[key] = None if val is None else int(bool(val))
                    elif key == "is_manual_override":
                        merged[key] = int(bool(val))
                    else:
                        merged[key] = val

                if mark_manual_override and "is_manual_override" not in updates:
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

            after_snapshots = [
                _row_to_record_dict(r)
                for r in conn.execute(
                    f"""
                    SELECT * FROM gacha_records
                    WHERE account_id = ? AND id IN ({placeholders})
                    ORDER BY id ASC
                    """,  # noqa: S608
                    [account_id, *record_ids],
                ).fetchall()
            ]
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
        with self._transaction() as conn:
            placeholders = ",".join("?" for _ in record_ids)
            before_raw_rows = conn.execute(
                f"""
                SELECT * FROM gacha_records
                WHERE account_id = ? AND id IN ({placeholders})
                ORDER BY id ASC
                """,  # noqa: S608
                [account_id, *record_ids],
            ).fetchall()
            if not before_raw_rows:
                return 0

            before_snapshots = [_row_to_record_dict(r) for r in before_raw_rows]
            conn.execute(
                f"DELETE FROM gacha_records WHERE account_id = ? AND id IN ({placeholders})",  # noqa: S608
                [account_id, *record_ids],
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

    def recalculate_banners(self, account_id: int, banners_config: BannersConfig) -> int:
        """幂等重算指定账号记录的 banner_id 与 is_rate_up，严格跳过 is_manual_override=1 的记录。"""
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

                matched_banner = None
                for banner, start_dt, end_dt in parsed_banners:
                    if banner.pool_type != pool_type:
                        continue
                    if pulled_dt >= start_dt and (end_dt is None or pulled_dt <= end_dt):
                        matched_banner = banner
                        break

                new_banner_id = matched_banner.banner_id if matched_banner else None
                new_is_rate_up: int | None = None
                if matched_banner is not None and (
                    matched_banner.up_5star_ids or matched_banner.up_4star_ids
                ):
                    rarity = int(row_dict["rarity"])
                    item_id = row_dict["item_id"]
                    if rarity == 5:
                        new_is_rate_up = (
                            None
                            if item_id is None
                            else (1 if item_id in matched_banner.up_5star_ids else 0)
                        )
                    elif rarity == 4:
                        new_is_rate_up = (
                            None
                            if item_id is None
                            else (1 if item_id in matched_banner.up_4star_ids else 0)
                        )
                    else:
                        new_is_rate_up = 0

                if (
                    row_dict["banner_id"] != new_banner_id
                    or row_dict["is_rate_up"] != new_is_rate_up
                ):
                    before_changed.append(row_dict)
                    updated = dict(row_dict)
                    updated["banner_id"] = new_banner_id
                    updated["is_rate_up"] = new_is_rate_up
                    after_changed.append(updated)
                    conn.execute(
                        """
                        UPDATE gacha_records
                        SET banner_id = ?, is_rate_up = ?
                        WHERE id = ? AND account_id = ?
                        """,
                        (new_banner_id, new_is_rate_up, row_dict["id"], account_id),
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

            if entry.operation_type == "insert":
                ids_to_remove = [int(item["id"]) for item in after_rows]
                if ids_to_remove:
                    placeholders = ",".join("?" for _ in ids_to_remove)
                    conn.execute(
                        f"DELETE FROM gacha_records "  # noqa: S608
                        f"WHERE account_id = ? AND id IN ({placeholders})",
                        [account_id, *ids_to_remove],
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
                            snap["account_id"],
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
                    conn.execute(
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

        safe_dir = reject_unsafe_path(target_dir, allow_missing=True).resolve()
        safe_dir.mkdir(parents=True, exist_ok=True)

        ts = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%S_%fZ")
        dest_file = safe_dir / f"{prefix}_{ts}_{uuid.uuid4().hex[:8]}.db"

        with self._lock:
            self._ensure_open()
            online_backup_sqlite(self._conn, dest_file)

        # 清理超出保留数量的同前缀旧备份（显式保护刚刚生成的 dest_file 绝不被误删）
        others = sorted(
            (p for p in safe_dir.glob(f"{prefix}_*.db") if p.resolve() != dest_file.resolve()),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for stale in others[keep_last - 1 :]:
            stale.unlink(missing_ok=True)

        return dest_file

    def _validate_backup_file(self, backup_path: Path) -> int:
        """只读校验备份文件：SQLite 完整性、Schema 版本与必需核心表。返回备份的 user_version。"""
        try:
            safe_backup = reject_unsafe_path(backup_path, allow_missing=False).resolve()
        except PathSecurityError as exc:
            raise BackupValidationError(f"备份路径不安全：{exc}") from exc

        if not safe_backup.is_file() or safe_backup.stat().st_size == 0:
            raise BackupValidationError("备份文件不存在或为空文件。")

        uri = f"{safe_backup.as_uri()}?mode=ro"
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, isolation_level=None)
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

            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing_tables = sorted(REQUIRED_V1_TABLES - tables)
            if missing_tables:
                raise BackupValidationError(f"备份文件缺少必需核心表：{', '.join(missing_tables)}")

            acct_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
            rec_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(gacha_records)").fetchall()
            }
            required_acct_cols = {"id", "uid", "region", "server_timezone"}
            required_rec_cols = {
                "id",
                "account_id",
                "pool_type",
                "item_id",
                "item_name",
                "rarity",
                "is_manual_override",
                "pulled_at",
                "record_hash",
            }
            if not required_acct_cols.issubset(acct_cols) or not required_rec_cols.issubset(
                rec_cols
            ):
                raise BackupValidationError("备份文件核心表结构残缺，缺少必需字段。")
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
        """安全恢复数据库：先执行 integrity_check 与版本校验，再自动热备份当前库，失败自动回滚。

        返回恢复前自动创建的当前库快照路径。
        """
        self._validate_backup_file(backup_path)
        safe_backup = reject_unsafe_path(backup_path, allow_missing=False).resolve()
        if safe_backup == self._db_path:
            raise BackupValidationError("不能使用当前正在运行的数据库文件恢复自身。")

        snap_dir = pre_restore_backup_dir or self._backups_dir or (self._db_path.parent / "backups")

        with self._lock:
            self._ensure_open()
            if self._conn.in_transaction:
                raise DatabaseError("存在未提交事务，禁止在事务内执行数据库恢复。")

            # 1. 恢复前强制自动热备份当前库
            pre_snapshot = self.backup_database(snap_dir, keep_last=20, prefix="pre_restore")

            # 2. 通过 SQLite 官方在线备份 API 将校验通过的备份写入当前库，失败则回滚至 pre_snapshot
            src_conn: sqlite3.Connection | None = None
            try:
                src_conn = sqlite3.connect(
                    f"{safe_backup.as_uri()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                )
                src_conn.backup(self._conn)
                src_conn.close()
                src_conn = None

                self._configure_pragmas()
                run_migrations(
                    self._conn,
                    db_path=self._db_path,
                    backup_dir=snap_dir,
                    target_version=self._target_version,
                    migrations=self._migrations,
                )

                if callable(_post_restore_hook):
                    _post_restore_hook()

                integrity = str(self._conn.execute("PRAGMA integrity_check").fetchone()[0]).lower()
                if integrity != "ok":
                    raise DatabaseError(f"恢复后完整性复检失败：{integrity}")
            except Exception as exc:
                if src_conn is not None:
                    src_conn.close()
                # 自动回滚至恢复前热备份快照
                rollback_conn = sqlite3.connect(
                    f"{pre_snapshot.as_uri()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                )
                try:
                    rollback_conn.backup(self._conn)
                    self._configure_pragmas()
                finally:
                    rollback_conn.close()
                if isinstance(exc, (BackupValidationError, DatabaseError, DatabaseMigrationError)):
                    raise
                raise DatabaseError(f"恢复过程中断并已自动回滚至原库：{exc}") from exc

            return pre_snapshot
