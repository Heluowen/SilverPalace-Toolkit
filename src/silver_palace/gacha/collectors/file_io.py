"""SPGF v1（UIGF v4 风格）JSON 与 UTF-8-BOM CSV（防公式注入）往返导入导出及演示数据加载。"""

from __future__ import annotations

import csv
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

from pydantic import ValidationError

from silver_palace import APP_NAME, __version__
from silver_palace.config_loader import ItemsConfig, format_validation_error
from silver_palace.models.database import Database
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    DEFAULT_SERVER_TIMEZONE,
    Account,
    GachaRecord,
    GachaRecordInput,
    ItemType,
    RarityType,
    RecordSourceType,
    RegionType,
    SpgfAccountBlock,
    SpgfDocument,
    SpgfInfo,
    SpgfRecordItem,
    local_time_to_utc_iso8601,
    normalize_utc_iso8601,
    redact_sensitive_mapping,
    utc_now_iso8601,
    validate_iana_timezone,
)
from silver_palace.paths import AppPaths, reject_unsafe_path

CSV_FORMULA_PREFIXES: Final[tuple[str, ...]] = ("=", "+", "-", "@", "\t", "\r")
CSV_COLUMNS: Final[tuple[str, ...]] = (
    "uid",
    "region",
    "server_timezone",
    "nickname",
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
    "extra_json",
)


class FileIOError(ValueError):
    """SPGF JSON 或 CSV 导入导出格式错误时抛出。"""


@dataclass(frozen=True, slots=True)
class FileImportSummary:
    """文件导入结果汇总。"""

    accounts_touched: int
    total_records_read: int
    inserted_count: int
    skipped_count: int
    unknown_item_count: int
    source_batch_id: str


def sanitize_csv_cell(value: object) -> str:
    """CSV 导出防公式注入（P2-SEC-04）：中和以 = + - @ \\t \\r 开头的单元格。"""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


def unsanitize_csv_cell(text: str) -> str:
    """还原导出时注入的单引号中和前缀，保障 CSV 往返一致。"""
    if len(text) >= 2 and text[0] == "'" and text[1] in CSV_FORMULA_PREFIXES:
        return text[1:]
    return text


def _extract_spgf_extra(record: GachaRecord) -> dict[str, Any]:
    if not record.raw_payload:
        return {}
    extra = record.raw_payload.get("spgf_extra")
    if isinstance(extra, dict):
        return {str(k): v for k, v in extra.items()}
    return {}


def _resolve_item_mapping(
    *,
    item_id: str | None,
    item_name: str,
    item_type: ItemType,
    items_config: ItemsConfig | None,
) -> tuple[str | None, ItemType, str]:
    """根据 items.json 映射规范 item_id 与 item_type；匹配不到保留原始值不猜测（P1-DB-04）。"""
    if items_config is None:
        return item_id, item_type, "1.0"

    matched = items_config.resolve_item(item_id=item_id, item_name=item_name)
    if matched is not None:
        return matched.item_id, matched.item_type, items_config.schema_version

    # 词典中未匹配：若原本指定了 item_id 也不盲信为已存在，但仅当原本为空保持 None
    return item_id, item_type, items_config.schema_version


def _select_accounts(db: Database, account_ids: Sequence[int] | None) -> list[Account]:
    all_accounts = db.list_accounts()
    if account_ids is None:
        return all_accounts
    wanted = set(account_ids)
    return [acct for acct in all_accounts if acct.id in wanted]


