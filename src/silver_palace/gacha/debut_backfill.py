"""首演剧目（新手池）临界留档预警与抽完隐藏后的快速批量补录辅助模块。

公测实机协议核验结论（2026-12-16）：
- 游戏抽满 50 抽「首演剧目（pool_id=4001）」后，客户端下拉框会自动隐藏入口，
  不再向官方申请 pool_id=4001 的签名跳转票据；
- 官方 sign 签名与服务端 Bearer Token 均强绑定 pool_id，且响应带 Cache-Control: no-store，
  故在不修改/不逆向客户端的合规前提下，抽完后无法从官方接口重新拉取新手池历史。
本模块提供：
1. 未抽满 50 抽前的临界防丢提醒文案；
2. 已抽完玩家的一键批量补录记录构造器（写入 record_edit_history，支持一步原子撤销）。
"""

from __future__ import annotations

import uuid
from typing import Final

from silver_palace.config_loader import ItemsConfig
from silver_palace.models.schema import (
    GachaRecordInput,
    ItemType,
    RarityType,
    normalize_utc_iso8601,
)

DEBUT_POOL_MAX_PULLS: Final[int] = 50
DEBUT_BANNER_ID: Final[str] = "banner_debut_drama_v1"
DEBUT_PLACEHOLDER_4STAR: Final[str] = "首演补录·四星角色"
DEBUT_PLACEHOLDER_3STAR: Final[str] = "首演补录·三星动机"


def build_debut_pool_notice(
    debut_pulls: int,
    *,
    max_pulls: int = DEBUT_POOL_MAX_PULLS,
) -> str | None:
    """当新手池处于 1..max_pulls-1 抽临界状态时返回防丢留档提醒，否则返回 None。"""
    if debut_pulls <= 0 or debut_pulls >= max_pulls:
        return None
    remaining = max_pulls - debut_pulls
    return (
        f"【新手池留档提醒】首演剧目当前已记录 {debut_pulls}/{max_pulls} 抽。"
        f"公测抽满 {max_pulls} 抽后游戏内将自动隐藏该池历史入口，建议在最后抽完前先同步留档；"
        f"若已抽完被隐藏，可在「记录同步 → 新手池快速补录」一键补齐剩余 {remaining} 抽。"
    )


def list_debut_five_star_candidates(items_config: ItemsConfig) -> list[str]:
    """返回优先按常驻 5★ 角色排序的候选角色名列表（供新手池补录下拉选用）。"""
    standard_chars = [
        item.name
        for item in items_config.items
        if item.item_type == "character" and item.rarity == 5 and not item.is_limited
    ]
    other_chars = [
        item.name
        for item in items_config.items
        if item.item_type == "character" and item.rarity == 5 and item.is_limited
    ]
    return [*standard_chars, *other_chars]


