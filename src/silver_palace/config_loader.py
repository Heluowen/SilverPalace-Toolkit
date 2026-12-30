"""静态配置 Schema 校验、跨文件交叉引用校验与社区 .zip 安全白名单/防炸弹原子替换。"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import shutil
import stat
import tempfile
import time
import uuid
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, TypeVar
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    ChecklistCategory,
    PoolType,
    RarityType,
    normalize_utc_iso8601,
    parse_utc_iso8601,
)
from silver_palace.paths import (
    AppPaths,
    PathSecurityError,
    ensure_user_dirs,
    ensure_within_root,
    has_ntfs_ads,
    has_windows_reserved_device_name,
    is_link_or_junction,
    is_unc_path,
    reject_unsafe_path,
)
from silver_palace.sharing.item_icons import (
    ALLOWED_ICON_EXTENSIONS,
    IconRegistry,
    IconSecurityError,
    is_safe_icon_filename,
    validate_icon_image,
)

# 社区 .zip 白名单与防炸弹硬阈值（P0-03）
MAX_COMMUNITY_ZIP_BYTES: Final[int] = 16 * 1024 * 1024  # 16 MB
MAX_COMMUNITY_ENTRIES: Final[int] = 2_000
MAX_COMMUNITY_SINGLE_FILE_BYTES: Final[int] = 4 * 1024 * 1024  # 4 MB
MAX_COMMUNITY_TOTAL_UNCOMPRESSED_BYTES: Final[int] = 64 * 1024 * 1024  # 64 MB
MAX_COMMUNITY_PATH_DEPTH: Final[int] = 4
MAX_COMMUNITY_COMPRESSION_RATIO: Final[float] = 50.0
COMPRESSION_RATIO_MIN_BYTES: Final[int] = 4096
STREAM_CHUNK_BYTES: Final[int] = 65_536

# 社区包仅允许静态游戏数据 JSON，严禁 api_profile/memory_profile/代码/库文件
ALLOWED_COMMUNITY_JSON_FILES: Final[frozenset[str]] = frozenset(
    {
        "rules.json",
        "banners.json",
        "items.json",
        "codex_meta.json",
        "schedule.json",
    }
)
EXPLICITLY_FORBIDDEN_FILES: Final[frozenset[str]] = frozenset(
    {
        "api_profile.json",
        "memory_profile.json",
    }
)
FORBIDDEN_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".py",
        ".pyc",
        ".pyd",
        ".exe",
        ".dll",
        ".so",
        ".ps1",
        ".bat",
        ".cmd",
        ".vbs",
        ".sh",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".ini",
        ".cfg",
    }
)

_TModel = TypeVar("_TModel", bound=BaseModel)


class ConfigValidationError(ValueError):
    """配置文件格式、Schema 或跨文件交叉引用校验失败时抛出可读中文错误。"""


class CommunityPackSecurityError(ValueError):
    """社区 .zip 数据包触发白名单、路径穿越、ZIP 炸弹、大图炸弹或可信等级红线时抛出。"""


def compute_config_content_hash(payload: dict[str, Any]) -> str:
    """对去除顶层 content_hash 字段后的规范化 JSON 计算 SHA256（格式：sha256:<hex>）。"""
    clean_payload = {k: v for k, v in payload.items() if k != "content_hash"}
    canonical = json.dumps(
        clean_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def format_validation_error(exc: ValidationError, filename: str) -> str:
    """将 Pydantic ValidationError 格式化为带文件名与精确字段路径的中文错误说明。"""
    lines = [f"配置文件 '{filename}' 校验失败："]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ())) or "<根对象>"
        err_type = err.get("type", "")
        msg = err.get("msg", "字段非法")
        if err_type == "extra_forbidden":
            reason = f"存在未知禁止字段（{msg}）"
        elif err_type == "missing":
            reason = "缺少必填字段"
        else:
            reason = msg
        lines.append(f"  - 字段 `{loc}`：{reason}")
    return "\n".join(lines)


_CONTENT_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class ConfigMetadataBase(BaseModel):
    """所有静态配置 JSON 统一的轻量化可信元数据头（P0-05）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    data_status: Literal["preview", "verified"]
    source: str = Field(min_length=1, max_length=256)
    verified_at: str | None = None
    content_hash: str = Field(min_length=1, max_length=128)

    @field_validator("source")
    @classmethod
    def _clean_source(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("元数据 source（数据来源）不能为空。")
        return cleaned

    @field_validator("verified_at")
    @classmethod
    def _check_verified_at(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_utc_iso8601(value)

    @field_validator("content_hash")
    @classmethod
    def _check_content_hash_prefix(cls, value: str) -> str:
        if not _CONTENT_HASH_RE.match(value):
            raise ValueError("content_hash 必须符合 'sha256:<64位小写十六进制>' 格式。")
        return value

    @model_validator(mode="after")
    def _check_trust_consistency(self) -> ConfigMetadataBase:
        if self.data_status == "verified" and self.verified_at is None:
            raise ValueError("data_status 为 'verified' 时必须填写合法的 verified_at UTC 时间。")
        return self


class CurrencyConfig(BaseModel):
    """抽卡货币与票券名称配置。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    per_pull: int = Field(gt=0, le=100_000)
    tickets: dict[str, str] = Field(default_factory=dict)

    @field_validator("tickets")
    @classmethod
    def _validate_tickets(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > len(ALL_POOL_TYPES):
            raise ValueError("tickets 卡池道具映射数量超出卡池上限。")
        cleaned: dict[str, str] = {}
        for k, v in value.items():
            if k not in ALL_POOL_TYPES:
                raise ValueError(f"tickets 包含未知卡池键：'{k}'")
            label = v.strip()
            if not label or len(label) > 64:
                raise ValueError(f"tickets['{k}'] 道具名称不能为空且不可超过 64 字符。")
            cleaned[k] = label
        return cleaned

    def ticket_name_for(self, pool_type: str) -> str:
        """返回指定卡池对应的破幕抽卡道具名称（如审视弹 / 解谜弹 / 演绎弹）。"""
        return self.tickets.get(pool_type, "破幕弹药")


class PoolRule(BaseModel):
    """单个卡池的保底、概率与重置规则（P1-GC-01：与统计引擎完全解耦）。"""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=64)
    category: Literal["character", "motive"]
    hard_pity: int = Field(ge=1, le=1000)
    soft_pity_start: int | None = Field(default=None, ge=1, le=1000)
    soft_pity_step: float = Field(default=0.0, ge=0.0, le=1.0)
    max_pulls: int | None = Field(default=None, ge=1, le=100_000)
    hard_pity_carries_over: bool
    hard_pity_resets_on: Literal["any_5star", "rate_up_5star"]
    pity_4star: int = Field(ge=1, le=100)
    pity_4star_up: int | None = Field(default=None, ge=1, le=200)
    base_rate_5star: float = Field(gt=0.0, le=1.0)
    base_rate_4star: float = Field(ge=0.0, le=1.0)
    base_rate_3star: float = Field(ge=0.0, le=1.0)
    comprehensive_rate_5star: float | None = Field(default=None, gt=0.0, le=1.0)
    comprehensive_rate_4star: float | None = Field(default=None, gt=0.0, le=1.0)
    rate_up_share_5star: float | None = Field(default=None, ge=0.0, le=1.0)
    rate_up_share_4star: float | None = Field(default=None, ge=0.0, le=1.0)
    pool_scope_note: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _validate_math_bounds(self) -> PoolRule:
        rate_sum = self.base_rate_5star + self.base_rate_4star + self.base_rate_3star
        if not math.isclose(rate_sum, 1.0, abs_tol=1e-6):
            raise ValueError(
                f"卡池 '{self.display_name}' 各星级基础概率之和必须为 1.0，当前为 {rate_sum:.6f}。"
            )

        if self.pity_4star > self.hard_pity:
            raise ValueError(
                f"卡池 '{self.display_name}' 四星保底（{self.pity_4star}）"
                f"不得大于五星硬保底（{self.hard_pity}）。"
            )

        if self.max_pulls is not None and self.max_pulls < self.hard_pity:
            raise ValueError(
                f"卡池 '{self.display_name}' 最大总抽数上限（{self.max_pulls}）"
                f"不得小于硬保底（{self.hard_pity}）。"
            )

        if self.soft_pity_start is not None:
            if self.soft_pity_start >= self.hard_pity:
                raise ValueError(
                    f"卡池 '{self.display_name}' 软保底起始抽数（{self.soft_pity_start}）"
                    f"必须严格小于硬保底（{self.hard_pity}）。"
                )
            if self.soft_pity_step <= 0.0:
                raise ValueError(
                    f"卡池 '{self.display_name}' 启用软保底时 soft_pity_step 必须大于 0。"
                )
        elif self.soft_pity_step > 0.0:
            raise ValueError(
                f"卡池 '{self.display_name}' 未设置 soft_pity_start 时，soft_pity_step 必须为 0。"
            )

        if self.hard_pity_resets_on == "rate_up_5star" and self.rate_up_share_5star == 0.0:
            raise ValueError(
                f"卡池 '{self.display_name}' 设为 rate_up_5star 重置保底时，"
                "rate_up_share_5star 不可为 0.0。"
            )

        return self


class RulesConfig(ConfigMetadataBase):
    """configs/rules.json 校验模型。"""

    currency: CurrencyConfig
    pools: dict[PoolType, PoolRule]

    @model_validator(mode="after")
    def _ensure_all_five_pools_present(self) -> RulesConfig:
        missing = [pool for pool in ALL_POOL_TYPES if pool not in self.pools]
        if missing:
            raise ValueError(f"rules.json 缺少必需卡池定义：{', '.join(missing)}")
        return self


class ItemDefinition(BaseModel):
    """单条物品规范词典项（用于跨语言与图鉴 item_id 关联）。"""

    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9_]+$")
    name: str = Field(min_length=1, max_length=128)
    item_type: Literal["character", "motive"]
    rarity: RarityType
    aliases: list[str] = Field(default_factory=list, max_length=64)
    icon_id: str | None = None
    is_limited: bool = False

    @field_validator("aliases")
    @classmethod
    def _check_aliases(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for alias in value:
            s = alias.strip()
            if not s or len(s) > 128:
                raise ValueError("物品别名不能为空且长度不可超过 128 个字符。")
            cleaned.append(s)
        return cleaned

    @field_validator("icon_id")
    @classmethod
    def _check_icon_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_safe_icon_filename(value):
            raise ValueError(
                f"非法的图标文件名 '{value}'（仅允许单段 .png/.webp 文件名，禁止路径符号）。"
            )
        return value


class ItemsConfig(ConfigMetadataBase):
    """configs/items.json 校验模型与 O(1) 规范名称查找索引。"""

    items: list[ItemDefinition] = Field(min_length=1, max_length=5000)
    _id_index: dict[str, ItemDefinition] = PrivateAttr(default_factory=dict)
    _alias_index: dict[str, ItemDefinition] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _check_unique_ids_and_aliases(self) -> ItemsConfig:
        id_index: dict[str, ItemDefinition] = {}
        alias_index: dict[str, ItemDefinition] = {}
        for item in self.items:
            if item.item_id in id_index:
                raise ValueError(f"items.json 存在重复的 item_id：'{item.item_id}'")
            id_index[item.item_id] = item

            all_keys = [item.name, *item.aliases]
            for label in all_keys:
                key = label.strip().casefold()
                if not key:
                    raise ValueError(f"物品 '{item.item_id}' 包含空白别名。")
                existing_owner = alias_index.get(key)
                if existing_owner is not None and existing_owner.item_id != item.item_id:
                    raise ValueError(
                        f"items.json 存在冲突的名称/别名 '{label}'："
                        f"同时指向 '{existing_owner.item_id}' 与 '{item.item_id}'。"
                    )
                alias_index[key] = item
        self._id_index = id_index
        self._alias_index = alias_index
        return self

    def by_id(self) -> dict[str, ItemDefinition]:
        """返回 item_id -> ItemDefinition 字典副本。"""
        return dict(self._id_index)

    def resolve_item(
        self,
        *,
        item_id: str | None = None,
        item_name: str | None = None,
    ) -> ItemDefinition | None:
        """O(1) 精确解析规范物品：优先 item_id，其次规范名与大小写不敏感别名；未知项返回 None。"""
        if item_id:
            found = self._id_index.get(item_id)
            if found is not None:
                return found

        if item_name:
            return self._alias_index.get(item_name.strip().casefold())
        return None


class BannerDefinition(BaseModel):
    """单期剧目/独白卡池时间表。"""

    model_config = ConfigDict(extra="forbid")

    banner_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9_]+$")
    name: str = Field(min_length=1, max_length=128)
    pool_type: PoolType
    start_at: str
    end_at: str | None = None
    up_5star_ids: list[str] = Field(default_factory=list)
    up_4star_ids: list[str] = Field(default_factory=list)

    @field_validator("start_at")
    @classmethod
    def _check_start_at(cls, value: str) -> str:
        return normalize_utc_iso8601(value)

    @field_validator("end_at")
    @classmethod
    def _check_end_at(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_utc_iso8601(value)

    @model_validator(mode="after")
    def _check_time_range(self) -> BannerDefinition:
        if self.end_at is not None:
            if parse_utc_iso8601(self.end_at) <= parse_utc_iso8601(self.start_at):
                raise ValueError(
                    f"卡池期数 '{self.banner_id}' 的结束时间（{self.end_at}）"
                    f"必须晚于开始时间（{self.start_at}）。"
                )
        return self


class BannersConfig(ConfigMetadataBase):
    """configs/banners.json 校验模型。"""

    banners: list[BannerDefinition] = Field(default_factory=list, max_length=2000)

    @model_validator(mode="after")
    def _check_unique_banner_ids(self) -> BannersConfig:
        seen: set[str] = set()
        for banner in self.banners:
            if banner.banner_id in seen:
                raise ValueError(f"banners.json 存在重复的 banner_id：'{banner.banner_id}'")
            seen.add(banner.banner_id)
        return self


class CacheDiscoveryConfig(BaseModel):
    """本地只读日志/WebView 缓存发现配置（默认空列表，支持窗口与进程关键词定位）。"""

    model_config = ConfigDict(extra="forbid")

    log_relative_paths: list[str] = Field(default_factory=list)
    webview_cache_relative_paths: list[str] = Field(default_factory=list)
    max_scan_bytes: int = Field(default=16 * 1024 * 1024, gt=0, le=128 * 1024 * 1024)
    window_title_keywords: list[str] = Field(
        default_factory=lambda: ["白银之城", "Silver Palace", "SilverPalace"]
    )
    process_name_keywords: list[str] = Field(
        default_factory=lambda: ["silverpalace", "silver_palace", "silver-palace"]
    )


_NESTED_QUANTIFIER_RE = re.compile(
    r"\([^()]*[+*][^()]*\)\s*[+*{]|\([^()]*\{\d+,\d*\}[^()]*\)\s*[+*{]"
)
_BACKREF_RE = re.compile(r"\\[1-9]")


def _extract_leading_token_signature(branch: Any) -> set[str] | None:
    """提取分支首元素的保守字符签名集合；None 表示无法静态界定（如任意字符/复合组）。"""
    if not branch:
        return None
    op, av = branch[0]
    op_name = str(op)
    if op_name == "LITERAL":
        return {f"lit:{av}"}
    if op_name == "IN":
        tokens: set[str] = set()
        for sub_op, sub_av in av:
            sub_name = str(sub_op)
            if sub_name == "LITERAL":
                tokens.add(f"lit:{sub_av}")
            elif sub_name == "RANGE":
                lo, hi = sub_av
                if hi - lo <= 128:
                    tokens.update(f"lit:{code}" for code in range(lo, hi + 1))
                else:
                    return None
            else:
                return None
        return tokens
    if op_name == "SUBPATTERN":
        return _extract_leading_token_signature(av[3])
    return None


def _check_regex_ast_safe(nodes: Any, *, in_repeat: bool = False) -> None:
    """递归审计正则 AST，拒绝嵌套量词、反向引用及重复组内的重叠分支（防 ReDoS 绕过）。"""
    for op, av in nodes:
        op_name = str(op)
        if op_name in ("GROUPREF", "GROUPREF_EXISTS", "GROUPREF_IGNORE"):
            raise ValueError("url_pattern 包含可能导致回溯灾难（ReDoS）的反向引用，已被拒绝。")
        if op_name in ("MAX_REPEAT", "MIN_REPEAT"):
            _min_c, max_c, sub = av
            is_unbounded_or_multi = max_c > 1
            if in_repeat and is_unbounded_or_multi:
                raise ValueError("url_pattern 包含可能导致回溯灾难（ReDoS）的嵌套量词，已被拒绝。")
            _check_regex_ast_safe(sub, in_repeat=in_repeat or is_unbounded_or_multi)
        elif op_name == "SUBPATTERN":
            _check_regex_ast_safe(av[3], in_repeat=in_repeat)
        elif op_name in ("ASSERT", "ASSERT_NOT"):
            _check_regex_ast_safe(av[1], in_repeat=in_repeat)
        elif op_name == "BRANCH":
            branches = av[1]
            if in_repeat and len(branches) >= 2:
                seen_sigs: set[str] = set()
                seen_reprs: set[str] = set()
                for branch in branches:
                    branch_repr = repr(list(branch))
                    if branch_repr in seen_reprs:
                        raise ValueError(
                            "url_pattern 在重复量词内包含重复分支（疑似 ReDoS），已被拒绝。"
                        )
                    seen_reprs.add(branch_repr)
                    sig = _extract_leading_token_signature(branch)
                    if sig is None:
                        raise ValueError(
                            "url_pattern 在重复量词内包含不可界定边界的复杂分支"
                            "（疑似 ReDoS），已被拒绝。"
                        )
                    if seen_sigs & sig:
                        raise ValueError(
                            "url_pattern 在重复量词内包含重叠分支（疑似 ReDoS），已被拒绝。"
                        )
                    seen_sigs.update(sig)
            for branch in branches:
                _check_regex_ast_safe(branch, in_repeat=in_repeat)


class UrlExtractionConfig(BaseModel):
    """授权 URL 提取与脱敏键配置（含 R7 正则长度与 AST 级 ReDoS 复杂度静态校验）。"""

    model_config = ConfigDict(extra="forbid")

    url_pattern: str = Field(min_length=1, max_length=512)
    redact_query_keys: list[str] = Field(min_length=1)

    @field_validator("url_pattern")
    @classmethod
    def _validate_safe_regex(cls, pattern: str) -> str:
        if _NESTED_QUANTIFIER_RE.search(pattern) or _BACKREF_RE.search(pattern):
            raise ValueError(
                "url_pattern 包含可能导致回溯灾难（ReDoS）的嵌套量词或反向引用，已被拒绝。"
            )
        re_parser: Any = getattr(re, "_parser", None)
        if re_parser is not None:
            try:
                parsed = re_parser.parse(pattern)
            except re.error as exc:
                raise ValueError(f"url_pattern 不是合法正则表达式：{exc}") from exc
            _check_regex_ast_safe(parsed, in_repeat=False)
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"url_pattern 不是合法正则表达式：{exc}") from exc
        return pattern


class PaginationConfig(BaseModel):
    """HTTP 分页与网络硬边界配置（P2-SEC-03；支持 end_id、page 与单次全量 single 模式）。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["end_id", "page", "single"] = "end_id"
    page_size: int = Field(default=20, ge=1, le=200)
    max_pages: int = Field(default=500, ge=1, le=1000)
    max_records: int = Field(default=50_000, ge=1, le=200_000)
    request_interval_ms: int = Field(default=350, ge=50, le=30_000)
    connect_timeout_s: float = Field(default=5.0, gt=0.0, le=30.0)
    read_timeout_s: float = Field(default=10.0, gt=0.0, le=60.0)
    total_timeout_s: float = Field(default=120.0, gt=0.0, le=600.0)
    max_response_bytes: int = Field(default=4 * 1024 * 1024, gt=0, le=16 * 1024 * 1024)
    max_retries: int = Field(default=3, ge=0, le=5)


class HttpRequestConfig(BaseModel):
    """HTTP 请求方式配置（支持传统 GET 查询参数与 UE5 常见 POST + JSON Body 模式）。"""

    model_config = ConfigDict(extra="forbid")

    method: Literal["GET", "POST"] = "GET"
    endpoint_url: str | None = None
    pool_param: str = Field(default="pool_type", min_length=1, max_length=64)
    size_param: str = Field(default="size", min_length=1, max_length=64)
    page_param: str = Field(default="page", min_length=1, max_length=64)
    cursor_param: str = Field(default="end_id", min_length=1, max_length=64)
    pool_type_map: dict[PoolType, str] = Field(default_factory=dict)
    body_param_map: dict[str, str] = Field(default_factory=dict)
    static_body: dict[str, str | int | bool] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("headers")
    @classmethod
    def _reject_host_header_override(cls, headers: dict[str, str]) -> dict[str, str]:
        for key in headers:
            if key.strip().lower() == "host":
                raise ValueError("headers 禁止覆盖 Host 请求头。")
        return headers


class ResponseMappingConfig(BaseModel):
    """接口响应 JSON 字段映射模板。"""

    model_config = ConfigDict(extra="forbid")

    list_path: str = Field(min_length=1)
    remote_id: str = Field(min_length=1)
    pool_type: str = Field(min_length=1)
    raw_item_id: str = Field(min_length=1)
    item_name: str = Field(min_length=1)
    item_type: str = Field(min_length=1)
    rarity: str = Field(min_length=1)
    pulled_at: str = Field(min_length=1)
    source_order: str = Field(min_length=1)


class ApiProfileConfig(ConfigMetadataBase):
    """configs/api_profile.json 官方采集配置（Schema 默认关闭，公测内置包启用，禁社区覆盖）。"""

    enabled: bool = False
    require_https: Literal[True] = True
    allowed_hosts: list[str] = Field(min_length=1)
    cache_discovery: CacheDiscoveryConfig
    url_extraction: UrlExtractionConfig
    pagination: PaginationConfig
    request: HttpRequestConfig = Field(default_factory=HttpRequestConfig)
    response_mapping: ResponseMappingConfig

    @field_validator("allowed_hosts")
    @classmethod
    def _validate_hosts(cls, hosts: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw_host in hosts:
            host = raw_host.strip().lower()
            if not host or "://" in host or "/" in host or "*" in host or " " in host:
                raise ValueError(
                    f"allowed_hosts 项 '{raw_host}' 非法"
                    "（必须为精确域名，禁止协议前缀、通配符或路径）。"
                )
            parsed = urlparse(f"https://{host}")
            if not parsed.hostname or parsed.hostname != host:
                raise ValueError(f"allowed_hosts 项 '{raw_host}' 不是合法主机名。")
            cleaned.append(host)
        return cleaned


class CodexItemMeta(BaseModel):
    """图鉴百科单条扩展档案（属性、身份、定位、阵营、获取方式、推荐专武与简评）。"""

    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(min_length=1, max_length=128)
    identity: str = Field(default="", max_length=64)
    element: str = Field(default="", max_length=32)
    combat_role: str = Field(default="", max_length=64)
    faction: str = Field(default="", max_length=64)
    obtain_hint: str = Field(default="", max_length=128)
    signature_motive_id: str | None = Field(default=None, max_length=128)
    summary: str = Field(default="", max_length=512)

    @field_validator("item_id")
    @classmethod
    def _clean_item_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("codex_meta item_id 不能为空。")
        return cleaned

    @field_validator("signature_motive_id")
    @classmethod
    def _clean_sig_motive(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class CodexMetaConfig(ConfigMetadataBase):
    """configs/codex_meta.json 角色与动机图鉴扩展百科配置。"""

    entries: list[CodexItemMeta] = Field(default_factory=list, max_length=5000)
    _id_index: dict[str, CodexItemMeta] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _check_unique_ids(self) -> CodexMetaConfig:
        id_index: dict[str, CodexItemMeta] = {}
        for entry in self.entries:
            if entry.item_id in id_index:
                raise ValueError(f"codex_meta.json 存在重复的 item_id：'{entry.item_id}'")
            id_index[entry.item_id] = entry
        self._id_index = id_index
        return self

    def by_id(self) -> dict[str, CodexItemMeta]:
        return dict(self._id_index)


class StaminaPoolRule(BaseModel):
    """单个体力池配置（如活力 240/6min、闲暇时间 300/24min）。"""

    model_config = ConfigDict(extra="forbid")

    pool_key: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")
    display_name: str = Field(min_length=1, max_length=64)
    max_value: int = Field(ge=1, le=9999)
    regen_minutes: int = Field(ge=1, le=1440)
    stage_cost: int = Field(default=30, ge=1, le=999)
    refill_item_name: str = Field(default="稳定剂", min_length=1, max_length=64)
    refill_item_amount: int = Field(default=60, ge=1, le=999)
    description: str = Field(default="", max_length=256)

    @field_validator("pool_key", "display_name", "refill_item_name")
    @classmethod
    def _clean_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("体力池 pool_key、display_name 与 refill_item_name 不能为空。")
        return cleaned


class ServerResetRules(BaseModel):
    """服务器每日与每周重置规则（按账号 server_timezone 计算，不受本机时区影响）。"""

    model_config = ConfigDict(extra="forbid")

    daily_reset_hour: int = Field(default=4, ge=0, le=23)
    daily_reset_minute: int = Field(default=0, ge=0, le=59)
    weekly_reset_weekday: int = Field(default=0, ge=0, le=6)  # 0=周一 .. 6=周日


class DefaultChecklistTask(BaseModel):
    """内置默认日常或周常清账清单条目。"""

    model_config = ConfigDict(extra="forbid")

    task_key: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9_]+$")
    title: str = Field(min_length=1, max_length=128)
    category: ChecklistCategory
    description: str = Field(default="", max_length=256)

    @field_validator("task_key", "title")
    @classmethod
    def _clean_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("默认清单条目 task_key 与 title 不能为空。")
        return cleaned

    @field_validator("task_key")
    @classmethod
    def _forbid_custom_prefix(cls, value: str) -> str:
        if value.startswith("custom_"):
            raise ValueError("默认清单条目 task_key 不可使用保留前缀 'custom_'。")
        return value


class ScheduleConfig(ConfigMetadataBase):
    """configs/schedule.json 双体力池规则、重置时刻与默认日常/周常清账清单配置。"""

    stamina_pools: list[StaminaPoolRule] = Field(min_length=1, max_length=16)
    reset_rules: ServerResetRules = Field(default_factory=ServerResetRules)
    default_tasks: list[DefaultChecklistTask] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def _check_unique_keys(self) -> ScheduleConfig:
        seen_pools: set[str] = set()
        for pool in self.stamina_pools:
            if pool.pool_key in seen_pools:
                raise ValueError(f"schedule.json 存在重复的体力池 pool_key：'{pool.pool_key}'")
            seen_pools.add(pool.pool_key)
        seen_tasks: set[str] = set()
        for task in self.default_tasks:
            if task.task_key in seen_tasks:
                raise ValueError(f"schedule.json 存在重复的默认任务 task_key：'{task.task_key}'")
            seen_tasks.add(task.task_key)
        return self


def _default_codex_meta_config() -> CodexMetaConfig:
    raw: dict[str, Any] = {
        "schema_version": "1.0",
        "data_status": "preview",
        "source": "内置最小图鉴兜底配置",
        "verified_at": None,
        "entries": [],
    }
    raw["content_hash"] = compute_config_content_hash(raw)
    return CodexMetaConfig.model_validate(raw)


def _default_schedule_config() -> ScheduleConfig:
    raw: dict[str, Any] = {
        "schema_version": "1.0",
        "data_status": "preview",
        "source": "内置双体力与日程兜底配置",
        "verified_at": None,
        "stamina_pools": [
            {
                "pool_key": "vitality",
                "display_name": "活力",
                "max_value": 240,
                "regen_minutes": 6,
                "stage_cost": 30,
                "refill_item_name": "稳定剂",
                "refill_item_amount": 60,
                "description": "战斗与养成素材体力（每 6 分钟回复 1 点，满 240 停止恢复）",
            },
            {
                "pool_key": "free_time",
                "display_name": "闲暇时间",
                "max_value": 300,
                "regen_minutes": 24,
                "stage_cost": 30,
                "refill_item_name": "行程表",
                "refill_item_amount": 60,
                "description": "城中事务与休闲玩法体力（每 24 分钟回复 1 点，满 300 停止恢复）",
            },
        ],
        "reset_rules": {
            "daily_reset_hour": 4,
            "daily_reset_minute": 0,
            "weekly_reset_weekday": 0,
        },
        "default_tasks": [],
    }
    raw["content_hash"] = compute_config_content_hash(raw)
    return ScheduleConfig.model_validate(raw)


@dataclass(frozen=True, slots=True)
class ConfigBundle:
    """经过 Schema 与交叉引用全量校验后的配置快照。"""

    rules: RulesConfig
    items: ItemsConfig
    banners: BannersConfig
    api_profile: ApiProfileConfig
    rules_hash: str
    codex_meta: CodexMetaConfig = field(default_factory=_default_codex_meta_config)
    schedule: ScheduleConfig = field(default_factory=_default_schedule_config)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def has_preview_data(self) -> bool:
        """若任一核心配置为 preview 状态，UI 必须显式展示「预览/待验证」标识。"""
        return any(
            cfg.data_status == "preview"
            for cfg in (
                self.rules,
                self.items,
                self.banners,
                self.api_profile,
                self.codex_meta,
                self.schedule,
            )
        )


@dataclass(frozen=True, slots=True)
class CommunityPackImportResult:
    """社区数据包安全导入结果摘要。"""

    applied_json_files: tuple[str, ...]
    applied_icon_files: tuple[str, ...]
    total_uncompressed_bytes: int
    bundle: ConfigBundle


def _read_json_file(path: Path, filename: str) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            raw_bytes = fh.read(MAX_COMMUNITY_SINGLE_FILE_BYTES + 1)
    except OSError as exc:
        raise ConfigValidationError(f"无法读取配置文件 '{filename}'：{exc}") from exc

    if len(raw_bytes) > MAX_COMMUNITY_SINGLE_FILE_BYTES:
        raise ConfigValidationError(
            f"配置文件 '{filename}' 体积超过安全上限（> {MAX_COMMUNITY_SINGLE_FILE_BYTES} 字节）。"
        )

    try:
        raw_text = raw_bytes.decode("utf-8")
        parsed = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigValidationError(f"配置文件 '{filename}' 不是合法 UTF-8 JSON：{exc}") from exc

    if not isinstance(parsed, dict):
        raise ConfigValidationError(f"配置文件 '{filename}' 根节点必须为 JSON 对象。")
    return parsed


def _parse_config_model(
    data: dict[str, Any],
    model_cls: type[_TModel],
    filename: str,
    *,
    verify_content_hash: bool = False,
) -> _TModel:
    try:
        model = model_cls.model_validate(data)
    except ValidationError as exc:
        raise ConfigValidationError(format_validation_error(exc, filename)) from exc

    if verify_content_hash and isinstance(model, ConfigMetadataBase):
        expected = compute_config_content_hash(data)
        if model.content_hash != expected:
            raise ConfigValidationError(
                f"配置文件 '{filename}' 的 content_hash 校验不一致："
                f"声明 {model.content_hash}，实际计算 {expected}。"
            )
    return model


def _validate_cross_references(
    rules: RulesConfig,
    items: ItemsConfig,
    banners: BannersConfig,
    icon_registry: IconRegistry,
    codex_meta: CodexMetaConfig | None = None,
) -> list[str]:
    """执行跨文件引用一致性校验（P2-SEC-01），缺图标与同池时间重叠降级为 warning。"""
    item_map = items.by_id()
    errors: list[str] = []
    warnings_list: list[str] = []

    banners_by_pool: dict[PoolType, list[BannerDefinition]] = {}
    for banner in banners.banners:
        pool_rule = rules.pools.get(banner.pool_type)
        if pool_rule is None:
            errors.append(
                f"banners.json 卡池 '{banner.banner_id}' 引用了未知 pool_type：'{banner.pool_type}'"
            )
            continue

        banners_by_pool.setdefault(banner.pool_type, []).append(banner)

        for item_id in banner.up_5star_ids:
            item_def = item_map.get(item_id)
            if item_def is None:
                errors.append(
                    f"banners.json 卡池 '{banner.banner_id}' 的 up_5star_ids "
                    f"引用了不存在的物品 ID：'{item_id}'"
                )
            elif item_def.rarity != 5:
                errors.append(
                    f"banners.json 卡池 '{banner.banner_id}' 的 up_5star_ids "
                    f"引用的 '{item_id}' 实际为 {item_def.rarity} 星，非 5 星。"
                )
            elif item_def.item_type != pool_rule.category:
                errors.append(
                    f"banners.json 卡池 '{banner.banner_id}'（{pool_rule.category}）的 "
                    f"up_5star_ids 引用了类型不匹配的物品 '{item_id}'（{item_def.item_type}）。"
                )

        for item_id in banner.up_4star_ids:
            item_def = item_map.get(item_id)
            if item_def is None:
                errors.append(
                    f"banners.json 卡池 '{banner.banner_id}' 的 up_4star_ids "
                    f"引用了不存在的物品 ID：'{item_id}'"
                )
            elif item_def.rarity != 4:
                errors.append(
                    f"banners.json 卡池 '{banner.banner_id}' 的 up_4star_ids "
                    f"引用的 '{item_id}' 实际为 {item_def.rarity} 星，非 4 星。"
                )
            elif item_def.item_type != pool_rule.category:
                errors.append(
                    f"banners.json 卡池 '{banner.banner_id}'（{pool_rule.category}）的 "
                    f"up_4star_ids 引用了类型不匹配的物品 '{item_id}'（{item_def.item_type}）。"
                )

    if codex_meta is not None:
        for meta in codex_meta.entries:
            if meta.item_id not in item_map:
                errors.append(f"codex_meta.json 引用了不存在的物品 ID：'{meta.item_id}'")
            if meta.signature_motive_id is not None:
                sig_item = item_map.get(meta.signature_motive_id)
                if sig_item is None:
                    errors.append(
                        f"codex_meta.json '{meta.item_id}' 的推荐专武 "
                        f"'{meta.signature_motive_id}' 在 items.json 中不存在。"
                    )
                elif sig_item.item_type != "motive":
                    errors.append(
                        f"codex_meta.json '{meta.item_id}' 的推荐专武 "
                        f"'{meta.signature_motive_id}' 类型为 '{sig_item.item_type}'，非 motive。"
                    )

    if errors:
        raise ConfigValidationError("配置交叉引用校验失败：\n  - " + "\n  - ".join(errors))

    for pool_type, pool_banners in banners_by_pool.items():
        ordered = sorted(pool_banners, key=lambda b: parse_utc_iso8601(b.start_at))
        for prev_b, curr_b in itertools.pairwise(ordered):
            prev_end = parse_utc_iso8601(prev_b.end_at) if prev_b.end_at is not None else None
            curr_start = parse_utc_iso8601(curr_b.start_at)
            if prev_end is None or prev_end >= curr_start:
                warnings_list.append(
                    f"卡池类型 '{pool_type}' 存在时间窗重叠："
                    f"'{prev_b.banner_id}' 与 '{curr_b.banner_id}'。"
                )

    # 一次性枚举图标目录集合替代 94 次逐项重解析点扫描，大幅缩减冷启动文件系统调用
    available_icons: set[str] = set()
    for base_dir in (
        icon_registry._paths.override_icons_dir,
        icon_registry._paths.bundled_icons_dir,
    ):
        if base_dir.is_dir():
            try:
                for p in base_dir.iterdir():
                    if not is_link_or_junction(p) and p.is_file():
                        available_icons.add(p.name)
            except OSError:
                continue

    for item in items.items:
        if item.icon_id and item.icon_id not in available_icons:
            warnings_list.append(
                f"物品 '{item.item_id}' ({item.name}) 的图标 '{item.icon_id}' 缺失，"
                "已自动降级为内置占位图。"
            )
    return warnings_list


def _resolve_config_source(
    filename: str,
    bundled_dir: Path,
    override_dir: Path | None,
    *,
    allow_override: bool,
) -> Path:
    if allow_override and override_dir is not None and override_dir.exists():
        candidate = ensure_within_root(override_dir, filename)
        if candidate.is_file():
            return candidate
    bundled = ensure_within_root(bundled_dir, filename)
    if not bundled.is_file():
        raise ConfigValidationError(f"缺少必需的内置配置文件：{filename}")
    return bundled


def _resolve_optional_config_source(
    filename: str,
    bundled_dir: Path,
    override_dir: Path | None,
    *,
    allow_override: bool,
) -> Path | None:
    if allow_override and override_dir is not None and override_dir.exists():
        candidate = ensure_within_root(override_dir, filename)
        if candidate.is_file():
            return candidate
    bundled = ensure_within_root(bundled_dir, filename)
    return bundled if bundled.is_file() else None


def load_config_bundle(
    paths: AppPaths,
    *,
    override_configs_dir: Path | None = None,
    override_icons_dir: Path | None = None,
    verify_content_hash: bool = False,
) -> ConfigBundle:
    """加载并全量校验配置包（支持指定临时覆盖目录以在原子提交前预校验）。

    注意：`api_profile.json` 严格只从内置目录读取，永不接受普通社区覆盖目录替换（P0-03）。
    """
    effective_cfg_override = (
        override_configs_dir if override_configs_dir is not None else paths.override_configs_dir
    )
    effective_icon_override = (
        override_icons_dir if override_icons_dir is not None else paths.override_icons_dir
    )

    rules_path = _resolve_config_source(
        "rules.json", paths.bundled_configs_dir, effective_cfg_override, allow_override=True
    )
    items_path = _resolve_config_source(
        "items.json", paths.bundled_configs_dir, effective_cfg_override, allow_override=True
    )
    banners_path = _resolve_config_source(
        "banners.json", paths.bundled_configs_dir, effective_cfg_override, allow_override=True
    )
    # 安全红线：api_profile.json 严禁从普通 override 目录加载
    api_profile_path = _resolve_config_source(
        "api_profile.json", paths.bundled_configs_dir, None, allow_override=False
    )
    codex_meta_path = _resolve_optional_config_source(
        "codex_meta.json", paths.bundled_configs_dir, effective_cfg_override, allow_override=True
    )
    schedule_path = _resolve_optional_config_source(
        "schedule.json", paths.bundled_configs_dir, effective_cfg_override, allow_override=True
    )

    rules_raw = _read_json_file(rules_path, "rules.json")
    items_raw = _read_json_file(items_path, "items.json")
    banners_raw = _read_json_file(banners_path, "banners.json")
    api_raw = _read_json_file(api_profile_path, "api_profile.json")

    rules = _parse_config_model(
        rules_raw, RulesConfig, "rules.json", verify_content_hash=verify_content_hash
    )
    items = _parse_config_model(
        items_raw, ItemsConfig, "items.json", verify_content_hash=verify_content_hash
    )
    banners = _parse_config_model(
        banners_raw, BannersConfig, "banners.json", verify_content_hash=verify_content_hash
    )
    api_profile = _parse_config_model(
        api_raw, ApiProfileConfig, "api_profile.json", verify_content_hash=verify_content_hash
    )
    if codex_meta_path is not None:
        codex_meta = _parse_config_model(
            _read_json_file(codex_meta_path, "codex_meta.json"),
            CodexMetaConfig,
            "codex_meta.json",
            verify_content_hash=verify_content_hash,
        )
    else:
        codex_meta = _default_codex_meta_config()
    if schedule_path is not None:
        schedule = _parse_config_model(
            _read_json_file(schedule_path, "schedule.json"),
            ScheduleConfig,
            "schedule.json",
            verify_content_hash=verify_content_hash,
        )
    else:
        schedule = _default_schedule_config()

    temp_paths = AppPaths(
        project_root=paths.project_root,
        bundled_configs_dir=paths.bundled_configs_dir,
        bundled_assets_dir=paths.bundled_assets_dir,
        bundled_icons_dir=paths.bundled_icons_dir,
        data_dir=paths.data_dir,
        override_configs_dir=effective_cfg_override,
        override_icons_dir=effective_icon_override,
        db_path=paths.db_path,
        backups_dir=paths.backups_dir,
        temp_dir=paths.temp_dir,
    )
    icon_registry = IconRegistry(temp_paths)
    warnings_list = _validate_cross_references(rules, items, banners, icon_registry, codex_meta)

    return ConfigBundle(
        rules=rules,
        items=items,
        banners=banners,
        api_profile=api_profile,
        rules_hash=(
            rules.content_hash if verify_content_hash else compute_config_content_hash(rules_raw)
        ),
        codex_meta=codex_meta,
        schedule=schedule,
        warnings=tuple(warnings_list),
    )


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    """检测 ZIP 条目是否为 Unix 符号链接（mode 0o120000）。"""
    unix_mode = (info.external_attr >> 16) & 0o170000
    return stat.S_ISLNK(unix_mode)


def _normalize_and_classify_zip_entry(raw_name: str) -> tuple[str, Literal["json", "icon"]]:
    """严格规范化并按白名单分类社区 ZIP 内的相对文件路径（P0-03）。"""
    if not raw_name or "\x00" in raw_name:
        raise CommunityPackSecurityError("压缩包包含空路径或非法空字符条目。")
    if is_unc_path(raw_name):
        raise CommunityPackSecurityError(f"已拦截 UNC 路径条目：{raw_name}")
    if has_ntfs_ads(raw_name) or has_windows_reserved_device_name(raw_name):
        raise CommunityPackSecurityError(f"已拦截非法设备名或冒号路径条目：{raw_name}")

    unified = raw_name.replace("\\", "/")
    if unified.startswith("/") or ":" in unified:
        raise CommunityPackSecurityError(f"已拦截绝对路径或盘符路径条目：{raw_name}")

    parts = unified.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CommunityPackSecurityError(f"已拦截路径穿越或非法路径段：{raw_name}")

    if len(parts) > MAX_COMMUNITY_PATH_DEPTH:
        raise CommunityPackSecurityError(
            f"条目 '{raw_name}' 目录深度超出上限（{len(parts)} > {MAX_COMMUNITY_PATH_DEPTH}）。"
        )

    filename = parts[-1]
    lower_name = filename.lower()
    lower_ext = Path(filename).suffix.lower()

    if lower_name in EXPLICITLY_FORBIDDEN_FILES:
        raise CommunityPackSecurityError(
            f"安全红线拦截：社区数据包严禁包含高敏采集配置文件 '{filename}'。"
        )
    if lower_ext in FORBIDDEN_EXTENSIONS:
        raise CommunityPackSecurityError(
            f"安全红线拦截：社区数据包严禁包含可执行/脚本/数据库文件 '{raw_name}'。"
        )

    # 情况 1：根目录或 configs/ 下的静态 JSON 白名单
    if len(parts) == 1 and lower_name in ALLOWED_COMMUNITY_JSON_FILES:
        return f"configs/{lower_name}", "json"
    if (
        len(parts) == 2
        and parts[0].lower() == "configs"
        and lower_name in ALLOWED_COMMUNITY_JSON_FILES
    ):
        return f"configs/{lower_name}", "json"

    # 情况 2：icons/<file>.png|webp 或 assets/icons/<file>.png|webp
    if (len(parts) == 2 and parts[0].lower() == "icons") or (
        len(parts) == 3 and parts[0].lower() == "assets" and parts[1].lower() == "icons"
    ):
        if lower_ext not in ALLOWED_ICON_EXTENSIONS or not is_safe_icon_filename(filename):
            raise CommunityPackSecurityError(
                f"图标条目 '{raw_name}' 不符合安全文件名或格式白名单（仅允许 .png / .webp）。"
            )
        return f"icons/{filename}", "icon"

    raise CommunityPackSecurityError(
        f"条目 '{raw_name}' 不在社区数据包白名单范围内"
        "（仅允许 rules/banners/items/codex_meta/schedule JSON 与 icons 图像）。"
    )


def _rename_with_retry(src: Path, dst: Path, *, attempts: int = 5) -> None:
    """针对 Windows 杀软短时句柄占锁的重命名退避重试。"""
    delay = 0.05
    for idx in range(attempts):
        try:
            src.rename(dst)
            return
        except PermissionError:
            if idx + 1 >= attempts:
                raise
            time.sleep(delay)
            delay = min(0.25, delay * 2.0)


def _atomic_swap_directory(target_dir: Path, staging_dir: Path) -> None:
    """将 staging_dir 原子替换至 target_dir；失败时带退避重试还原原目录，绝不留下半更新状态。"""
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    if not target_dir.exists():
        _rename_with_retry(staging_dir, target_dir)
        return

    backup_old = target_dir.parent / f".{target_dir.name}.rollback.{uuid.uuid4().hex}"
    _rename_with_retry(target_dir, backup_old)
    try:
        _rename_with_retry(staging_dir, target_dir)
    except Exception:
        # 回滚还原旧目录（同样重试，防止杀软短暂锁占导致回滚失败丢目录）
        if not target_dir.exists() and backup_old.exists():
            try:
                _rename_with_retry(backup_old, target_dir)
            except OSError:
                pass
        raise
    else:
        shutil.rmtree(backup_old, ignore_errors=True)


def import_community_pack(
    zip_path: Path,
    paths: AppPaths,
    *,
    apply_dacl: bool = True,
) -> CommunityPackImportResult:
    """执行 6 层安全纵深防御校验并以临时目录原子替换方式导入社区 .zip 静态数据包（P0-03）。"""
    try:
        safe_zip = reject_unsafe_path(zip_path, allow_missing=False).resolve()
    except PathSecurityError as exc:
        raise CommunityPackSecurityError(str(exc)) from exc

    if not safe_zip.is_file():
        raise CommunityPackSecurityError(f"数据包路径不是常规文件：{safe_zip}")

    zip_size = safe_zip.stat().st_size
    if zip_size > MAX_COMMUNITY_ZIP_BYTES:
        raise CommunityPackSecurityError(
            f"社区压缩包体积超过上限（{zip_size} 字节 > {MAX_COMMUNITY_ZIP_BYTES} 字节）。"
        )

    ensure_user_dirs(paths, apply_dacl=apply_dacl)
    overrides_root = paths.data_dir / "overrides"
    overrides_root.parent.mkdir(parents=True, exist_ok=True)

    staging_root = Path(
        tempfile.mkdtemp(prefix=".community_stage_", dir=str(overrides_root.parent))
    )
    staging_configs = staging_root / "configs"
    staging_icons = staging_root / "icons"
    staging_configs.mkdir(parents=True, exist_ok=True)
    staging_icons.mkdir(parents=True, exist_ok=True)
    staging_root_moved = False

    try:
        # 预拷贝现有已生效的 override 内容（跳过符号链接，确保增量更新不丢失旧的有效覆盖项）
        if paths.override_configs_dir.exists():
            for existing in paths.override_configs_dir.iterdir():
                if (
                    not is_link_or_junction(existing)
                    and existing.is_file()
                    and existing.name.lower() in ALLOWED_COMMUNITY_JSON_FILES
                ):
                    shutil.copy2(existing, staging_configs / existing.name)
        if paths.override_icons_dir.exists():
            for existing in paths.override_icons_dir.iterdir():
                if (
                    not is_link_or_junction(existing)
                    and existing.is_file()
                    and is_safe_icon_filename(existing.name)
                ):
                    shutil.copy2(existing, staging_icons / existing.name)

        extracted_jsons: list[Path] = []
        extracted_icons: list[tuple[str, Path]] = []
        seen_casefolded: set[str] = set()
        total_uncompressed = 0
        file_entry_count = 0

        try:
            with zipfile.ZipFile(safe_zip, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_COMMUNITY_ENTRIES:
                    raise CommunityPackSecurityError(
                        f"压缩包条目总数超限（{len(infos)} > {MAX_COMMUNITY_ENTRIES}）。"
                    )

                # 阶段 1：严格白名单 + 路径穿越 + 拒绝加密 + 防伪造 Header + 流式防 ZIP 炸弹解压
                for info in infos:
                    if info.flag_bits & 0x1:
                        raise CommunityPackSecurityError(
                            f"已拦截加密压缩包条目（社区数据包必须为明文可读）：{info.filename}"
                        )
                    if _is_zip_symlink(info):
                        raise CommunityPackSecurityError(
                            f"已拦截压缩包内符号链接条目：{info.filename}"
                        )
                    if info.is_dir():
                        cleaned_dir = info.filename.replace("\\", "/").rstrip("/")
                        if cleaned_dir:
                            dir_parts = cleaned_dir.split("/")
                            if (
                                cleaned_dir.startswith("/")
                                or ":" in cleaned_dir
                                or has_windows_reserved_device_name(cleaned_dir)
                                or any(p in ("", ".", "..") for p in dir_parts)
                                or len(dir_parts) > MAX_COMMUNITY_PATH_DEPTH
                            ):
                                raise CommunityPackSecurityError(
                                    f"已拦截压缩包内非法目录条目：{info.filename}"
                                )
                        continue

                    file_entry_count += 1
                    if file_entry_count > MAX_COMMUNITY_ENTRIES:
                        raise CommunityPackSecurityError(
                            f"压缩包文件数量超限（> {MAX_COMMUNITY_ENTRIES}）。"
                        )

                    normalized_rel, kind = _normalize_and_classify_zip_entry(info.filename)
                    folded_key = normalized_rel.casefold()
                    if folded_key in seen_casefolded:
                        raise CommunityPackSecurityError(
                            f"已拦截重复或大小写冲突的压缩包路径："
                            f"{info.filename} -> {normalized_rel}"
                        )
                    seen_casefolded.add(folded_key)

                    # 拦截恶意篡改 ZIP header 虚报压缩/解压尺寸以绕过校验的行为
                    if info.compress_size < 0 or info.compress_size > zip_size:
                        raise CommunityPackSecurityError(
                            f"条目 '{info.filename}' 的压缩尺寸元数据异常（疑似恶意构造 ZIP）。"
                        )
                    if info.file_size > MAX_COMMUNITY_SINGLE_FILE_BYTES:
                        raise CommunityPackSecurityError(
                            f"条目 '{info.filename}' 声明解压体积超出单文件上限"
                            f"（{info.file_size} > {MAX_COMMUNITY_SINGLE_FILE_BYTES} 字节）。"
                        )

                    dest_path = ensure_within_root(staging_root, normalized_rel)
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    # 清理预拷贝中同名异大小写的旧文件，避免大小写敏感文件系统产生残留双份
                    if dest_path.parent.is_dir():
                        target_cf = dest_path.name.casefold()
                        for sibling in dest_path.parent.iterdir():
                            if (
                                sibling.name != dest_path.name
                                and sibling.name.casefold() == target_cf
                            ):
                                sibling.unlink(missing_ok=True)

                    # 流式读取防 ZIP 炸弹（绝不轻信 header 中可能虚报偏小的 file_size）
                    single_written = 0
                    compressed_size = max(info.compress_size, 1)
                    with zf.open(info, "r") as src_stream, dest_path.open("wb") as dst_stream:
                        while True:
                            chunk = src_stream.read(STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            chunk_len = len(chunk)
                            single_written += chunk_len
                            total_uncompressed += chunk_len

                            if single_written > MAX_COMMUNITY_SINGLE_FILE_BYTES:
                                raise CommunityPackSecurityError(
                                    f"条目 '{info.filename}' 解压体积超出单文件上限"
                                    f"（> {MAX_COMMUNITY_SINGLE_FILE_BYTES} 字节）。"
                                )
                            if total_uncompressed > MAX_COMMUNITY_TOTAL_UNCOMPRESSED_BYTES:
                                raise CommunityPackSecurityError(
                                    f"压缩包累计解压体积超出安全上限"
                                    f"（> {MAX_COMMUNITY_TOTAL_UNCOMPRESSED_BYTES} 字节）。"
                                )
                            if (
                                single_written >= COMPRESSION_RATIO_MIN_BYTES
                                and (single_written / compressed_size)
                                > MAX_COMMUNITY_COMPRESSION_RATIO
                            ):
                                raise CommunityPackSecurityError(
                                    f"条目 '{info.filename}' 压缩比异常（疑似 ZIP 炸弹，超过 "
                                    f"{MAX_COMMUNITY_COMPRESSION_RATIO:.0f}:1 上限）。"
                                )
                            dst_stream.write(chunk)

                    if kind == "icon":
                        extracted_icons.append((info.filename, dest_path))
                    else:
                        extracted_jsons.append(dest_path)
        except CommunityPackSecurityError:
            raise
        except (
            zipfile.BadZipFile,
            zlib.error,
            RuntimeError,
            NotImplementedError,
            OSError,
            PathSecurityError,
        ) as exc:
            raise CommunityPackSecurityError(
                f"无法安全解压社区数据包（文件损坏、已加密或压缩格式不受支持）：{exc}"
            ) from exc

        if not extracted_jsons and not extracted_icons:
            raise CommunityPackSecurityError("社区数据包为空，未包含任何白名单 JSON 或图标文件。")

        # 阶段 2：防大图解压炸弹与可信等级红线校验
        applied_icons: list[str] = []
        for orig_name, icon_path in extracted_icons:
            try:
                validate_icon_image(icon_path, expected_extension=icon_path.suffix.lower())
            except IconSecurityError as exc:
                raise CommunityPackSecurityError(f"图标 '{orig_name}' 安全校验失败：{exc}") from exc
            applied_icons.append(icon_path.name)

        applied_jsons: list[str] = [p.name for p in extracted_jsons]
        # 对 staging_configs 内全部生效 JSON（含预拷贝旧覆盖文件）统一执行 verified 拦截
        for json_path in sorted(staging_configs.glob("*.json")):
            raw_obj = _read_json_file(json_path, json_path.name)
            if raw_obj.get("data_status") == "verified":
                raise CommunityPackSecurityError(
                    f"安全红线拦截：社区数据包中的 '{json_path.name}' "
                    "不可声明 data_status='verified'（未核验社区包仅允许 'preview' 状态）。"
                )

        # 阶段 3：合并后执行完整 Schema + 交叉引用 + content_hash 校验
        validated_bundle = load_config_bundle(
            paths,
            override_configs_dir=staging_configs,
            override_icons_dir=staging_icons,
            verify_content_hash=True,
        )

        # 阶段 4：全部校验 100% 通过后再原子替换 overrides 目录
        _atomic_swap_directory(overrides_root, staging_root)
        staging_root_moved = True
    finally:
        if not staging_root_moved and staging_root.exists():
            shutil.rmtree(staging_root, ignore_errors=True)

    return CommunityPackImportResult(
        applied_json_files=tuple(sorted(applied_jsons)),
        applied_icon_files=tuple(sorted(applied_icons)),
        total_uncompressed_bytes=total_uncompressed,
        bundle=validated_bundle,
    )