def export_spgf_json(
    db: Database,
    output_path: Path,
    *,
    account_ids: Sequence[int] | None = None,
) -> SpgfDocument:
    """导出多账号 SPGF v1 JSON 文件（含跨时区信息与未知扩展字段透传）。"""
    safe_out = reject_unsafe_path(output_path, allow_missing=True).resolve()
    safe_out.parent.mkdir(parents=True, exist_ok=True)

    accounts = _select_accounts(db, account_ids)
    account_blocks: list[SpgfAccountBlock] = []

    for acct in accounts:
        if acct.id is None:
            raise FileIOError(f"账号 '{acct.uid}' 缺少数据库主键 ID。")
        db_records = db.list_records(acct.id)
        spgf_items: list[SpgfRecordItem] = []
        for rec in db_records:
            extra_fields = _extract_spgf_extra(rec)
            item_payload: dict[str, Any] = {
                "remote_id": rec.remote_id,
                "pool_type": rec.pool_type,
                "banner_id": rec.banner_id,
                "item_id": rec.item_id,
                "raw_item_id": rec.raw_item_id,
                "item_name": rec.item_name,
                "item_type": rec.item_type,
                "rarity": rec.rarity,
                "is_rate_up": rec.is_rate_up,
                "is_manual_override": rec.is_manual_override,
                "pulled_at": rec.pulled_at,
                "source_order": rec.source_order,
                "seq_in_batch": rec.seq_in_batch,
                **extra_fields,
            }
            spgf_items.append(SpgfRecordItem.model_validate(item_payload))

        account_blocks.append(
            SpgfAccountBlock(
                uid=acct.uid,
                region=acct.region,
                region_time_zone=acct.server_timezone,
                nickname=acct.nickname,
                list=spgf_items,
            )
        )

    doc = SpgfDocument(
        info=SpgfInfo(
            spgf_version="1.0",
            export_app=APP_NAME,
            export_app_version=__version__,
            export_timestamp=utc_now_iso8601(),
        ),
        accounts=account_blocks,
    )
    serialized = doc.model_dump(mode="json", by_alias=True)
    safe_out.write_text(
        json.dumps(serialized, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return doc


def import_spgf_json(
    db: Database,
    input_path: Path,
    *,
    items_config: ItemsConfig | None = None,
    source_override: RecordSourceType = "import",
) -> FileImportSummary:
    """导入 SPGF v1 JSON 文件（支持多账号、跨时区、未知扩展字段容错与幂等去重）。"""
    safe_in = reject_unsafe_path(input_path, allow_missing=False).resolve()
    try:
        raw_text = safe_in.read_text(encoding="utf-8-sig")
        raw_obj = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        raise FileIOError(f"无法读取或解析 SPGF JSON 文件 '{safe_in.name}'：{exc}") from exc

    try:
        doc = SpgfDocument.model_validate(raw_obj)
    except ValidationError as exc:
        raise FileIOError(format_validation_error(exc, safe_in.name)) from exc

    batch_id = f"spgf_{uuid.uuid4().hex[:12]}"
    total_read = 0
    total_inserted = 0
    total_skipped = 0
    unknown_items = 0
    accounts_touched = 0

    for block in doc.accounts:
        acct = db.create_or_get_account(
            block.uid,
            region=block.region,
            nickname=block.nickname,
            server_timezone=block.region_time_zone,
        )
        if acct.id is None:
            raise FileIOError(f"账号 '{block.uid}' 缺少数据库主键 ID。")
        accounts_touched += 1

        to_insert: list[GachaRecordInput] = []
        for row_idx, item in enumerate(block.records):
            total_read += 1
            mapped_id, mapped_type, map_ver = _resolve_item_mapping(
                item_id=item.item_id,
                item_name=item.item_name,
                item_type=item.item_type,
                items_config=items_config,
            )
            if mapped_id is None or mapped_type == "unknown":
                unknown_items += 1

            extra_data = dict(item.model_extra) if item.model_extra else {}
            raw_payload: dict[str, Any] | None = None
            if extra_data:
                safe_extra = redact_sensitive_mapping(extra_data)
                raw_payload = {"spgf_extra": safe_extra}

            to_insert.append(
                GachaRecordInput(
                    remote_id=item.remote_id,
                    pool_type=item.pool_type,
                    banner_id=item.banner_id,
                    item_id=mapped_id,
                    raw_item_id=item.raw_item_id,
                    item_name=item.item_name,
                    item_type=mapped_type,
                    rarity=item.rarity,
                    is_rate_up=item.is_rate_up,
                    is_manual_override=item.is_manual_override,
                    pulled_at=item.pulled_at,
                    source_order=item.source_order,
                    seq_in_batch=item.seq_in_batch,
                    source_batch_id=batch_id,
                    source_row_index=row_idx,
                    mapping_version=map_ver,
                    source=source_override,
                    raw_payload=raw_payload,
                )
            )

        res = db.insert_records(acct.id, to_insert)
        total_inserted += res.inserted_count
        total_skipped += res.skipped_count

    return FileImportSummary(
        accounts_touched=accounts_touched,
        total_records_read=total_read,
        inserted_count=total_inserted,
        skipped_count=total_skipped,
        unknown_item_count=unknown_items,
        source_batch_id=batch_id,
    )


def import_demo_data(
    db: Database,
    paths: AppPaths,
    *,
    items_config: ItemsConfig | None = None,
) -> FileImportSummary:
    """一键导入内置演示用 SPGF v1 破幕样例数据（纯离线体验闭环）。"""
    demo_file = paths.bundled_assets_dir / "sample_gacha_spgf.json"
    if not demo_file.is_file():
        raise FileIOError(f"缺少内置演示数据文件：{demo_file}")
    return import_spgf_json(db, demo_file, items_config=items_config, source_override="demo")


def export_csv(
    db: Database,
    output_path: Path,
    *,
    account_ids: Sequence[int] | None = None,
) -> int:
    """导出 UTF-8 with BOM CSV，全量中和 = + - @ \\t \\r 防公式注入（P2-SEC-04）。"""
    safe_out = reject_unsafe_path(output_path, allow_missing=True).resolve()
    safe_out.parent.mkdir(parents=True, exist_ok=True)

    accounts = _select_accounts(db, account_ids)
    written = 0

    with safe_out.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(CSV_COLUMNS)
        for acct in accounts:
            if acct.id is None:
                raise FileIOError(f"账号 '{acct.uid}' 缺少数据库主键 ID。")
            for rec in db.list_records(acct.id):
                extra = _extract_spgf_extra(rec)
                extra_text = json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else ""
                row_values: list[object] = [
                    acct.uid,
                    acct.region,
                    acct.server_timezone,
                    acct.nickname,
                    rec.remote_id or "",
                    rec.pool_type,
                    rec.banner_id or "",
                    rec.item_id or "",
                    rec.raw_item_id or "",
                    rec.item_name,
                    rec.item_type,
                    rec.rarity,
                    "" if rec.is_rate_up is None else ("1" if rec.is_rate_up else "0"),
                    "1" if rec.is_manual_override else "0",
                    rec.pulled_at,
                    "" if rec.source_order is None else rec.source_order,
                    rec.seq_in_batch,
                    extra_text,
                ]
                writer.writerow([sanitize_csv_cell(v) for v in row_values])
                written += 1

    return written


def _parse_optional_bool(raw: str) -> bool | None:
    cleaned = raw.strip().lower()
    if cleaned == "":
        return None
    if cleaned in ("1", "true", "yes"):
        return True
    if cleaned in ("0", "false", "no"):
        return False
    raise FileIOError(f"非法的布尔字段值：'{raw}'")


def _parse_optional_int(raw: str, field_name: str) -> int | None:
    cleaned = raw.strip()
    if cleaned == "":
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise FileIOError(f"CSV 字段 '{field_name}' 需要整数，实际为：'{raw}'") from exc


def import_csv(
    db: Database,
    input_path: Path,
    *,
    items_config: ItemsConfig | None = None,
    default_uid: str | None = None,
    default_region: RegionType = "cn",
    default_timezone: str = DEFAULT_SERVER_TIMEZONE,
    default_nickname: str = "白银侦探",
) -> FileImportSummary:
    """导入 UTF-8 / UTF-8-BOM CSV（支持多账号往返、跨时区转换、公式中和还原与幂等去重）。"""
    safe_in = reject_unsafe_path(input_path, allow_missing=False).resolve()
    validate_iana_timezone(default_timezone)

    batch_id = f"csv_{uuid.uuid4().hex[:12]}"
    grouped_accounts: dict[tuple[str, RegionType], tuple[str, str, list[GachaRecordInput]]] = {}
    total_read = 0
    unknown_items = 0

    try:
        with safe_in.open("r", encoding="utf-8-sig", newline="") as fp:
            reader = csv.DictReader(fp)
            if not reader.fieldnames:
                raise FileIOError("CSV 文件缺少表头。")

            required_min = {"pool_type", "item_name", "rarity", "pulled_at"}
            missing_cols = sorted(required_min - set(reader.fieldnames))
            if missing_cols:
                raise FileIOError(f"CSV 缺少必需列：{', '.join(missing_cols)}")

            for row_idx, raw_row in enumerate(reader):
                total_read += 1
                row = {k: unsanitize_csv_cell(v or "") for k, v in raw_row.items() if k is not None}

                uid = row.get("uid", "").strip() or (default_uid or "")
                if not uid:
                    raise FileIOError(f"第 {row_idx + 2} 行缺少 uid，且未提供默认 default_uid。")

                raw_region = row.get("region", "").strip() or default_region
                if raw_region not in ("cn", "global"):
                    raise FileIOError(f"第 {row_idx + 2} 行包含非法 region：'{raw_region}'")
                region = cast(RegionType, raw_region)

                server_tz = row.get("server_timezone", "").strip() or default_timezone
                try:
                    validate_iana_timezone(server_tz)
                except ValueError as exc:
                    raise FileIOError(f"第 {row_idx + 2} 行 {exc}") from exc
                nickname = row.get("nickname", "").strip() or default_nickname

                raw_pool = row.get("pool_type", "").strip()
                if raw_pool not in ALL_POOL_TYPES:
                    raise FileIOError(f"第 {row_idx + 2} 行包含非法 pool_type：'{raw_pool}'")
                pool_type = raw_pool

                item_name = row.get("item_name", "")
                if not item_name.strip():
                    raise FileIOError(f"第 {row_idx + 2} 行 item_name 不能为空。")

                raw_rarity = _parse_optional_int(row.get("rarity", ""), "rarity")
                if raw_rarity not in (3, 4, 5):
                    raise FileIOError(f"第 {row_idx + 2} 行包含非法 rarity：'{raw_rarity}'")
                rarity = cast(RarityType, raw_rarity)

                raw_pulled = row.get("pulled_at", "").strip()
                try:
                    pulled_utc = normalize_utc_iso8601(raw_pulled)
                except ValueError:
                    try:
                        pulled_utc = local_time_to_utc_iso8601(raw_pulled, server_tz)
                    except ValueError as exc:
                        raise FileIOError(
                            f"第 {row_idx + 2} 行 pulled_at 时间格式非法：{exc}"
                        ) from exc

                raw_item_type = row.get("item_type", "").strip() or "unknown"
                if raw_item_type not in ("character", "motive", "unknown"):
                    raise FileIOError(f"第 {row_idx + 2} 行包含非法 item_type：'{raw_item_type}'")
                item_type = cast(ItemType, raw_item_type)

                raw_item_id_col = row.get("item_id", "").strip() or None
                mapped_id, mapped_type, map_ver = _resolve_item_mapping(
                    item_id=raw_item_id_col,
                    item_name=item_name,
                    item_type=item_type,
                    items_config=items_config,
                )
                if mapped_id is None or mapped_type == "unknown":
                    unknown_items += 1

                source_order = _parse_optional_int(row.get("source_order", ""), "source_order")
                seq_in_batch = _parse_optional_int(row.get("seq_in_batch", ""), "seq_in_batch") or 0
                is_rate_up = _parse_optional_bool(row.get("is_rate_up", ""))
                is_manual = _parse_optional_bool(row.get("is_manual_override", "")) or False

                raw_payload: dict[str, Any] | None = None
                extra_text = row.get("extra_json", "").strip()
                if extra_text:
                    try:
                        parsed_extra = json.loads(extra_text)
                    except json.JSONDecodeError as exc:
                        raise FileIOError(
                            f"第 {row_idx + 2} 行 extra_json 不是合法 JSON：{exc}"
                        ) from exc
                    if isinstance(parsed_extra, dict) and parsed_extra:
                        raw_payload = {"spgf_extra": parsed_extra}

                try:
                    rec_input = GachaRecordInput(
                        remote_id=row.get("remote_id", "").strip() or None,
                        pool_type=pool_type,
                        banner_id=row.get("banner_id", "").strip() or None,
                        item_id=mapped_id,
                        raw_item_id=row.get("raw_item_id", "").strip() or None,
                        item_name=item_name,
                        item_type=mapped_type,
                        rarity=rarity,
                        is_rate_up=is_rate_up,
                        is_manual_override=is_manual,
                        pulled_at=pulled_utc,
                        source_order=source_order,
                        seq_in_batch=seq_in_batch,
                        source_batch_id=batch_id,
                        source_row_index=row_idx,
                        mapping_version=map_ver,
                        source="import",
                        raw_payload=raw_payload,
                    )
                except ValidationError as exc:
                    detail = format_validation_error(exc, safe_in.name)
                    raise FileIOError(f"第 {row_idx + 2} 行记录字段校验失败：{detail}") from exc

                key = (uid, region)
                if key not in grouped_accounts:
                    grouped_accounts[key] = (nickname, server_tz, [])
                grouped_accounts[key][2].append(rec_input)
    except OSError as exc:
        raise FileIOError(f"无法读取 CSV 文件 '{safe_in.name}'：{exc}") from exc

    total_inserted = 0
    total_skipped = 0
    for (uid, region), (nickname, server_tz, records) in grouped_accounts.items():
        acct = db.create_or_get_account(
            uid,
            region=region,
            nickname=nickname,
            server_timezone=server_tz,
        )
        if acct.id is None:
            raise FileIOError(f"账号 '{uid}' 缺少数据库主键 ID。")
        res = db.insert_records(acct.id, records)
        total_inserted += res.inserted_count
        total_skipped += res.skipped_count

    return FileImportSummary(
        accounts_touched=len(grouped_accounts),
        total_records_read=total_read,
        inserted_count=total_inserted,
        skipped_count=total_skipped,
        unknown_item_count=unknown_items,
        source_batch_id=batch_id,
    )
