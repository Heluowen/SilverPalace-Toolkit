"""角色与动机图鉴聚合引擎：按规范化 item_id 融合破幕记录、多语别名与非抽卡持有覆盖。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from silver_palace.config_loader import CodexItemMeta, CodexMetaConfig, ItemsConfig
from silver_palace.models.schema import (
    GachaRecord,
    ItemType,
    RarityType,
    RosterOverride,
    RosterSourceType,
)

OwnershipFilter = Literal["all", "owned", "unowned"]
ItemTypeFilter = Literal["all", "character", "motive"]


@dataclass(frozen=True, slots=True)
class CodexEntry:
    """图鉴单条目聚合视图（只读不可变，跨语言/区服严格由 item_id 驱动）。"""

    item_id: str
    name: str
    item_type: ItemType
    rarity: RarityType
    is_limited: bool
    icon_id: str | None
    aliases: tuple[str, ...]
    meta: CodexItemMeta | None
    gacha_count: int
    extra_copies: int
    override_source_tag: RosterSourceType | None
    override_note: str
    first_obtained_at: str | None
    last_obtained_at: str | None

    @property
    def total_copies(self) -> int:
        return self.gacha_count + self.extra_copies

    @property
    def owned(self) -> bool:
        return self.total_copies > 0

    @property
    def resonance_rank(self) -> int:
        """重复共鸣/潜能阶数（未持有为 0，首只为 0 阶，重复每只 +1）。"""
        return max(0, self.total_copies - 1)


@dataclass(frozen=True, slots=True)
class CodexSummary:
    """账号图鉴收集度汇总统计。"""

    total_items: int
    owned_items: int
    total_characters: int
    owned_characters: int
    total_motives: int
    owned_motives: int
    total_five_star: int
    owned_five_star: int
    unmatched_record_count: int

    @property
    def completion_rate(self) -> float:
        return (self.owned_items / self.total_items) if self.total_items > 0 else 0.0

    @property
    def character_completion_rate(self) -> float:
        return (self.owned_characters / self.total_characters) if self.total_characters > 0 else 0.0

    @property
    def motive_completion_rate(self) -> float:
        return (self.owned_motives / self.total_motives) if self.total_motives > 0 else 0.0


def build_codex_catalog(
    items_config: ItemsConfig,
    codex_meta: CodexMetaConfig,
    records: Sequence[GachaRecord],
    overrides: Sequence[RosterOverride] = (),
) -> tuple[list[CodexEntry], CodexSummary]:
    """按规范化 item_id 聚合破幕记录与非抽卡覆盖，生成排序后的全量图鉴列表与收集度。"""
    item_map = items_config.by_id()
    meta_map = codex_meta.by_id()
    override_map: dict[str, RosterOverride] = {ov.item_id: ov for ov in overrides}

    gacha_counts: dict[str, int] = {}
    first_ts: dict[str, str] = {}
    last_ts: dict[str, str] = {}
    unmatched = 0

    for rec in records:
        resolved_id: str | None = None
        if rec.item_id and rec.item_id in item_map:
            resolved_id = rec.item_id
        else:
            matched = items_config.resolve_item(item_name=rec.item_name)
            if matched is not None and matched.item_id in item_map:
                resolved_id = matched.item_id
        if resolved_id is None:
            unmatched += 1
            continue

        gacha_counts[resolved_id] = gacha_counts.get(resolved_id, 0) + 1
        ts = rec.pulled_at
        prev_first = first_ts.get(resolved_id)
        if prev_first is None or ts < prev_first:
            first_ts[resolved_id] = ts
        prev_last = last_ts.get(resolved_id)
        if prev_last is None or ts > prev_last:
            last_ts[resolved_id] = ts

    entries: list[CodexEntry] = []
    owned_items = 0
    total_chars = 0
    owned_chars = 0
    total_motives = 0
    owned_motives = 0
    total_five = 0
    owned_five = 0

    for item in items_config.items:
        ov = override_map.get(item.item_id)
        g_cnt = gacha_counts.get(item.item_id, 0)
        extra = ov.extra_copies if ov is not None else 0
        entry = CodexEntry(
            item_id=item.item_id,
            name=item.name,
            item_type=item.item_type,
            rarity=item.rarity,
            is_limited=item.is_limited,
            icon_id=item.icon_id,
            aliases=tuple(item.aliases),
            meta=meta_map.get(item.item_id),
            gacha_count=g_cnt,
            extra_copies=extra,
            override_source_tag=ov.source_tag if ov is not None else None,
            override_note=ov.note if ov is not None else "",
            first_obtained_at=first_ts.get(item.item_id),
            last_obtained_at=last_ts.get(item.item_id),
        )
        entries.append(entry)

        if entry.owned:
            owned_items += 1
        if item.item_type == "character":
            total_chars += 1
            if entry.owned:
                owned_chars += 1
        elif item.item_type == "motive":
            total_motives += 1
            if entry.owned:
                owned_motives += 1
        if item.rarity == 5:
            total_five += 1
            if entry.owned:
                owned_five += 1

    # 默认排序：角色在前 -> 星级降序 -> 已持有优先 -> 限定优先 -> item_id 稳定序
    entries.sort(
        key=lambda e: (
            0 if e.item_type == "character" else 1,
            -int(e.rarity),
            0 if e.owned else 1,
            0 if e.is_limited else 1,
            e.item_id,
        )
    )

    summary = CodexSummary(
        total_items=len(entries),
        owned_items=owned_items,
        total_characters=total_chars,
        owned_characters=owned_chars,
        total_motives=total_motives,
        owned_motives=owned_motives,
        total_five_star=total_five,
        owned_five_star=owned_five,
        unmatched_record_count=unmatched,
    )
    return entries, summary


def list_codex_elements(entries: Sequence[CodexEntry]) -> list[str]:
    """提取图鉴中已配置的所有非空属性标签（按出现顺序去重）。"""
    seen: set[str] = set()
    ordered: list[str] = []
    for entry in entries:
        elem = entry.meta.element.strip() if entry.meta is not None else ""
        if elem and elem not in seen:
            seen.add(elem)
            ordered.append(elem)
    return ordered


def filter_codex_entries(
    entries: Sequence[CodexEntry],
    *,
    item_type: ItemTypeFilter = "all",
    rarity: int = 0,
    ownership: OwnershipFilter = "all",
    limited_only: bool = False,
    element: str = "all",
    query: str = "",
) -> list[CodexEntry]:
    """按类型、星级、持有状态、限定、属性与多语关键词对图鉴条目执行确定性筛选。"""
    q = query.strip().casefold()
    elem_filter = element.strip()
    matched: list[CodexEntry] = []

    for entry in entries:
        if item_type != "all" and entry.item_type != item_type:
            continue
        if rarity in (3, 4, 5) and int(entry.rarity) != rarity:
            continue
        if ownership == "owned" and not entry.owned:
            continue
        if ownership == "unowned" and entry.owned:
            continue
        if limited_only and not entry.is_limited:
            continue
        if elem_filter and elem_filter != "all":
            entry_elem = entry.meta.element.strip() if entry.meta is not None else ""
            if entry_elem != elem_filter:
                continue
        if q:
            haystack_parts = [entry.name, entry.item_id, *entry.aliases]
            if entry.meta is not None:
                haystack_parts.extend(
                    (
                        entry.meta.identity,
                        entry.meta.element,
                        entry.meta.combat_role,
                        entry.meta.faction,
                        entry.meta.obtain_hint,
                    )
                )
            if not any(q in part.casefold() for part in haystack_parts if part):
                continue
        matched.append(entry)

    return matched
