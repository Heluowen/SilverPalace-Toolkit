"""v1.0 核心 Pydantic v2 领域模型、UTC 时间规范、指纹算法与凭据脱敏工具。"""

from __future__ import annotations

import functools
import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

PoolType = Literal[
    "limited_drama",
    "limited_monologue",
    "standard_drama",
    "standard_monologue",
    "debut_drama",
]
ALL_POOL_TYPES: Final[tuple[PoolType, ...]] = (
    "limited_drama",
    "limited_monologue",
    "standard_drama",
    "standard_monologue",
    "debut_drama",
)

RegionType = Literal["cn", "global"]
ItemType = Literal["character", "motive", "unknown"]
RarityType = Literal[3, 4, 5]
RecordSourceType = Literal["http_cache", "http_manual_url", "import", "manual", "demo"]
EditOperationType = Literal["update", "delete", "insert", "recalc"]
RosterSourceType = Literal["story", "event", "shop", "manual"]
ChecklistCategory = Literal["daily", "weekly"]

HASH_VERSION_V1: Final[int] = 1
DEFAULT_SERVER_TIMEZONE: Final[str] = "Etc/GMT-8"
DEFAULT_SENSITIVE_KEYS: Final[tuple[str, ...]] = (
    "authkey",
    "token",
    "ticket",
    "sign",
    "session",
    "authorization",
    "cookie",
    "secret",
)


def utc_now_iso8601() -> str:
    """返回当前 UTC 时间的标准 ISO-8601 字符串（YYYY-MM-DDTHH:MM:SSZ）。"""
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@functools.lru_cache(maxsize=64)
def _get_zoneinfo(tz_name: str) -> ZoneInfo:
    return ZoneInfo(tz_name)


def validate_iana_timezone(tz_name: str) -> str:
    """校验并返回合法的 IANA 时区名称（如 Etc/GMT-8、Asia/Shanghai、America/New_York）。"""
    cleaned = tz_name.strip()
    if not cleaned:
        raise ValueError("服务器时区不能为空。")
    try:
        _get_zoneinfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"非法的 IANA 服务器时区：'{tz_name}'") from exc
    return cleaned


def parse_utc_iso8601(value: str) -> datetime:
    """解析带明确时区信息的 ISO-8601 时间字符串并统一转换为 UTC datetime。"""
    raw = value.strip()
    if not raw:
        raise ValueError("时间字符串不能为空。")
    normalized_input = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized_input)
    except ValueError as exc:
        raise ValueError(f"非法 ISO-8601 时间格式：'{value}'") from exc
    if dt.tzinfo is None:
        raise ValueError(f"时间 '{value}' 缺少明确时区后缀（必须为 UTC 'Z' 或含显式偏移量）。")
    try:
        return dt.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError(f"时间 '{value}' 超出合法日期范围。") from exc


def normalize_utc_iso8601(value: str | datetime) -> str:
    """规范化任意带时区的 datetime 或 ISO-8601 字符串为 'YYYY-MM-DDTHH:MM:SSZ'。"""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("datetime 对象缺少时区信息，无法安全转换为 UTC。")
        try:
            dt = value.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("datetime 对象超出合法日期范围。") from exc
    else:
        dt = parse_utc_iso8601(value)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def local_time_to_utc_iso8601(local_time_str: str, server_timezone: str) -> str:
    """将无时区服务器本地时间（如 '2026-12-14 10:00:00'）按服务器时区转为 UTC ISO-8601。"""
    tz_name = validate_iana_timezone(server_timezone)
    cleaned = local_time_str.strip()
    if not cleaned:
        raise ValueError("本地时间字符串不能为空。")
    normalized_input = f"{cleaned[:-1]}+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(normalized_input)
    except ValueError as exc:
        raise ValueError(f"无法解析时间字符串：'{local_time_str}'") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_get_zoneinfo(tz_name))
    try:
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OverflowError as exc:
        raise ValueError(f"时间 '{local_time_str}' 超出合法日期范围。") from exc


