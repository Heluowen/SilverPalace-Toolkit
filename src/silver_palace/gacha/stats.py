"""五卡池规则解耦保底状态机、期数重算门面与离线反应釜晶体抽数规划器。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import numpy as np

from silver_palace.config_loader import BannersConfig, ItemsConfig, PoolRule, RulesConfig
from silver_palace.gacha.collectors.dedup import sort_records_chronologically
from silver_palace.models.database import Database
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    GachaRecord,
    GachaRecordInput,
    PoolType,
)

INCOMPLETE_HISTORY_NOTE: Final[str] = "基于已知记录计数（历史记录可能存在断层，非绝对零起点）"


@dataclass(frozen=True, slots=True)
class GoldPullEvent:
    """单次五星出金事件明细（供出金序列条、统计与战报渲染使用）。"""

    pull_index: int  # 在该池已知序列中的全局第几抽（1-based）
    pulls_used: int  # 自上次任意五星起消耗的抽数
    pity_used: int  # 自上次触发硬保底重置起消耗的抽数
    item_id: str | None
    item_name: str
    item_type: str
    banner_id: str | None
    pulled_at: str
    is_rate_up: bool | None
    was_hard_pity: bool
    was_guaranteed_up: bool


@dataclass(frozen=True, slots=True)
class PoolStats:
    """单个卡池的完整状态机统计结果（100% 由 rules.json 驱动）。"""

    pool_type: PoolType
    display_name: str
    total_pulls: int
    count_5star: int
    count_4star: int
    count_3star: int
    rate_up_5star_count: int
    off_banner_5star_count: int
    unknown_rate_up_5star_count: int
    # 保底进度
    pity_5star_current: int  # 距上次触发硬保底重置的已垫抽数
    pulls_since_last_5star: int  # 距上次任意五星的已垫抽数（尾段抽数）
    pity_4star_current: int
    hard_pity: int
    pity_4star: int
    hard_pity_carries_over: bool
    hard_pity_resets_on: str
    rate_up_share_5star: float | None
    guaranteed_up_next: bool
    # 新手池 / 上限池专属状态
    max_pulls: int | None
    remaining_max_pulls: int | None
    is_exhausted: bool
    # 均值与分布
    avg_pulls_per_5star: float | None
    avg_pulls_per_rate_up_5star: float | None
    gold_events: tuple[GoldPullEvent, ...]
    # 数据完整性提示（P1-GC-02）
    history_incomplete: bool
    notes: tuple[str, ...]
    best_rate_up_pulls: int | None = None
    worst_rate_up_pulls: int | None = None


def effective_gold_cost(event: GoldPullEvent, *, hard_pity_resets_on: str) -> int:
    """返回该次出金的真实展示抽数。

    在「仅限定 UP 重置大保底（rate_up_5star）」的限定池中：
    - 限定 UP 五星展示大保底真实累计消耗 `pity_used`（中途歪常驻 15 抽后第 75 抽出限定，返回 75）；
    - 中途歪出的常驻五星不重置大保底，展示距上次出金间隔 `pulls_used`。
    在其余按任意五星重置（any_5star）的卡池中，一律返回 `pulls_used`。
    """
    if hard_pity_resets_on == "rate_up_5star" and event.is_rate_up is True:
        return event.pity_used
    return event.pulls_used


@dataclass(frozen=True, slots=True)
class AccountGachaSummary:
    """账号全五池汇总统计快照。"""

    total_pulls: int
    total_5star: int
    total_4star: int
    total_3star: int
    total_rate_up_5star: int
    currency_name: str
    currency_per_pull: int
    estimated_currency_spent: int
    pools: dict[PoolType, PoolStats]
    has_incomplete_history: bool


@dataclass(frozen=True, slots=True)
class PullPlanResult:
    """离线反应釜晶体与票券抽数规划结果。"""

    pool_type: PoolType
    display_name: str
    target_copies: int
    current_pity: int
    guaranteed_up_next: bool
    available_pulls_from_currency: int
    available_tickets: int
    total_available_pulls: int
    worst_case_pulls_needed: int
    expected_pulls_needed: float
    pulls_shortfall_worst_case: int
    currency_shortfall_worst_case: int
    hit_probability: float
    currency_name: str
    currency_per_pull: int


def single_pull_5star_prob(rule: PoolRule, pity_count_next: int) -> float:
    """根据 rules.json 的单池规则计算第 `pity_count_next` 抽（1-based）的 5★ 出货概率。"""
    if pity_count_next <= 0:
        raise ValueError("pity_count_next 必须 >= 1。")
    if pity_count_next >= rule.hard_pity:
        return 1.0
    if rule.soft_pity_start is not None and pity_count_next >= rule.soft_pity_start:
        steps = pity_count_next - rule.soft_pity_start + 1
        return min(1.0, rule.base_rate_5star + steps * rule.soft_pity_step)
    return rule.base_rate_5star


def build_pity_pmf(rule: PoolRule) -> np.ndarray:
    """构建单轮 5★ 出金所需抽数 k ∈ {1..hard_pity} 的精确概率质量函数（PMF）。"""
    h = rule.hard_pity
    pmf = np.zeros(h, dtype=np.float64)
    survival = 1.0
    for k in range(1, h + 1):
        p = single_pull_5star_prob(rule, k)
        pmf[k - 1] = survival * p
        survival *= 1.0 - p
    # 数值归一化消除浮点极小漂移
    total = float(pmf.sum())
    if total > 0.0:
        pmf /= total
    return pmf


def expected_pulls_for_one_5star(rule: PoolRule) -> float:
    """计算单池在规则下平均多少抽出 1 颗任意 5★（精确数学期望）。"""
    pmf = build_pity_pmf(rule)
    ks = np.arange(1, rule.hard_pity + 1, dtype=np.float64)
    return float(np.dot(ks, pmf))


def compute_pool_stats(
    pool_type: PoolType,
    records: Sequence[GachaRecord | GachaRecordInput],
    rules_config: RulesConfig,
    *,
    has_history_gap: bool = False,
) -> PoolStats:
    """运行单池保底状态机（100% 由 rules_config 驱动，区分 any_5star / rate_up_5star 与新手池）。"""
    if pool_type not in rules_config.pools:
        raise ValueError(f"rules.json 中未定义卡池规则：'{pool_type}'")
    rule = rules_config.pools[pool_type]

    pool_records = [r for r in records if r.pool_type == pool_type]
    ordered = sort_records_chronologically(pool_records)

    total_pulls = len(ordered)
    count_5 = 0
    count_4 = 0
    count_3 = 0
    rate_up_5 = 0
    off_banner_5 = 0
    unknown_up_5 = 0

    pity_5_reset = 0  # 按 rule.hard_pity_resets_on 计数的硬保底进度
    pulls_since_any_5 = 0  # 距上次任意 5★ 抽数
    pity_4 = 0
    guaranteed_up_next = False
    has_partial_up = rule.rate_up_share_5star is not None and 0.0 < rule.rate_up_share_5star < 1.0

    gold_events: list[GoldPullEvent] = []
    notes: list[str] = []
    detected_incomplete = has_history_gap

    for idx, rec in enumerate(ordered, start=1):
        pity_5_reset += 1
        pulls_since_any_5 += 1
        pity_4 += 1

        if rec.rarity == 5:
            count_5 += 1
            pity_4 = 0

            # 检测明显超过硬保底的间隔（说明中间缺失记录，兼顾 rate_up_5star 累计大保底）
            if pulls_since_any_5 > rule.hard_pity or (
                rule.hard_pity_resets_on == "rate_up_5star" and pity_5_reset > rule.hard_pity
            ):
                detected_incomplete = True

            # 判定是否 UP：若卡池本身 rate_up_share_5star == 1.0 且记录未显式标 False，视为 UP
            effective_rate_up = rec.is_rate_up
            if effective_rate_up is None and rule.rate_up_share_5star == 1.0:
                effective_rate_up = True

            if effective_rate_up is True:
                rate_up_5 += 1
            elif effective_rate_up is False:
                off_banner_5 += 1
            else:
                unknown_up_5 += 1

            was_hard_pity = pity_5_reset >= rule.hard_pity
            was_guaranteed = guaranteed_up_next and (effective_rate_up is True)

            gold_events.append(
                GoldPullEvent(
                    pull_index=idx,
                    pulls_used=pulls_since_any_5,
                    pity_used=pity_5_reset,
                    item_id=rec.item_id,
                    item_name=rec.item_name,
                    item_type=rec.item_type,
                    banner_id=rec.banner_id,
                    pulled_at=rec.pulled_at,
                    is_rate_up=effective_rate_up,
                    was_hard_pity=was_hard_pity,
                    was_guaranteed_up=was_guaranteed,
                )
            )

            pulls_since_any_5 = 0

            # 严格按 rule.hard_pity_resets_on 更新保底与大小保底状态
            if rule.hard_pity_resets_on == "any_5star":
                pity_5_reset = 0
                if has_partial_up:
                    if effective_rate_up is False:
                        guaranteed_up_next = True
                    elif effective_rate_up is True:
                        guaranteed_up_next = False
                    else:
                        guaranteed_up_next = False
            else:
                # hard_pity_resets_on == "rate_up_5star"
                if effective_rate_up is True:
                    pity_5_reset = 0
                    guaranteed_up_next = False
                elif effective_rate_up is False:
                    # 歪常驻：不重置定向硬保底计数；若属于 0 < share < 1 小保底池，下金大保底
                    if has_partial_up:
                        guaranteed_up_next = True
                else:
                    # 未知是否 UP 时保守重置并清理大保底残留，避免虚高超硬保底或陈旧状态
                    detected_incomplete = True
                    pity_5_reset = 0
                    guaranteed_up_next = False
                    notes.append("存在未标注 UP 状态的五星记录，定向保底计数按保守策略估算。")
        elif rec.rarity == 4:
            count_4 += 1
            pity_4 = 0
        else:
            count_3 += 1

    # 尾段抽数达到或超出硬保底说明历史不完整或缺少出金记录（含 rate_up_5star 累计进度）
    if total_pulls > 0 and (
        pulls_since_any_5 >= rule.hard_pity
        or (rule.hard_pity_resets_on == "rate_up_5star" and pity_5_reset >= rule.hard_pity)
    ):
        detected_incomplete = True

    remaining_max_pulls: int | None = None
    is_exhausted = False
    if rule.max_pulls is not None:
        remaining_max_pulls = max(0, rule.max_pulls - total_pulls)
        is_exhausted = total_pulls >= rule.max_pulls
        if not rule.hard_pity_carries_over:
            notes.append(f"{rule.display_name}保底独立计数，不向其他卡池继承。")
        if total_pulls > rule.max_pulls:
            detected_incomplete = True
            notes.append(
                f"记录总抽数（{total_pulls}）超出该池上限（{rule.max_pulls}），请检查重复或误归类记录。"
            )

    if detected_incomplete:
        notes.insert(0, INCOMPLETE_HISTORY_NOTE)

    avg_5star = round((total_pulls - pulls_since_any_5) / count_5, 2) if count_5 > 0 else None
    up_costs = [
        effective_gold_cost(e, hard_pity_resets_on=rule.hard_pity_resets_on)
        for e in gold_events
        if e.is_rate_up is True
    ]
    if up_costs:
        avg_up_5star: float | None = round(sum(up_costs) / len(up_costs), 2)
        best_up_pulls: int | None = min(up_costs)
        worst_up_pulls: int | None = max(up_costs)
    else:
        avg_up_5star = None
        best_up_pulls = None
        worst_up_pulls = None

    return PoolStats(
        pool_type=pool_type,
        display_name=rule.display_name,
        total_pulls=total_pulls,
        count_5star=count_5,
        count_4star=count_4,
        count_3star=count_3,
        rate_up_5star_count=rate_up_5,
        off_banner_5star_count=off_banner_5,
        unknown_rate_up_5star_count=unknown_up_5,
        pity_5star_current=pity_5_reset,
        pulls_since_last_5star=pulls_since_any_5,
        pity_4star_current=pity_4,
        hard_pity=rule.hard_pity,
        pity_4star=rule.pity_4star,
        hard_pity_carries_over=rule.hard_pity_carries_over,
        hard_pity_resets_on=rule.hard_pity_resets_on,
        rate_up_share_5star=rule.rate_up_share_5star,
        guaranteed_up_next=guaranteed_up_next,
        max_pulls=rule.max_pulls,
        remaining_max_pulls=remaining_max_pulls,
        is_exhausted=is_exhausted,
        avg_pulls_per_5star=avg_5star,
        avg_pulls_per_rate_up_5star=avg_up_5star,
        gold_events=tuple(gold_events),
        history_incomplete=detected_incomplete,
        notes=tuple(dict.fromkeys(notes)),
        best_rate_up_pulls=best_up_pulls,
        worst_rate_up_pulls=worst_up_pulls,
    )


def compute_all_pools_stats(
    records: Sequence[GachaRecord | GachaRecordInput],
    rules_config: RulesConfig,
    *,
    incomplete_pools: Sequence[PoolType] = (),
) -> AccountGachaSummary:
    """一次性计算全部五大卡池统计结果与总览 KPI。"""
    gap_set = set(incomplete_pools)
    pools: dict[PoolType, PoolStats] = {}
    for pool_type in ALL_POOL_TYPES:
        pools[pool_type] = compute_pool_stats(
            pool_type,
            records,
            rules_config,
            has_history_gap=pool_type in gap_set,
        )

    total_pulls = sum(p.total_pulls for p in pools.values())
    total_5 = sum(p.count_5star for p in pools.values())
    total_4 = sum(p.count_4star for p in pools.values())
    total_3 = sum(p.count_3star for p in pools.values())
    total_up_5 = sum(p.rate_up_5star_count for p in pools.values())
    per_pull = rules_config.currency.per_pull

    return AccountGachaSummary(
        total_pulls=total_pulls,
        total_5star=total_5,
        total_4star=total_4,
        total_3star=total_3,
        total_rate_up_5star=total_up_5,
        currency_name=rules_config.currency.name,
        currency_per_pull=per_pull,
        estimated_currency_spent=total_pulls * per_pull,
        pools=pools,
        has_incomplete_history=any(p.history_incomplete for p in pools.values()),
    )


def _exact_hit_probability_dp(
    rule: PoolRule,
    *,
    available_pulls: int,
    current_pity: int,
    target_copies: int,
    guaranteed_up_next: bool,
) -> float:
    """使用精确动态规划计算在 available_pulls 抽内获得至少 target_copies 个目标 5★ 的概率。"""
    if target_copies <= 0:
        return 1.0
    if available_pulls <= 0:
        return 0.0

    h = rule.hard_pity
    safe_pity = max(0, min(current_pity, h - 1))

    # 判定每次出 5★ 时命中目标的概率与保底重置策略：
    # - rate_up_share_5star is None 或 1.0：任意 5★ 即目标（100% 命中）
    # - 0 < share < 1 且 any_5star 重置：歪常驻归零保底、下金大保底（最坏 2H）
    # - 0 < share < 1 且 rate_up_5star 重置：歪常驻保底不归零、第 H 抽必出 UP（最坏 1H）
    has_5050 = rule.rate_up_share_5star is not None and 0.0 < rule.rate_up_share_5star < 1.0
    up_prob = 1.0 if not has_5050 else float(rule.rate_up_share_5star)  # type: ignore[arg-type]
    non_resetting_up_pity = has_5050 and rule.hard_pity_resets_on == "rate_up_5star"

    # 状态：dp[got, guaranteed_flag, pity] = 概率
    # got ∈ [0..target_copies]，到达 target_copies 为吸收态
    g_dim = 2 if has_5050 else 1
    dp = np.zeros((target_copies + 1, g_dim, h), dtype=np.float64)
    init_g = 1 if (has_5050 and guaranteed_up_next) else 0
    dp[0, init_g, safe_pity] = 1.0

    p_table = np.array([single_pull_5star_prob(rule, k) for k in range(1, h + 1)], dtype=np.float64)

    for _ in range(available_pulls):
        next_dp = np.zeros_like(dp)
        # 吸收态（已达成目标数）直接保留
        next_dp[target_copies, 0, 0] += float(dp[target_copies].sum())

        for got in range(target_copies):
            for g_flag in range(g_dim):
                vec = dp[got, g_flag]
                if not np.any(vec):
                    continue

                hit_vec = vec * p_table
                miss_vec = vec - hit_vec

                # 未出 5★：pity -> pity + 1（pity == h-1 时 p_table[-1] == 1.0，miss_vec[-1] == 0）
                if h > 1:
                    next_dp[got, g_flag, 1:] += miss_vec[:-1]

                if non_resetting_up_pity:
                    # 硬保底抽（pity == h-1）强制必出 UP 5★ 并重置保底
                    hard_hit = float(hit_vec[h - 1])
                    early_hits = hit_vec[: h - 1]
                    if hard_hit > 0.0:
                        if got + 1 == target_copies:
                            next_dp[target_copies, 0, 0] += hard_hit
                        else:
                            next_dp[got + 1, 0, 0] += hard_hit
                    if early_hits.size > 0 and np.any(early_hits):
                        if g_flag == 1:
                            early_up_total = float(early_hits.sum())
                            if got + 1 == target_copies:
                                next_dp[target_copies, 0, 0] += early_up_total
                            else:
                                next_dp[got + 1, 0, 0] += early_up_total
                        else:
                            early_up_total = float(early_hits.sum()) * up_prob
                            if got + 1 == target_copies:
                                next_dp[target_copies, 0, 0] += early_up_total
                            else:
                                next_dp[got + 1, 0, 0] += early_up_total
                            # 提前歪常驻：保底计数不重置（pity -> pity + 1）且进入大保底
                            next_dp[got, 1, 1:] += early_hits * (1.0 - up_prob)
                    continue

                total_hit = float(hit_vec.sum())
                if total_hit <= 0.0:
                    continue

                if not has_5050 or g_flag == 1:
                    # 必中目标（不歪池 / 常驻池 / 已在大保底）
                    if got + 1 == target_copies:
                        next_dp[target_copies, 0, 0] += total_hit
                    else:
                        next_dp[got + 1, 0, 0] += total_hit
                else:
                    # 经典大小保底：up_prob 命中目标，(1 - up_prob) 歪常驻重置保底进入大保底
                    hit_up = total_hit * up_prob
                    hit_off = total_hit * (1.0 - up_prob)
                    if got + 1 == target_copies:
                        next_dp[target_copies, 0, 0] += hit_up
                    else:
                        next_dp[got + 1, 0, 0] += hit_up
                    next_dp[got, 1, 0] += hit_off

        dp = next_dp

    return float(min(1.0, max(0.0, dp[target_copies].sum())))


def _expected_pulls_non_resetting_dp(
    rule: PoolRule,
    *,
    current_pity: int,
    guaranteed_up_next: bool,
) -> float:
    """以 O(H^2) 单遍生存函数 DP 计算 rate_up_5star 不重置机制下获取 1 个 UP 的期望抽数。"""
    h = rule.hard_pity
    safe_pity = max(0, min(current_pity, h - 1))
    up_prob = (
        float(rule.rate_up_share_5star)
        if (rule.rate_up_share_5star is not None and 0.0 < rule.rate_up_share_5star < 1.0)
        else 1.0
    )
    p_table = np.array([single_pull_5star_prob(rule, k) for k in range(1, h + 1)], dtype=np.float64)

    # state[g_flag, pity] = 尚未获得目标 UP 的概率质量（g_flag=0 未大保底, g_flag=1 已大保底）
    state = np.zeros((2, h), dtype=np.float64)
    state[1 if guaranteed_up_next else 0, safe_pity] = 1.0

    # E[T] = sum_{t=0}^{h - safe_pity - 1} P(T > t)
    expected = 0.0
    max_steps = h - safe_pity
    for _ in range(max_steps):
        survival = float(state.sum())
        if survival <= 1e-15:
            break
        expected += survival

        next_state = np.zeros_like(state)
        for g_flag in (0, 1):
            vec = state[g_flag]
            if not np.any(vec):
                continue
            hit_vec = vec * p_table
            miss_vec = vec - hit_vec
            if h > 1:
                next_state[g_flag, 1:] += miss_vec[:-1]
            # 仅未大保底且在硬保底前（pity < h-1）歪常驻时继续留在未达成状态，且保底计数递增不归零
            if g_flag == 0 and h > 1:
                next_state[1, 1:] += hit_vec[:-1] * (1.0 - up_prob)
        state = next_state

    return expected


def plan_pulls(
    pool_type: PoolType,
    rules_config: RulesConfig,
    *,
    current_currency: int = 0,
    tickets: int = 0,
    current_pity: int = 0,
    target_copies: int = 1,
    guaranteed_up_next: bool = False,
    extra_currency_budget: int = 0,
    already_pulled: int = 0,
) -> PullPlanResult:
    """离线反应釜晶体抽数规划器：结合规则与真实已垫保底计算缺口与精确出货概率。"""
    if pool_type not in rules_config.pools:
        raise ValueError(f"未知卡池类型：'{pool_type}'")
    if (
        current_currency < 0
        or tickets < 0
        or current_pity < 0
        or extra_currency_budget < 0
        or already_pulled < 0
    ):
        raise ValueError("规划器输入数值（晶体、票券、已垫保底、预计预算、已抽数）不得为负数。")
    if target_copies < 1 or target_copies > 20:
        raise ValueError("target_copies 必须在 1..20 之间。")

    rule = rules_config.pools[pool_type]
    per_pull = rules_config.currency.per_pull
    safe_pity = min(current_pity, rule.hard_pity - 1)

    pulls_from_currency = (current_currency + extra_currency_budget) // per_pull
    total_available = pulls_from_currency + tickets

    has_5050 = rule.rate_up_share_5star is not None and 0.0 < rule.rate_up_share_5star < 1.0
    if not has_5050 or rule.hard_pity_resets_on == "rate_up_5star":
        # 不歪池 / 无 UP 池 / 定向硬保底不因歪常驻重置：每个目标至多吃 1 次硬保底
        worst_first = rule.hard_pity - safe_pity
        worst_case = worst_first + (target_copies - 1) * rule.hard_pity
        if not has_5050:
            pmf = build_pity_pmf(rule)
            cond_weights = pmf[safe_pity:]
            cond_sum = float(cond_weights.sum())
            rem_steps = np.arange(1, rule.hard_pity - safe_pity + 1, dtype=np.float64)
            exp_first = float(np.dot(rem_steps, cond_weights) / cond_sum) if cond_sum > 0 else 0.0
            exp_full = expected_pulls_for_one_5star(rule)
            expected_needed = exp_first + (target_copies - 1) * exp_full
        else:
            exp_first = _expected_pulls_non_resetting_dp(
                rule,
                current_pity=safe_pity,
                guaranteed_up_next=guaranteed_up_next,
            )
            exp_full = (
                _expected_pulls_non_resetting_dp(rule, current_pity=0, guaranteed_up_next=False)
                if target_copies > 1
                else 0.0
            )
            expected_needed = exp_first + (target_copies - 1) * exp_full
    else:
        up_prob = float(rule.rate_up_share_5star)  # type: ignore[arg-type]
        # 50/50 大小保底机制：未大保底时最坏需 2 个硬保底，已大保底时首金至多 1 个硬保底
        first_worst = (
            (rule.hard_pity - safe_pity) if guaranteed_up_next else (2 * rule.hard_pity - safe_pity)
        )
        worst_case = first_worst + (target_copies - 1) * (2 * rule.hard_pity)

        pmf = build_pity_pmf(rule)
        cond_weights = pmf[safe_pity:]
        cond_sum = float(cond_weights.sum())
        rem_steps = np.arange(1, rule.hard_pity - safe_pity + 1, dtype=np.float64)
        exp_next_gold = float(np.dot(rem_steps, cond_weights) / cond_sum) if cond_sum > 0 else 0.0
        exp_full_gold = expected_pulls_for_one_5star(rule)

        # 首目标期望 = 下金期望 + (若未大保底，歪的概率 * 再抽1金期望)
        exp_first_target = (
            exp_next_gold
            if guaranteed_up_next
            else (exp_next_gold + (1.0 - up_prob) * exp_full_gold)
        )
        exp_subsequent_target = (2.0 - up_prob) * exp_full_gold
        expected_needed = exp_first_target + (target_copies - 1) * exp_subsequent_target

    # 若属于新手上限池且总可用抽数受 max_pulls - already_pulled 剩余上限约束
    effective_available = total_available
    if rule.max_pulls is not None:
        remaining_cap = max(0, rule.max_pulls - already_pulled)
        effective_available = min(total_available, remaining_cap)

    if effective_available >= worst_case:
        hit_prob = 1.0
    else:
        hit_prob = _exact_hit_probability_dp(
            rule,
            available_pulls=effective_available,
            current_pity=safe_pity,
            target_copies=target_copies,
            guaranteed_up_next=guaranteed_up_next,
        )

    shortfall_pulls = max(0, worst_case - total_available)
    shortfall_currency = shortfall_pulls * per_pull

    return PullPlanResult(
        pool_type=pool_type,
        display_name=rule.display_name,
        target_copies=target_copies,
        current_pity=safe_pity,
        guaranteed_up_next=guaranteed_up_next,
        available_pulls_from_currency=pulls_from_currency,
        available_tickets=tickets,
        total_available_pulls=total_available,
        worst_case_pulls_needed=worst_case,
        expected_pulls_needed=round(expected_needed, 2),
        pulls_shortfall_worst_case=shortfall_pulls,
        currency_shortfall_worst_case=shortfall_currency,
        hit_probability=round(hit_prob, 6),
        currency_name=rules_config.currency.name,
        currency_per_pull=per_pull,
    )


def recalculate_account_banners(
    db: Database,
    account_id: int,
    banners_config: BannersConfig,
    *,
    items_config: ItemsConfig | None = None,
) -> int:
    """幂等重算账号破幕记录的 item_id / banner_id / is_rate_up（严格保护手工修正项）。"""
    return db.recalculate_banners(account_id, banners_config, items_config=items_config)
