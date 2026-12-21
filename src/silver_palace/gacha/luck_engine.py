"""确定性固定种子蒙特卡洛欧非评估引擎（含软保底、尾段抽数修正与不歪池权重重分配）。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import numpy as np

from silver_palace.config_loader import PoolRule, RulesConfig
from silver_palace.gacha.stats import (
    AccountGachaSummary,
    PoolStats,
    build_pity_pmf,
    compute_all_pools_stats,
    effective_gold_cost,
)
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    GachaRecord,
    GachaRecordInput,
    LuckSnapshot,
    PoolType,
)

LUCK_ALGORITHM_VERSION: Final[str] = "2.0.0"
DEFAULT_SIMULATIONS: Final[int] = 20_000
PRIOR_PULLS_N0: Final[int] = 60
SMALL_SAMPLE_THRESHOLD: Final[int] = 50

# 五维欧气基础权重（总和 1.00：出金效率 / 限定效率 / 提前爆发 / 抗非稳健 / 紫光手气）
BASE_WEIGHTS: Final[dict[str, float]] = {
    "u_gold": 0.30,
    "u_limited": 0.24,
    "u_pity": 0.16,
    "u_steady": 0.18,
    "u_4star": 0.12,
}
FIVE_DIM_ORDER: Final[tuple[str, ...]] = (
    "u_gold",
    "u_limited",
    "u_pity",
    "u_steady",
    "u_4star",
)

SMALL_SAMPLE_LABEL: Final[str] = "样本不足（仅供参考）"
LUCK_DISCLAIMER: Final[str] = "本评分为基于规则概率的娱乐统计分位评估，不构成对未来抽卡运气的预测。"

GRADE_TABLE: Final[tuple[tuple[float, str, str], ...]] = (
    (95.0, "EX", "EX 银都首席神探"),
    (80.0, "S", "S 名门金徽大侦探"),
    (60.0, "A", "A 敏锐破幕特派员"),
    (40.0, "B", "B 稳健巡夜调查官"),
    (20.0, "C", "C 雾都苦行见习生"),
    (0.0, "D", "D 百抽保底守夜人"),
)


@dataclass(frozen=True, slots=True)
class DimensionScore:
    """单个欧非维度的得分、激活状态与有效权重。"""

    key: str
    label: str
    score: float | None  # 0..100，退化未激活时为 None
    weight: float  # 最终归一权重（0.0 表示权重已重分配）
    active: bool
    note: str


@dataclass(frozen=True, slots=True)
class LuckReport:
    """可复现、可解释的欧非评估完整报告（P1-GC-03 / P1-GC-04）。"""

    account_id: int
    total_pulls: int
    simulations: int
    seed_used: int
    rules_hash: str
    algorithm_version: str
    raw_composite_score: float
    composite_score: float
    grade: str
    title: str
    dimensions: dict[str, DimensionScore]
    up_dimension_redistributed: bool
    is_small_sample: bool
    sample_notice: str | None
    disclaimer: str
    highlights: tuple[str, ...]
    lowlights: tuple[str, ...]

    def to_snapshot(self) -> LuckSnapshot:
        """转换为可写入 SQLite luck_snapshots 表的持久化快照。"""
        payload = {
            "raw_composite_score": self.raw_composite_score,
            "simulations": self.simulations,
            "up_dimension_redistributed": self.up_dimension_redistributed,
            "is_small_sample": self.is_small_sample,
            "dimensions": {
                k: {
                    "label": d.label,
                    "score": d.score,
                    "weight": d.weight,
                    "active": d.active,
                    "note": d.note,
                }
                for k, d in self.dimensions.items()
            },
            "highlights": list(self.highlights),
            "lowlights": list(self.lowlights),
        }
        return LuckSnapshot(
            account_id=self.account_id,
            total_pulls=self.total_pulls,
            composite_score=self.composite_score,
            grade=self.grade,
            title=self.title,
            seed_used=self.seed_used,
            rules_hash=self.rules_hash,
            algorithm_version=self.algorithm_version,
            snapshot_json=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        )


def derive_luck_seed(
    *,
    account_id: int,
    total_pulls: int,
    rules_hash: str,
    algorithm_version: str = LUCK_ALGORITHM_VERSION,
) -> int:
    """确定性 64-bit 随机种子派生：SHA256(account_id | total_pulls | rules_hash | version)。"""
    material = f"{account_id}|{total_pulls}|{rules_hash}|{algorithm_version}".encode()
    digest = hashlib.sha256(material).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=False)


def score_to_grade_and_title(score: float) -> tuple[str, str]:
    """将 0..100 综合欧气分映射至维多利亚侦探六档评级与称号。"""
    clamped = max(0.0, min(100.0, score))
    for threshold, grade, title in GRADE_TABLE:
        if clamped >= threshold:
            return grade, title
    return "D", "D 百抽保底守夜人"


def _burst_score_for_steps(steps: np.ndarray, hard_pity: int) -> np.ndarray:
    """计算每次 5★ 出金的「提前爆发」正向惊喜分（向量化，仅奖励 60% 硬保底前的提前出货）。"""
    cutoff = 0.60 * hard_pity
    if cutoff <= 0.0:
        return np.zeros(steps.shape, dtype=np.float64)
    ratio = np.clip((cutoff - steps.astype(np.float64)) / cutoff, 0.0, 1.0)
    return np.power(ratio, 1.5)


def _burst_score_scalar(steps: int, hard_pity: int) -> float:
    clamped = min(max(1, steps), hard_pity)
    cutoff = 0.60 * hard_pity
    if cutoff <= 0.0:
        return 0.0
    ratio = max(0.0, min(1.0, (cutoff - clamped) / cutoff))
    return float(ratio**1.5)


def _steady_score_for_steps(steps: np.ndarray, hard_pity: int) -> np.ndarray:
    """计算每次 5★ 出金或长尾垫抽的「抗非稳健」防沉底分（向量化，越远离 60%~100% 深水区越高）。"""
    safe_zone = 0.60 * hard_pity
    span = hard_pity - safe_zone
    if span <= 0.0:
        return np.zeros(steps.shape, dtype=np.float64)
    excess = np.clip((steps.astype(np.float64) - safe_zone) / span, 0.0, 1.0)
    return -np.power(excess, 1.5)


def _steady_score_scalar(steps: int, hard_pity: int) -> float:
    clamped = min(max(0, steps), hard_pity)
    safe_zone = 0.60 * hard_pity
    span = hard_pity - safe_zone
    if span <= 0.0:
        return 0.0
    excess = max(0.0, min(1.0, (clamped - safe_zone) / span))
    return float(-(excess**1.5))


def _build_4star_segment_cdfs(rule: PoolRule) -> np.ndarray:
    """预计算长度 L ∈ [0..hard_pity] 的连续非 5★ 区间内获得 4★ 数量的精确 CDF 表。

    由于每次 5★ 都会将 4★ 保底归零，各段非 5★ 区间严格独立同分布，
    通过 DP 预计算 CDF 表后每次 5★ 跳跃只需 O(1) 向量化采样，零近似且无额外抽数循环。
    """
    max_len = rule.hard_pity
    pity_4 = rule.pity_4star
    non_5_mass = rule.base_rate_4star + rule.base_rate_3star
    p4_cond = (rule.base_rate_4star / non_5_mass) if non_5_mass > 0.0 else 0.0
    p4_cond = min(1.0, max(0.0, p4_cond))

    # state[p4, k4] = 概率，p4 ∈ [0..pity_4-1] 表示当前连续未出 4★ 抽数
    # 最多产出 max_len 个 4★
    state = np.zeros((pity_4, max_len + 1), dtype=np.float64)
    state[0, 0] = 1.0

    cdfs = np.zeros((max_len + 1, max_len + 1), dtype=np.float64)
    cdfs[0, :] = 1.0

    for length in range(1, max_len + 1):
        next_state = np.zeros_like(state)
        # p4 < pity_4 - 1：以 p4_cond 出 4★，以 1 - p4_cond 未出
        if pity_4 > 1:
            non_pity = state[: pity_4 - 1, :length]
            # 出 4★ -> p4=0, k4+1
            next_state[0, 1 : length + 1] += non_pity.sum(axis=0) * p4_cond
            # 未出 4★ -> p4+1, k4
            next_state[1:pity_4, :length] += non_pity * (1.0 - p4_cond)
        # p4 == pity_4 - 1：必出 4★（概率 1.0）-> p4=0, k4+1
        next_state[0, 1 : length + 1] += state[pity_4 - 1, :length]

        state = next_state
        pmf_k4 = state.sum(axis=0)
        cdf_row = np.cumsum(pmf_k4)
        total = float(cdf_row[-1])
        if total > 0.0:
            cdf_row /= total
        cdf_row[-1] = 1.0
        cdfs[length] = cdf_row

    return cdfs


def _sample_4star_counts(
    seg_cdfs: np.ndarray,
    lengths: np.ndarray,
    rng: np.random.Generator,
) -> np.ndarray:
    """给定每条路径的非 5★ 区间长度数组 lengths，按精确 CDF 表向量化采样 4★ 数量。"""
    n = lengths.size
    if n == 0:
        return np.zeros(0, dtype=np.int32)
    u = rng.random(n)
    order = np.argsort(lengths, kind="quicksort")
    sorted_lens = lengths[order]
    sorted_u = u[order]

    # 利用排序后的连续区间边界进行 O(1) 切片，避免反复扫描全数组布尔掩码
    boundaries = np.flatnonzero(np.diff(sorted_lens)) + 1
    starts = np.concatenate(([0], boundaries))
    ends = np.concatenate((boundaries, [n]))

    out_sorted = np.zeros(n, dtype=np.int32)
    for start, end in zip(starts, ends, strict=True):
        seg_len = int(sorted_lens[start])
        if seg_len <= 0:
            continue
        cdf_row = seg_cdfs[seg_len, : seg_len + 1]
        out_sorted[start:end] = np.searchsorted(cdf_row, sorted_u[start:end], side="right").astype(
            np.int32
        )

    out = np.empty(n, dtype=np.int32)
    out[order] = out_sorted
    return out


def _mid_rank_percentile(sim_values: np.ndarray, observed: float) -> float:
    """Mid-rank 经验分位点 [0..100]：同分布随机变量的期望严格等于 50.0。"""
    if sim_values.size == 0:
        return 50.0
    tol = 1e-12
    less = float(np.sum(sim_values < (observed - tol)))
    equal = float(np.sum(np.abs(sim_values - observed) <= tol))
    return ((less + 0.5 * equal) / float(sim_values.size)) * 100.0


def _build_conditional_5star_cdfs(rule: PoolRule) -> np.ndarray:
    """构建 (h, h) 条件 CDF 表：行 p0 表示已垫 p0 抽（0..h-1）时再抽 delta∈[1..h-p0] 出金分布。"""
    h = rule.hard_pity
    pmf_0 = build_pity_pmf(rule)
    cdfs = np.ones((h, h), dtype=np.float64)
    for p0 in range(h):
        tail_pmf = pmf_0[p0:]
        total = float(tail_pmf.sum())
        rem = h - p0
        if total > 0.0:
            row = np.cumsum(tail_pmf / total)
            row[-1] = 1.0
            cdfs[p0, :rem] = row
        else:
            cdfs[p0, :rem] = 1.0
    return cdfs


def _sample_conditional_5star_steps(
    cond_cdfs: np.ndarray,
    pity_starts: np.ndarray,
    h: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """按当前每条路径各自的已垫保底 pity_starts 向量化采样距下次 5★ 的步数 delta ∈ [1..h-p0]。"""
    n = pity_starts.size
    if n == 0:
        return np.empty(0, dtype=np.int32)
    u = rng.random(n)
    # 快速通道：绝大多数情况下全部路径处于 p0 == 0
    if not np.any(pity_starts):
        steps = (np.searchsorted(cond_cdfs[0], u, side="right") + 1).astype(np.int32)
        np.minimum(steps, h, out=steps)
        return steps

    order = np.argsort(pity_starts, kind="mergesort")
    sorted_p0 = pity_starts[order]
    sorted_u = u[order]
    boundaries = np.flatnonzero(np.diff(sorted_p0)) + 1
    starts = np.concatenate(([0], boundaries))
    ends = np.concatenate((boundaries, [n]))

    out_sorted = np.empty(n, dtype=np.int32)
    for start, end in zip(starts, ends, strict=True):
        p0 = int(sorted_p0[start])
        rem = h - p0
        cdf_row = cond_cdfs[p0, :rem]
        sampled = (np.searchsorted(cdf_row, sorted_u[start:end], side="right") + 1).astype(np.int32)
        np.minimum(sampled, rem, out=sampled)
        out_sorted[start:end] = sampled

    out = np.empty(n, dtype=np.int32)
    out[order] = out_sorted
    return out


def _simulate_single_pool(
    rule: PoolRule,
    n_pulls: int,
    simulations: int,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """向量化模拟单池 n_pulls 抽（共 simulations 次），与观测端双计数器状态机 100% 同构。

    返回 `(gold_metric, limited_metric, burst_metric, steady_metric, four_star_counts)`。
    """
    h = rule.hard_pity
    pmf_5 = build_pity_pmf(rule)
    cdf_5 = np.cumsum(pmf_5)
    cdf_5[-1] = 1.0
    seg_cdfs_4 = _build_4star_segment_cdfs(rule)

    has_limited = rule.rate_up_share_5star is not None and rule.rate_up_share_5star > 0.0
    has_5050 = rule.rate_up_share_5star is not None and 0.0 < rule.rate_up_share_5star < 1.0
    non_resetting_up_pity = has_5050 and rule.hard_pity_resets_on == "rate_up_5star"
    share_up = (
        float(rule.rate_up_share_5star)
        if (has_5050 and rule.rate_up_share_5star is not None)
        else 1.0
    )

    pos = np.zeros(simulations, dtype=np.int32)
    gold_cnt = np.zeros(simulations, dtype=np.int32)
    burst_metric = np.zeros(simulations, dtype=np.float64)
    steady_metric = np.zeros(simulations, dtype=np.float64)
    four_star_cnt = np.zeros(simulations, dtype=np.int32)

    up_cnt = np.zeros(simulations, dtype=np.int32) if has_5050 else None
    up_pos = np.zeros(simulations, dtype=np.int32) if has_5050 else None
    guaranteed = np.zeros(simulations, dtype=np.bool_) if has_5050 else None
    up_pity = np.zeros(simulations, dtype=np.int32) if non_resetting_up_pity else None
    cond_cdfs_5 = _build_conditional_5star_cdfs(rule) if non_resetting_up_pity else None

    active = np.arange(simulations, dtype=np.int32)

    while active.size > 0:
        if non_resetting_up_pity and up_pity is not None and cond_cdfs_5 is not None:
            steps = _sample_conditional_5star_steps(cond_cdfs_5, up_pity[active], h, rng)
        else:
            u = rng.random(active.size)
            steps = (np.searchsorted(cdf_5, u, side="right") + 1).astype(np.int32)
            np.minimum(steps, h, out=steps)
        next_pos = pos[active] + steps

        hit_mask = next_pos <= n_pulls
        if np.any(hit_mask):
            hit_idx = active[hit_mask]
            hit_steps = steps[hit_mask]
            pos[hit_idx] = next_pos[hit_mask]
            gold_cnt[hit_idx] += 1
            four_star_cnt[hit_idx] += _sample_4star_counts(seg_cdfs_4, hit_steps - 1, rng)

            if (
                non_resetting_up_pity
                and up_cnt is not None
                and up_pos is not None
                and guaranteed is not None
                and up_pity is not None
            ):
                new_up_pity = up_pity[hit_idx] + hit_steps
                won_up = (
                    guaranteed[hit_idx] | (new_up_pity >= h) | (rng.random(hit_idx.size) < share_up)
                )
                # 与 effective_gold_cost 同构：UP 5★ 按累计大保底 cost，歪常驻按距上金间隔
                eff_costs = np.where(won_up, new_up_pity, hit_steps)
                burst_metric[hit_idx] += _burst_score_for_steps(eff_costs, h)
                steady_metric[hit_idx] += _steady_score_for_steps(eff_costs, h)

                won_idx = hit_idx[won_up]
                lost_mask = ~won_up
                up_cnt[won_idx] += 1
                up_pos[won_idx] = pos[won_idx]
                up_pity[won_idx] = 0
                guaranteed[won_idx] = False
                if np.any(lost_mask):
                    lost_idx = hit_idx[lost_mask]
                    up_pity[lost_idx] = new_up_pity[lost_mask]
                    guaranteed[lost_idx] = True
            else:
                burst_metric[hit_idx] += _burst_score_for_steps(hit_steps, h)
                steady_metric[hit_idx] += _steady_score_for_steps(hit_steps, h)
                if (
                    has_5050
                    and up_cnt is not None
                    and up_pos is not None
                    and guaranteed is not None
                ):
                    won_up = guaranteed[hit_idx] | (rng.random(hit_idx.size) < share_up)
                    won_idx = hit_idx[won_up]
                    up_cnt[won_idx] += 1
                    up_pos[won_idx] = pos[won_idx]
                    guaranteed[hit_idx] = ~won_up

            # 尚未精确跑满 n_pulls 的路径继续下一轮跳跃
            still_going = pos[hit_idx] < n_pulls
            next_active = hit_idx[still_going]
        else:
            next_active = np.empty(0, dtype=np.int32)

        done_mask = ~hit_mask
        if np.any(done_mask):
            done_idx = active[done_mask]
            tail = n_pulls - pos[done_idx]
            four_star_cnt[done_idx] += _sample_4star_counts(seg_cdfs_4, tail, rng)

        active = next_active

    # 精确计算所有路径的尾段抽数（含最后一抽恰为歪常驻 5★ 且 up_pity > 0 的边界情况）
    tails = n_pulls - pos
    if non_resetting_up_pity and up_pity is not None:
        tail_steady = np.minimum(up_pity + tails, h)
    else:
        tail_steady = np.minimum(tails, h)
    steady_metric += _steady_score_for_steps(tail_steady, h)

    gold_metric = gold_cnt.astype(np.float64) + 0.5 * (tails.astype(np.float64) / float(h))

    if not has_limited:
        limited_metric = np.zeros(simulations, dtype=np.float64)
    elif has_5050 and up_cnt is not None and up_pos is not None:
        up_tails = n_pulls - up_pos
        denom_h = float(h if rule.hard_pity_resets_on == "rate_up_5star" else 2 * h)
        limited_metric = up_cnt.astype(np.float64) + 0.5 * np.minimum(
            up_tails.astype(np.float64) / denom_h, 1.0
        )
    else:
        # rate_up_share_5star == 1.0 的不歪/定向大保底限定池，单轮大保底即为 1 个限定 UP 金
        limited_metric = gold_metric.copy()

    return gold_metric, limited_metric, burst_metric, steady_metric, four_star_cnt


def _collect_observed_metrics(
    summary: AccountGachaSummary,
    rules_config: RulesConfig,
) -> tuple[float, float, float, float, int, bool, int]:
    """提取真实账号五维观测统计量（含限定池激活标记与限定 UP 金数量）。"""
    obs_gold_metric = 0.0
    obs_limited_metric = 0.0
    obs_burst_metric = 0.0
    obs_steady_metric = 0.0
    obs_4star = 0
    has_limited_pools = False
    limited_up_total = 0

    for pool_type in ALL_POOL_TYPES:
        ps: PoolStats = summary.pools[pool_type]
        if ps.total_pulls <= 0:
            continue
        rule = rules_config.pools[pool_type]
        h = rule.hard_pity

        tail_any = (
            min(ps.pulls_since_last_5star, h - 1) if ps.pulls_since_last_5star < h else (h - 1)
        )
        obs_gold_metric += float(ps.count_5star) + 0.5 * (float(tail_any) / float(h))
        obs_4star += ps.count_4star

        for ev in ps.gold_events:
            cost = effective_gold_cost(ev, hard_pity_resets_on=rule.hard_pity_resets_on)
            obs_burst_metric += _burst_score_scalar(cost, h)
            obs_steady_metric += _steady_score_scalar(cost, h)

        tail_steady = (
            min(ps.pity_5star_current, h)
            if rule.hard_pity_resets_on == "rate_up_5star"
            else min(ps.pulls_since_last_5star, h)
        )
        obs_steady_metric += _steady_score_scalar(tail_steady, h)

        # 限定效率（方案 A）：仅覆盖 rate_up_share_5star > 0 的有效 UP 限定池
        if rule.rate_up_share_5star is not None and rule.rate_up_share_5star > 0.0:
            has_limited_pools = True
            limited_up_total += ps.rate_up_5star_count
            if 0.0 < rule.rate_up_share_5star < 1.0:
                last_up_idx = max(
                    (ev.pull_index for ev in ps.gold_events if ev.is_rate_up is True),
                    default=0,
                )
                up_tail = max(0, ps.total_pulls - last_up_idx)
                denom_h = float(h if rule.hard_pity_resets_on == "rate_up_5star" else 2 * h)
                obs_limited_metric += float(ps.rate_up_5star_count) + 0.5 * min(
                    float(up_tail) / denom_h, 1.0
                )
            else:
                tail_up = (
                    min(ps.pity_5star_current, h - 1) if ps.pity_5star_current < h else (h - 1)
                )
                obs_limited_metric += float(ps.rate_up_5star_count) + 0.5 * (
                    float(tail_up) / float(h)
                )

    return (
        obs_gold_metric,
        obs_limited_metric,
        obs_burst_metric,
        obs_steady_metric,
        obs_4star,
        has_limited_pools,
        limited_up_total,
    )


def _build_insights(
    summary: AccountGachaSummary,
    rules_config: RulesConfig,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """从各池实际记录提炼高光时刻与扎心时刻摘要。"""
    highlights: list[str] = []
    lowlights: list[str] = []

    all_events: list[tuple[PoolStats, int, str, int]] = []
    for pool_type in ALL_POOL_TYPES:
        ps = summary.pools[pool_type]
        if ps.total_pulls <= 0:
            continue
        h = rules_config.pools[pool_type].hard_pity
        resets_on = rules_config.pools[pool_type].hard_pity_resets_on
        for ev in ps.gold_events:
            cost = effective_gold_cost(ev, hard_pity_resets_on=resets_on)
            all_events.append((ps, cost, ev.item_name, h))
        pity_tail = (
            ps.pity_5star_current if resets_on == "rate_up_5star" else ps.pulls_since_last_5star
        )
        if pity_tail >= int(np.ceil(0.85 * h)):
            lowlights.append(
                f"「{ps.display_name}」已累计垫 {pity_tail}/{h} 抽未出目标五星，逼近硬保底。"
            )

    if all_events:
        best_ps, best_pulls, best_name, best_h = min(all_events, key=lambda x: x[1])
        if best_pulls <= max(15, int(0.35 * best_h)):
            highlights.append(
                f"欧气爆发：「{best_ps.display_name}」仅用 {best_pulls} 抽拿下五星「{best_name}」！"
            )
        worst_ps, worst_pulls, worst_name, worst_h = max(all_events, key=lambda x: x[1])
        if worst_pulls >= int(0.85 * worst_h):
            lowlights.append(
                f"深度吃保底：「{worst_ps.display_name}」耗时 {worst_pulls}/{worst_h} 抽"
                f"才迎来「{worst_name}」。"
            )

    if not highlights and summary.total_5star > 0:
        highlights.append(f"累计已收获 {summary.total_5star} 份五星破幕记录。")
    if not lowlights and summary.total_pulls > 0:
        lowlights.append("暂无极端吃满保底记录，整体抽卡节奏平稳。")

    return tuple(highlights[:3]), tuple(lowlights[:3])


def evaluate_luck(
    *,
    account_id: int,
    records: Sequence[GachaRecord | GachaRecordInput],
    rules_config: RulesConfig,
    rules_hash: str,
    simulations: int = DEFAULT_SIMULATIONS,
) -> LuckReport:
    """运行确定性固定种子蒙特卡洛欧非评估（P1-GC-03 / P1-GC-04）。"""
    if simulations < 200 or simulations > 500_000:
        raise ValueError("simulations 必须在 200..500000 之间。")

    summary = compute_all_pools_stats(records, rules_config)
    total_pulls = summary.total_pulls
    seed_used = derive_luck_seed(
        account_id=account_id,
        total_pulls=total_pulls,
        rules_hash=rules_hash,
        algorithm_version=LUCK_ALGORITHM_VERSION,
    )

    if total_pulls == 0:
        empty_dims = {
            "u_gold": DimensionScore("u_gold", "出金效率", None, 0.0, False, "暂无抽卡记录"),
            "u_limited": DimensionScore("u_limited", "限定效率", None, 0.0, False, "暂无抽卡记录"),
            "u_pity": DimensionScore("u_pity", "提前爆发", None, 0.0, False, "暂无抽卡记录"),
            "u_steady": DimensionScore("u_steady", "抗非稳健", None, 0.0, False, "暂无抽卡记录"),
            "u_4star": DimensionScore("u_4star", "紫光手气", None, 0.0, False, "暂无抽卡记录"),
        }
        grade, title = score_to_grade_and_title(50.0)
        return LuckReport(
            account_id=account_id,
            total_pulls=0,
            simulations=simulations,
            seed_used=seed_used,
            rules_hash=rules_hash,
            algorithm_version=LUCK_ALGORITHM_VERSION,
            raw_composite_score=50.0,
            composite_score=50.0,
            grade=grade,
            title=title,
            dimensions=empty_dims,
            up_dimension_redistributed=True,
            is_small_sample=True,
            sample_notice=SMALL_SAMPLE_LABEL,
            disclaimer=LUCK_DISCLAIMER,
            highlights=(),
            lowlights=("尚无破幕记录，请先导入或补录数据。",),
        )

    rng = np.random.Generator(np.random.PCG64(seed_used))

    sim_gold_total = np.zeros(simulations, dtype=np.float64)
    sim_limited_total = np.zeros(simulations, dtype=np.float64)
    sim_burst_total = np.zeros(simulations, dtype=np.float64)
    sim_steady_total = np.zeros(simulations, dtype=np.float64)
    sim_4star_total = np.zeros(simulations, dtype=np.int32)

    for pool_type in ALL_POOL_TYPES:
        ps = summary.pools[pool_type]
        if ps.total_pulls <= 0:
            continue
        rule = rules_config.pools[pool_type]
        g_sim, l_sim, b_sim, s_sim, f4_sim = _simulate_single_pool(
            rule, ps.total_pulls, simulations, rng
        )
        sim_gold_total += g_sim
        sim_limited_total += l_sim
        sim_burst_total += b_sim
        sim_steady_total += s_sim
        sim_4star_total += f4_sim

    (
        obs_gold,
        obs_limited,
        obs_burst,
        obs_steady,
        obs_4star,
        has_limited_pools,
        limited_up_total,
    ) = _collect_observed_metrics(summary, rules_config)

    u_gold = _mid_rank_percentile(sim_gold_total, obs_gold)
    u_pity = _mid_rank_percentile(sim_burst_total, obs_burst)
    u_steady = _mid_rank_percentile(sim_steady_total, obs_steady)
    u_4star = _mid_rank_percentile(sim_4star_total.astype(np.float64), float(obs_4star))

    # 限定效率 U_limited：存在限定池抽卡时激活，纯新手/常驻账号自动按比例重分配权重
    if has_limited_pools:
        u_limited: float | None = _mid_rank_percentile(sim_limited_total, obs_limited)
        limited_active = True
        up_redistributed = False
        weights = dict(BASE_WEIGHTS)
        limited_note = f"限定池已出 {limited_up_total} 个限定 UP 五星（按真实大保底口径评估）"
    else:
        u_limited = None
        limited_active = False
        up_redistributed = True
        remaining_base = (
            BASE_WEIGHTS["u_gold"]
            + BASE_WEIGHTS["u_pity"]
            + BASE_WEIGHTS["u_steady"]
            + BASE_WEIGHTS["u_4star"]
        )
        weights = {
            "u_gold": BASE_WEIGHTS["u_gold"] / remaining_base,
            "u_limited": 0.0,
            "u_pity": BASE_WEIGHTS["u_pity"] / remaining_base,
            "u_steady": BASE_WEIGHTS["u_steady"] / remaining_base,
            "u_4star": BASE_WEIGHTS["u_4star"] / remaining_base,
        }
        limited_note = "暂无限定池抽卡记录，24% 权重已按比例重分配至其余四维"

    raw_score = (
        weights["u_gold"] * u_gold
        + (weights["u_limited"] * u_limited if u_limited is not None else 0.0)
        + weights["u_pity"] * u_pity
        + weights["u_steady"] * u_steady
        + weights["u_4star"] * u_4star
    )

    # 小样本贝叶斯收缩至 50.0（先验 N0 = 60）
    shrink_factor = float(total_pulls) / float(total_pulls + PRIOR_PULLS_N0)
    composite_score = round(shrink_factor * raw_score + (1.0 - shrink_factor) * 50.0, 2)
    raw_score_rounded = round(raw_score, 2)
    grade, title = score_to_grade_and_title(composite_score)

    is_small_sample = total_pulls < SMALL_SAMPLE_THRESHOLD
    sample_notice = SMALL_SAMPLE_LABEL if is_small_sample else None
    highlights, lowlights = _build_insights(summary, rules_config)

    dimensions = {
        "u_gold": DimensionScore(
            key="u_gold",
            label="出金效率",
            score=round(u_gold, 2),
            weight=round(weights["u_gold"], 4),
            active=True,
            note=f"全五池累计 {summary.total_5star} 金（含尾段已垫抽数）",
        ),
        "u_limited": DimensionScore(
            key="u_limited",
            label="限定效率",
            score=None if u_limited is None else round(u_limited, 2),
            weight=round(weights["u_limited"], 4),
            active=limited_active,
            note=limited_note,
        ),
        "u_pity": DimensionScore(
            key="u_pity",
            label="提前爆发",
            score=round(u_pity, 2),
            weight=round(weights["u_pity"], 4),
            active=True,
            note="衡量 60% 硬保底前提前出金的爆发惊喜",
        ),
        "u_steady": DimensionScore(
            key="u_steady",
            label="抗非稳健",
            score=round(u_steady, 2),
            weight=round(weights["u_steady"], 4),
            active=True,
            note="衡量避开高水位深坑与吃满硬保底的稳健度",
        ),
        "u_4star": DimensionScore(
            key="u_4star",
            label="紫光手气",
            score=round(u_4star, 2),
            weight=round(weights["u_4star"], 4),
            active=True,
            note=f"累计收获 {summary.total_4star} 份四星记录",
        ),
    }

    return LuckReport(
        account_id=account_id,
        total_pulls=total_pulls,
        simulations=simulations,
        seed_used=seed_used,
        rules_hash=rules_hash,
        algorithm_version=LUCK_ALGORITHM_VERSION,
        raw_composite_score=raw_score_rounded,
        composite_score=composite_score,
        grade=grade,
        title=title,
        dimensions=dimensions,
        up_dimension_redistributed=up_redistributed,
        is_small_sample=is_small_sample,
        sample_notice=sample_notice,
        disclaimer=LUCK_DISCLAIMER,
        highlights=highlights,
        lowlights=lowlights,
    )


def simulate_synthetic_account_pulls(
    rule: PoolRule,
    pool_type: PoolType,
    n_pulls: int,
    rng: np.random.Generator,
) -> list[GachaRecordInput]:
    """严格按单池概率与保底规则逐抽生成一名虚拟玩家的完整破幕序列（供校准与分布测试用）。"""
    records: list[GachaRecordInput] = []
    pity_5 = 0
    pity_4 = 0
    guaranteed_up = False
    has_5050 = rule.rate_up_share_5star is not None and 0.0 < rule.rate_up_share_5star < 1.0
    non_5_sum = rule.base_rate_4star + rule.base_rate_3star
    p4_cond = (rule.base_rate_4star / non_5_sum) if non_5_sum > 0 else 0.0

    for idx in range(n_pulls):
        pity_5 += 1
        pity_4 += 1

        if pity_5 >= rule.hard_pity:
            p5 = 1.0
        elif rule.soft_pity_start is not None and pity_5 >= rule.soft_pity_start:
            p5 = min(
                1.0,
                rule.base_rate_5star + (pity_5 - rule.soft_pity_start + 1) * rule.soft_pity_step,
            )
        else:
            p5 = rule.base_rate_5star

        u = float(rng.random())
        is_rate_up: bool | None = None
        if u < p5:
            rarity = 5
            pity_4 = 0
            if rule.rate_up_share_5star is None:
                is_rate_up = None
                pity_5 = 0
            elif rule.rate_up_share_5star >= 1.0:
                is_rate_up = True
                pity_5 = 0
            elif rule.rate_up_share_5star <= 0.0:
                is_rate_up = False
                pity_5 = 0
            else:
                hit_hard_pity_up = (
                    rule.hard_pity_resets_on == "rate_up_5star" and pity_5 >= rule.hard_pity
                )
                if (
                    guaranteed_up
                    or hit_hard_pity_up
                    or float(rng.random()) < float(rule.rate_up_share_5star)
                ):
                    is_rate_up = True
                    guaranteed_up = False
                    pity_5 = 0
                else:
                    is_rate_up = False
                    guaranteed_up = True
                    if rule.hard_pity_resets_on == "any_5star":
                        pity_5 = 0
        else:
            p4 = 1.0 if pity_4 >= rule.pity_4star else p4_cond
            if float(rng.random()) < p4:
                rarity = 4
                pity_4 = 0
                is_rate_up = False if has_5050 else None
            else:
                rarity = 3
                is_rate_up = False if has_5050 else None

        records.append(
            GachaRecordInput(
                remote_id=str(idx + 1),
                pool_type=pool_type,
                item_name=f"Synthetic_{rarity}star_{idx}",
                item_type="character" if rarity >= 4 else "motive",
                rarity=rarity,  # type: ignore[arg-type]
                is_rate_up=is_rate_up,
                pulled_at="2026-12-14T08:00:00Z",
                source_order=idx + 1,
                seq_in_batch=idx,
                source="demo",
            )
        )

    return records