def build_debut_pool_backfill_records(
    *,
    total_pulls: int,
    pulled_at_utc: str,
    five_star_name: str | None = None,
    five_star_pull_index: int | None = None,
    four_star_count: int = 0,
    is_estimated_pity: bool = False,
    items_config: ItemsConfig | None = None,
    max_pulls: int = DEBUT_POOL_MAX_PULLS,
    seq_offset: int = 0,
) -> list[GachaRecordInput]:
    """构造一组可直接批量写入 SQLite 的首演剧目补录记录（按 seq_in_batch 严格有序）。

    Parameters
    ----------
    total_pulls:
        本次要补录的总抽数（1..max_pulls）。
    pulled_at_utc:
        补录参考时间（UTC ISO-8601 字符串）。
    five_star_name:
        可选：本次补录内出货的 5★ 角色名（留空表示本次补录不含 5★，例如补剩余未出金垫抽）。
    five_star_pull_index:
        可选：5★ 出货位于本次补录的第几抽（1..total_pulls）；省略时默认落在末尾（total_pulls）。
    four_star_count:
        本次补录内附带的 4★ 角色数量（自动按每 10 抽均匀落位，避开 5★ 位置）。
    is_estimated_pity:
        是否勾选“记不清具体出金抽数（按保底估算）”，会记入 raw_payload 供核查。
    items_config:
        用于将 5★ 角色名规范化为标准 item_id / item_type（命中后详情页与五星墙自动显示头像）。
    """
    if total_pulls < 1 or total_pulls > max_pulls:
        raise ValueError(f"补录总抽数必须在 1～{max_pulls} 之间，当前为 {total_pulls}。")
    if seq_offset < 0:
        raise ValueError(f"seq_offset 不可为负数，当前为 {seq_offset}。")

    normalized_utc = normalize_utc_iso8601(pulled_at_utc)
    clean_five = (five_star_name or "").strip()
    has_five = bool(clean_five)

    five_slot_0idx: int | None = None
    if has_five:
        idx_1based = total_pulls if five_star_pull_index is None else int(five_star_pull_index)
        if idx_1based < 1 or idx_1based > total_pulls:
            raise ValueError(f"五星出货抽数必须在 1～{total_pulls} 之间，当前为 {idx_1based}。")
        five_slot_0idx = idx_1based - 1

    max_four = total_pulls - (1 if has_five else 0)
    if four_star_count < 0 or four_star_count > max_four:
        raise ValueError(f"四星数量必须在 0～{max_four} 之间，当前为 {four_star_count}。")

    # 为 4★ 挑选位置：优先落在每 10 抽保底点（第 10/20/30/40/50 抽），再从后往前补足剩余槽位
    four_slots: set[int] = set()
    if four_star_count > 0:
        preferred = [i for i in range(9, total_pulls, 10) if i != five_slot_0idx]
        for slot in preferred:
            if len(four_slots) >= four_star_count:
                break
            four_slots.add(slot)
        for slot in range(total_pulls - 1, -1, -1):
            if len(four_slots) >= four_star_count:
                break
            if slot != five_slot_0idx and slot not in four_slots:
                four_slots.add(slot)

    # 规范化 5★ 物品信息（严格校验匹配项必须是 5★ 角色，禁止低星/动机串写）
    resolved_five_id: str | None = None
    resolved_five_name = clean_five
    resolved_five_type: ItemType = "character"
    mapping_version = "manual"
    if has_five and items_config is not None:
        matched = items_config.resolve_item(item_name=clean_five)
        if matched is not None:
            if matched.rarity != 5 or matched.item_type != "character":
                type_label = "角色" if matched.item_type == "character" else "动机/武器"
                raise ValueError(
                    f"'{clean_five}' 在词典中为 {matched.rarity}★ {type_label}，"
                    "首演剧目五星槽位仅允许 5★ 角色，请核对后重试。"
                )
            resolved_five_id = matched.item_id
            resolved_five_name = matched.name
            resolved_five_type = matched.item_type
            mapping_version = items_config.content_hash

    batch_id = f"debut_backfill_{uuid.uuid4().hex[:10]}"
    records: list[GachaRecordInput] = []
    for idx in range(total_pulls):
        if idx == five_slot_0idx:
            item_id = resolved_five_id
            item_name = resolved_five_name
            item_type = resolved_five_type
            rarity: RarityType = 5
            item_mapping_ver = mapping_version
        elif idx in four_slots:
            item_id = None
            item_name = DEBUT_PLACEHOLDER_4STAR
            item_type = "character"
            rarity = 4
            item_mapping_ver = "manual"
        else:
            item_id = None
            item_name = DEBUT_PLACEHOLDER_3STAR
            item_type = "motive"
            rarity = 3
            item_mapping_ver = "manual"

        effective_seq = seq_offset + idx
        records.append(
            GachaRecordInput(
                remote_id=None,
                pool_type="debut_drama",
                banner_id=DEBUT_BANNER_ID,
                item_id=item_id,
                raw_item_id=None,
                item_name=item_name,
                item_type=item_type,
                rarity=rarity,
                is_rate_up=None,
                is_manual_override=True,
                pulled_at=normalized_utc,
                source_order=effective_seq,
                seq_in_batch=effective_seq,
                source_batch_id=batch_id,
                source_row_index=idx,
                mapping_version=item_mapping_ver,
                source="manual",
                raw_payload={
                    "debut_backfill": True,
                    "estimated_pity": is_estimated_pity,
                    "pull_index_in_backfill": idx + 1,
                },
            )
        )

    return records