def format_in_server_timezone(utc_iso: str, server_timezone: str) -> str:
    """将库内 UTC ISO-8601 时间按账号服务器时区格式化，完全不受本机操作系统时区影响。"""
    tz = _get_zoneinfo(validate_iana_timezone(server_timezone))
    dt = parse_utc_iso8601(utc_iso).astimezone(tz)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def compute_record_hash(
    *,
    uid: str,
    region: str,
    pool_type: str,
    pulled_at: str,
    seq_in_batch: int,
    item_name: str,
    rarity: int,
    hash_version: int = HASH_VERSION_V1,
) -> str:
    """计算确定性破幕记录指纹（hash_version=1）。

    采用长度前缀 + 不可见 \\x1f 单元分隔符，空值统一编码为 \\x00，
    彻底消除字段拼接歧义，并包含 uid 与 region 保障多账号隔离。
    """
    if hash_version != HASH_VERSION_V1:
        raise ValueError(f"不支持的指纹算法版本：{hash_version}")

    pulled_utc = normalize_utc_iso8601(pulled_at)
    raw_fields: tuple[str | None, ...] = (
        f"v{hash_version}",
        uid,
        region,
        pool_type,
        pulled_utc,
        str(seq_in_batch),
        item_name,
        str(rarity),
    )
    encoded_parts: list[str] = []
    for field in raw_fields:
        token = "\x00" if field is None else field
        encoded_parts.append(f"{len(token)}:{token}")

    payload = "\x1f".join(encoded_parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def redact_sensitive_text(text: str, extra_keys: Iterable[str] = ()) -> str:
    """对日志、错误消息或 URL 中的敏感凭据（含 access_token/auth_sign 等变体）执行脱敏。"""
    keys = {k.strip().lower() for k in (*DEFAULT_SENSITIVE_KEYS, *extra_keys) if k.strip()}
    if not keys or not text:
        return text

    key_pattern = "|".join(re.escape(k) for k in sorted(keys))
    # 兼容复合敏感键（如 access_token、auth_sign、x-auth-token、session_id 等）
    compound_key = (
        rf"(?:[a-z0-9]+(?:[-_][a-z0-9]+)*[-_])?(?:{key_pattern})"
        r"(?:[-_](?:id|key|val|value|hash|code|str))?"
    )

    # 1. URL 查询参数：?authkey=xxxx / &access_token=xxxx
    query_re = re.compile(
        rf"(?i)([?&](?:{compound_key})=)([^&\s\"'<>#]+)",
    )
    redacted = query_re.sub(r"\1[REDACTED]", text)

    # 2. 带引号的 JSON / 键值凭据（支持值内含空格，如 "access_token": "Bearer abc 123"）
    quoted_kv_re = re.compile(
        rf"""(?i)(["'](?:{compound_key})["']\s*[:=]\s*)(["'])(?:Bearer\s+)?(?:[^"'\\]|\\.)*\2""",
    )
    redacted = quoted_kv_re.sub(r"\1\2[REDACTED]\2", redacted)

    # 3. 非引号形式的 Header 或键值：Authorization: Bearer xxxx / access_token=xxxx
    bare_kv_re = re.compile(
        rf"(?i)(\b(?:{compound_key})\s*[:=]\s*)(?:Bearer\s+)?([^\"',\s&;}}]+)",
    )
    redacted = bare_kv_re.sub(r"\1[REDACTED]", redacted)
    return redacted


def _is_sensitive_key_name(key_name: str, keys: set[str]) -> bool:
    low = key_name.strip().lower()
    if low in keys:
        return True
    tokens = [tok for tok in re.split(r"[-_]+", low) if tok]
    return any(tok in keys for tok in tokens)


def redact_sensitive_mapping(
    value: Any,
    extra_keys: Iterable[str] = (),
    *,
    max_depth: int = 32,
) -> Any:
    """递归对结构化字典/列表脱敏（带最大深度保护防 RecursionError，兼容复合敏感键名）。"""
    keys = {k.strip().lower() for k in (*DEFAULT_SENSITIVE_KEYS, *extra_keys) if k.strip()}

    def _walk(node: Any, depth: int) -> Any:
        if depth > max_depth:
            raise ValueError(f"结构化扩展字段嵌套深度超过安全上限（{max_depth} 层）。")
        if isinstance(node, dict):
            cleaned: dict[str, Any] = {}
            for raw_k, raw_v in node.items():
                k_str = str(raw_k)
                if _is_sensitive_key_name(k_str, keys):
                    cleaned[k_str] = "[REDACTED]"
                else:
                    cleaned[k_str] = _walk(raw_v, depth + 1)
            return cleaned
        if isinstance(node, list):
            return [_walk(item, depth + 1) for item in node]
        if isinstance(node, str):
            return redact_sensitive_text(node, extra_keys=keys)
        return node

    return _walk(value, 0)


def mask_uid(uid: str) -> str:
    """对 UID 进行隐私打码（默认隐藏模式下外部展示使用）。"""
    cleaned = uid.strip()
    if len(cleaned) <= 4:
        return "****"
    return f"{cleaned[:2]}{'*' * (len(cleaned) - 4)}{cleaned[-2:]}"


class Account(BaseModel):
    """本地多账号档案模型。"""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    uid: str = Field(min_length=1, max_length=64)
    nickname: str = Field(default="白银侦探", min_length=1, max_length=64)
    region: RegionType = "cn"
    server_timezone: str = DEFAULT_SERVER_TIMEZONE
    created_at: str = Field(default_factory=utc_now_iso8601)

    @field_validator("uid", "nickname")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("字段不可为空白字符。")
        return cleaned

    @field_validator("server_timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        return validate_iana_timezone(value)

    @field_validator("created_at")
    @classmethod
    def _check_created_at(cls, value: str) -> str:
        return normalize_utc_iso8601(value)


class GachaRecordInput(BaseModel):
    """写入数据库前的标准化破幕记录输入模型。"""

    model_config = ConfigDict(extra="forbid")

    remote_id: str | None = None
    pool_type: PoolType
    banner_id: str | None = None
    item_id: str | None = None
    raw_item_id: str | None = None
    item_name: str = Field(min_length=1, max_length=128)
    item_type: ItemType = "unknown"
    rarity: RarityType
    is_rate_up: bool | None = None
    is_manual_override: bool = False
    pulled_at: str
    source_order: int | None = None
    seq_in_batch: int = Field(default=0, ge=0)
    source_batch_id: str = ""
    source_row_index: int = Field(default=0, ge=0)
    mapping_version: str = "1.0"
    source: RecordSourceType = "import"
    raw_payload: dict[str, Any] | None = None

    @field_validator("remote_id", "banner_id", "item_id", "raw_item_id")
    @classmethod
    def _empty_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @field_validator("item_name")
    @classmethod
    def _clean_item_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("物品名称不能为空。")
        return cleaned

    @field_validator("pulled_at")
    @classmethod
    def _check_pulled_at(cls, value: str) -> str:
        return normalize_utc_iso8601(value)


class GachaRecord(GachaRecordInput):
    """数据库持久化后的完整破幕记录模型。"""

    id: int
    account_id: int
    hash_version: int = HASH_VERSION_V1
    record_hash: str
    created_at: str

    @field_validator("created_at")
    @classmethod
    def _check_created_at(cls, value: str) -> str:
        return normalize_utc_iso8601(value)


class EditHistoryEntry(BaseModel):
    """历史记录操作日志 / 撤销快照模型。"""

    model_config = ConfigDict(extra="forbid")

    id: int
    account_id: int
    operation_type: EditOperationType
    affected_count: int = Field(ge=0)
    before_json: str
    after_json: str
    undone: bool = False
    created_at: str


class LuckSnapshot(BaseModel):
    """欧非评估快照模型（保留随机种子、规则哈希与算法版本以保障 100% 复现）。"""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    account_id: int
    total_pulls: int = Field(ge=0)
    composite_score: float
    grade: str = Field(min_length=1, max_length=16)
    title: str = Field(min_length=1, max_length=64)
    seed_used: int
    rules_hash: str = Field(min_length=1)
    algorithm_version: str = Field(min_length=1)
    snapshot_json: str
    created_at: str = Field(default_factory=utc_now_iso8601)

    @field_validator("created_at")
    @classmethod
    def _check_created_at(cls, value: str) -> str:
        return normalize_utc_iso8601(value)


class SpgfInfo(BaseModel):
    """SPGF v1（参考 UIGF v4）顶层导出元信息。"""

    model_config = ConfigDict(extra="allow")

    spgf_version: Literal["1.0"] = "1.0"
    export_app: str = "SilverPalace-Toolkit"
    export_app_version: str = "0.1.0"
    export_timestamp: str | int = Field(default_factory=utc_now_iso8601)


class SpgfRecordItem(BaseModel):
    """SPGF v1 单条破幕记录（支持未知扩展字段透传容错，严格对齐核心字段非空与长度约束）。"""

    model_config = ConfigDict(extra="allow")

    remote_id: str | None = None
    pool_type: PoolType
    banner_id: str | None = None
    item_id: str | None = None
    raw_item_id: str | None = None
    item_name: str = Field(min_length=1, max_length=128)
    item_type: ItemType = "unknown"
    rarity: RarityType
    is_rate_up: bool | None = None
    is_manual_override: bool = False
    pulled_at: str
    source_order: int | None = None
    seq_in_batch: int = Field(default=0, ge=0)

    @field_validator("item_name")
    @classmethod
    def _clean_item_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("物品名称不能为空白字符。")
        if len(cleaned) > 128:
            raise ValueError("物品名称长度不可超过 128 个字符。")
        return cleaned

    @field_validator("pulled_at")
    @classmethod
    def _check_pulled_at(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("pulled_at 不能为空。")
        try:
            return normalize_utc_iso8601(cleaned)
        except ValueError:
            # 暂留合法的本地 ISO 时间字符串，由外层 SpgfAccountBlock 依据 region_time_zone 转为 UTC
            try:
                datetime.fromisoformat(cleaned)
            except ValueError as exc:
                raise ValueError(f"非法时间格式：'{value}'") from exc
            return cleaned


class SpgfAccountBlock(BaseModel):
    """SPGF v1 账号数据块（支持多账号导出与跨时区恢复，兼容 region_time_zone/server_timezone）。"""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    uid: str = Field(min_length=1, max_length=64)
    region: RegionType = "cn"
    region_time_zone: str = Field(
        default=DEFAULT_SERVER_TIMEZONE,
        validation_alias=AliasChoices("region_time_zone", "server_timezone"),
    )
    nickname: str = Field(default="白银侦探", min_length=1, max_length=64)
    records: list[SpgfRecordItem] = Field(
        default_factory=list,
        alias="list",
        serialization_alias="list",
    )

    @field_validator("uid", "nickname")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("账号 uid 与 nickname 不可为空白字符。")
        return cleaned

    @field_validator("region_time_zone")
    @classmethod
    def _check_tz(cls, value: str) -> str:
        return validate_iana_timezone(value)

    @model_validator(mode="after")
    def _normalize_record_timestamps(self) -> SpgfAccountBlock:
        for item in self.records:
            try:
                item.pulled_at = normalize_utc_iso8601(item.pulled_at)
            except ValueError:
                item.pulled_at = local_time_to_utc_iso8601(item.pulled_at, self.region_time_zone)
        return self


class SpgfDocument(BaseModel):
    """SPGF v1 开放互通 JSON 根文档。"""

    model_config = ConfigDict(extra="allow")

    info: SpgfInfo
    accounts: list[SpgfAccountBlock] = Field(default_factory=list)


class RosterOverride(BaseModel):
    """v1.1 图鉴非抽卡持有补录（主线加入、活动白送、商店兑换等，按规范化 item_id 关联）。"""

    model_config = ConfigDict(extra="forbid")

    account_id: int = Field(ge=1)
    item_id: str = Field(min_length=1, max_length=128)
    extra_copies: int = Field(default=1, ge=0, le=99)
    source_tag: RosterSourceType = "event"
    note: str = Field(default="", max_length=256)
    updated_at: str = Field(default_factory=utc_now_iso8601)

    @field_validator("item_id")
    @classmethod
    def _clean_item_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("item_id 不能为空。")
        return cleaned

    @field_validator("note")
    @classmethod
    def _clean_note(cls, value: str) -> str:
        return value.strip()

    @field_validator("updated_at")
    @classmethod
    def _check_updated_at(cls, value: str) -> str:
        return normalize_utc_iso8601(value)


class StaminaPoolState(BaseModel):
    """v1.1 账号双体力池（活力 / 闲暇时间）本地校准锚点（零内存读取）。"""

    model_config = ConfigDict(extra="forbid")

    account_id: int = Field(ge=1)
    pool_key: str = Field(min_length=1, max_length=64)
    recorded_value: int = Field(ge=0, le=9999)
    recorded_at: str = Field(default_factory=utc_now_iso8601)
    updated_at: str = Field(default_factory=utc_now_iso8601)

    @field_validator("pool_key")
    @classmethod
    def _clean_pool_key(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("pool_key 不能为空。")
        return cleaned

    @field_validator("recorded_at", "updated_at")
    @classmethod
    def _check_ts(cls, value: str) -> str:
        return normalize_utc_iso8601(value)


class ChecklistItemState(BaseModel):
    """v1.1 账号每日/每周清账清单条目与最近完成周期键（跨日/跨周自动重置）。"""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    account_id: int = Field(ge=1)
    task_key: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=128)
    category: ChecklistCategory = "daily"
    is_custom: bool = False
    completed_cycle_key: str | None = Field(default=None, max_length=32)
    completed_at: str | None = None
    sort_order: int = 0
    created_at: str = Field(default_factory=utc_now_iso8601)

    @field_validator("task_key", "title")
    @classmethod
    def _clean_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("清单条目的 task_key 与 title 不能为空。")
        return cleaned

    @field_validator("completed_cycle_key")
    @classmethod
    def _clean_cycle_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("completed_at")
    @classmethod
    def _check_completed_at(cls, value: str | None) -> str | None:
        return normalize_utc_iso8601(value) if value is not None else None

    @field_validator("created_at")
    @classmethod
    def _check_created_at(cls, value: str) -> str:
        return normalize_utc_iso8601(value)
