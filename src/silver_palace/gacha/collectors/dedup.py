"""多账号去重、同秒十连四级确定性定序与基于服务器时区的日/周重置窗口计算。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, TypeVar
from zoneinfo import ZoneInfo

from silver_palace.models.schema import (
    HASH_VERSION_V1,
    GachaRecord,
    GachaRecordInput,
    compute_record_hash,
    normalize_utc_iso8601,
    parse_utc_iso8601,
    validate_iana_timezone,
)

_DIGITS_RE = re.compile(r"^\d+$")
_TRecord = TypeVar("_TRecord", GachaRecord, GachaRecordInput)


@dataclass(frozen=True, slots=True)
class DeduplicationResult:
    """多账号单账户维度去重结果摘要。"""

    unique_records: tuple[GachaRecordInput, ...]
    duplicate_count: int


@dataclass(frozen=True, slots=True)
class ServerResetWindow:
    """严格基于账号 server_timezone 计算的日/周游戏重置窗口（不受本机时区影响）。"""

    server_timezone: str
    server_local_time: str
    game_date: str
    next_daily_reset_utc: str
    game_week_start_date: str
    next_weekly_reset_utc: str


def remote_id_sort_key(remote_id: str | None) -> tuple[int, int, str]:
    """生成官方 remote_id 的确定性排序键：纯数字严格按整数数值比较，消除 '100' < '99' 缺陷。"""
    if remote_id is None:
        return (2, 0, "")
    cleaned = remote_id.strip()
    if not cleaned:
        return (2, 0, "")
    if _DIGITS_RE.match(cleaned):
        return (0, int(cleaned), "")
    return (1, 0, cleaned)


def record_sort_key(
    record: GachaRecord | GachaRecordInput,
) -> tuple[str, int, int, tuple[int, int, str], int, str, int, int]:
    """同秒十连四级确定性定序键（P1-DB-03）。

    排序优先级：
      0. pulled_at (UTC ISO-8601 升序)
      1. source_order（接口显式顺序字段，有值优先，整数升序）
      2. remote_id（纯数字字符串按整数数值升序，非纯数字按字典序，空值排后）
      3. seq_in_batch（同秒/同批原始序号升序）
      4. source_batch_id + source_row_index（导入批次与行索引稳定兜底）
      5. 数据库主键 id（仅持久化记录有效）
    """
    pulled_utc = normalize_utc_iso8601(record.pulled_at)
    has_source_order = 0 if record.source_order is not None else 1
    source_order_val = record.source_order if record.source_order is not None else 0
    db_id = record.id if isinstance(record, GachaRecord) else 0
    return (
        pulled_utc,
        has_source_order,
        source_order_val,
        remote_id_sort_key(record.remote_id),
        record.seq_in_batch,
        record.source_batch_id,
        record.source_row_index,
        db_id,
    )


def sort_records_chronologically(records: Sequence[_TRecord]) -> list[_TRecord]:
    """按时间从早到晚及四级确定性定序对破幕记录排序。"""
    return sorted(records, key=record_sort_key)


def merge_paginated_records(
    pages: Sequence[Sequence[GachaRecordInput]],
    *,
    response_order: Literal["desc", "asc"] = "desc",
    source_batch_id: str | None = None,
) -> list[GachaRecordInput]:
    """合并分页响应并保留跨页原始顺序，彻底防止分页大小（如 5 条）切分同秒十连时打乱顺序。

    当接口按时间倒序分页（第 1 页最新 -> 末页最旧）时：
      1. 按页顺序拼接为全局倒序流；
      2. 整体反转为全局时间正序（最旧 -> 最新），确保同一秒十连跨页切分后依然保持完整原序；
      3. 为同一秒连续分组赋予全局递增的 `seq_in_batch`（0..k-1）与 `source_row_index`，
         随后经四级确定性定序输出。
    """
    flat: list[GachaRecordInput] = []
    seen_page_remotes: set[str] = set()
    for page in pages:
        for rec in page:
            # 先按官方 remote_id 去除翻页间隙产生的跨页重叠，防止后续同秒 seq_in_batch 永久偏移
            if rec.remote_id is not None:
                rid = rec.remote_id.strip()
                if rid:
                    if rid in seen_page_remotes:
                        continue
                    seen_page_remotes.add(rid)
            flat.append(rec)

    if not flat:
        return []

    ordered = list(reversed(flat)) if response_order == "desc" else list(flat)

    # 先保留翻页合并后的基础行索引与标准化 UTC 时间，再执行四级确定性定序
    staged: list[GachaRecordInput] = []
    for global_idx, rec in enumerate(ordered):
        pulled_utc = normalize_utc_iso8601(rec.pulled_at)
        updates: dict[str, object] = {
            "pulled_at": pulled_utc,
            "seq_in_batch": global_idx,
            "source_row_index": global_idx,
        }
        if source_batch_id is not None and not rec.source_batch_id:
            updates["source_batch_id"] = source_batch_id
        staged.append(rec.model_copy(update=updates))

    sorted_records = sort_records_chronologically(staged)

    # 定序完成后按最终时间正序对每个 (pool_type, pulled_at) 组赋予单调递增的 seq_in_batch (0..k-1)，
    # 即使服务端同秒页内正序/页间倒序也能确保 seq_in_batch 与四级定序 100% 同构
    per_second_counter: dict[tuple[str, str], int] = {}
    finalized: list[GachaRecordInput] = []
    for rec in sorted_records:
        group_key = (rec.pool_type, rec.pulled_at)
        seq = per_second_counter.get(group_key, 0)
        per_second_counter[group_key] = seq + 1
        finalized.append(rec.model_copy(update={"seq_in_batch": seq}))

    return finalized


def deduplicate_records(
    records: Sequence[GachaRecordInput],
    *,
    uid: str,
    region: str,
    existing_remote_ids: Iterable[str] = (),
    existing_hashes: Iterable[str] = (),
) -> DeduplicationResult:
    """基于账号隔离指纹 (uid, region) 与 remote_id 执行确定性去重并四级定序输出。"""
    seen_remotes = {rid.strip() for rid in existing_remote_ids if rid and rid.strip()}
    seen_hashes = set(existing_hashes)

    unique: list[GachaRecordInput] = []
    duplicates = 0

    for rec in sort_records_chronologically(records):
        # 当存在官方 remote_id 时优先按 remote_id 去重；若 remote_id 确系不同但哈希撞车，
        # 递增 seq_in_batch 避免静默吞掉同秒同名记录
        if rec.remote_id is not None:
            rid = rec.remote_id.strip()
            if rid in seen_remotes:
                duplicates += 1
                continue
            seq_candidate = rec.seq_in_batch
            rec_hash = compute_record_hash(
                uid=uid,
                region=region,
                pool_type=rec.pool_type,
                pulled_at=rec.pulled_at,
                seq_in_batch=seq_candidate,
                item_name=rec.item_name,
                rarity=rec.rarity,
                hash_version=HASH_VERSION_V1,
            )
            while rec_hash in seen_hashes:
                seq_candidate += 1
                rec_hash = compute_record_hash(
                    uid=uid,
                    region=region,
                    pool_type=rec.pool_type,
                    pulled_at=rec.pulled_at,
                    seq_in_batch=seq_candidate,
                    item_name=rec.item_name,
                    rarity=rec.rarity,
                    hash_version=HASH_VERSION_V1,
                )
            resolved_rec = (
                rec
                if seq_candidate == rec.seq_in_batch
                else rec.model_copy(update={"seq_in_batch": seq_candidate})
            )
            seen_hashes.add(rec_hash)
            seen_remotes.add(rid)
            unique.append(resolved_rec)
            continue

        rec_hash = compute_record_hash(
            uid=uid,
            region=region,
            pool_type=rec.pool_type,
            pulled_at=rec.pulled_at,
            seq_in_batch=rec.seq_in_batch,
            item_name=rec.item_name,
            rarity=rec.rarity,
            hash_version=HASH_VERSION_V1,
        )
        if rec_hash in seen_hashes:
            duplicates += 1
            continue

        seen_hashes.add(rec_hash)
        unique.append(rec)

    return DeduplicationResult(unique_records=tuple(unique), duplicate_count=duplicates)


def compute_server_reset_window(
    utc_iso: str,
    server_timezone: str,
    *,
    reset_hour: int = 4,
    weekly_reset_weekday: int = 0,
) -> ServerResetWindow:
    """严格按账号 server_timezone 计算日/周游戏重置边界（兼容固定偏移与夏令时 IANA 时区）。

    Args:
        utc_iso: 当前 UTC ISO-8601 时间。
        server_timezone: 账号服务器 IANA 时区（如 Etc/GMT-8 或 America/New_York）。
        reset_hour: 每日服务器重置小时（默认凌晨 4:00）。
        weekly_reset_weekday: 每周重置星期几（0=周一 .. 6=周日）。
    """
    if not (0 <= reset_hour <= 23):
        raise ValueError(f"reset_hour 必须在 0..23 之间，当前为 {reset_hour}。")
    if not (0 <= weekly_reset_weekday <= 6):
        raise ValueError(f"weekly_reset_weekday 必须在 0..6 之间，当前为 {weekly_reset_weekday}。")

    tz_name = validate_iana_timezone(server_timezone)
    tz = ZoneInfo(tz_name)
    utc_dt = parse_utc_iso8601(utc_iso)
    local_dt = utc_dt.astimezone(tz)

    # 游戏日归属：若早于 reset_hour，则仍属于前一个游戏日
    if local_dt.hour < reset_hour:
        game_day = (local_dt - timedelta(days=1)).date()
        next_daily_local = datetime(
            local_dt.year, local_dt.month, local_dt.day, reset_hour, 0, 0, tzinfo=tz
        )
    else:
        game_day = local_dt.date()
        next_day_date = game_day + timedelta(days=1)
        next_daily_local = datetime(
            next_day_date.year, next_day_date.month, next_day_date.day, reset_hour, 0, 0, tzinfo=tz
        )

    # 游戏周归属（以 game_day 所在周的 weekly_reset_weekday 为起算日）
    days_since_week_start = (game_day.weekday() - weekly_reset_weekday) % 7
    week_start_date = game_day - timedelta(days=days_since_week_start)
    next_week_date = week_start_date + timedelta(days=7)
    next_weekly_local = datetime(
        next_week_date.year, next_week_date.month, next_week_date.day, reset_hour, 0, 0, tzinfo=tz
    )

    return ServerResetWindow(
        server_timezone=tz_name,
        server_local_time=local_dt.strftime("%Y-%m-%d %H:%M:%S %Z"),
        game_date=game_day.isoformat(),
        next_daily_reset_utc=next_daily_local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        game_week_start_date=week_start_date.isoformat(),
        next_weekly_reset_utc=next_weekly_local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
