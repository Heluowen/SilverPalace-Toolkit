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

LUCK_ALGORITHM_VERSION: Final[str] = "1.0.0"
DEFAULT_SIMULATIONS: Final[int] = 20_000
PRIOR_PULLS_N0: Final[int] = 60
SMALL_SAMPLE_THRESHOLD: Final[int] = 50

# 调优后基础四维权重（PLAN.md v2.1：降低均抽与避保底共线性重复计分）
BASE_WEIGHTS: Final[dict[str, float]] = {
    "u_gold": 0.50,
    "u_up": 0.30,
    "u_pity": 0.10,
    "u_4star": 0.10,
}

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
    """计算每次 5★ 出金的提前爆发 / 避硬顶得分（向量化）。

    - <= 0.3 * H：提前爆发惊喜（+1.0）
    - >= 0.9 * H：逼近/吃满硬保底惩罚（-1.0）
    - 中间区间：线性平滑映射至 (+1.0 -> -1.0)
    """
    low = 0.3 * hard_pity
    high = 0.9 * hard_pity
    if high <= low:
        return np.zeros(steps.shape, dtype=np.float64)
    ratio = (steps.astype(np.float64) - low) / (high - low)
    return np.clip(1.0 - 2.0 * ratio, -1.0, 1.0)


def _burst_score_scalar(steps: int, hard_pity: int) -> float:
    clamped = min(max(1, steps), hard_pity)
    low = 0.3 * hard_pity
    high = 0.9 * hard_pity
    if high <= low:
        return 0.0
    ratio = (clamped - low) / (high - low)
    return float(max(-1.0, min(1.0, 1.0 - 2.0 * ratio)))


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


def _simulate_single_pool(
    rule: PoolRule,
    n_pulls: int,
    simulations: int,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """向量化模拟单池 n_pulls 抽（共 simulations 次）。

    返回 `(gold_efficiency_metric, burst_pity_metric, four_star_counts)`。
    """
    h = rule.hard_pity
    pmf_5 = build_pity_pmf(rule)
    cdf_5 = np.cumsum(pmf_5)
    cdf_5[-1] = 1.0
    seg_cdfs_4 = _build_4star_segment_cdfs(rule)

    pos = np.zeros(simulations, dtype=np.int32)
    gold_cnt = np.zeros(simulations, dtype=np.int32)
    burst_metric = np.zeros(simulations, dtype=np.float64)
    four_star_cnt = np.zeros(simulations, dtype=np.int32)

    active = np.arange(simulations, dtype=np.int32)
    tail_penalty_threshold = int(np.ceil(0.9 * h))

    while active.size > 0:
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
            burst_metric[hit_idx] += _burst_score_for_steps(hit_steps, h)
            four_star_cnt[hit_idx] += _sample_4star_counts(seg_cdfs_4, hit_steps - 1, rng)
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
            heavy_tail = tail >= tail_penalty_threshold
            if np.any(heavy_tail):
                burst_metric[done_idx[heavy_tail]] -= 1.0

        active = next_active

    # 精确计算所有路径的尾段抽数（恰好在最后一抽出金时 tail == 0）
    tails = n_pulls - pos
    gold_metric = gold_cnt.astype(np.float64) + 0.5 * (tails.astype(np.float64) / float(h))
    return gold_metric, burst_metric, four_star_cnt


def _collect_observed_metrics(
    summary: AccountGachaSummary,
    rules_config: RulesConfig,
) -> tuple[float, float, int, list[tuple[float, bool]]]:
    """提取真实账号的观测统计量：含尾段已垫抽数与小保底歪/不歪独立判定列表。"""
    obs_gold_metric = 0.0
    obs_burst_metric = 0.0
    obs_4star = 0
    fifty_fifty_trials: list[tuple[float, bool]] = []

    for pool_type in ALL_POOL_TYPES:
        ps: PoolStats = summary.pools[pool_type]
        if ps.total_pulls <= 0:
            continue
        rule = rules_config.pools[pool_type]
        h = rule.hard_pity

        tail = min(ps.pulls_since_last_5star, h - 1) if ps.pulls_since_last_5star < h else (h - 1)
        obs_gold_metric += float(ps.count_5star) + 0.5 * (float(tail) / float(h))
        obs_4star += ps.count_4star

        for ev in ps.gold_events:
            obs_burst_metric += _burst_score_scalar(ev.pulls_used, h)
        if ps.pulls_since_last_5star >= int(np.ceil(0.9 * h)):
            obs_burst_metric -= 1.0

        # 仅在 0 < rate_up_share_5star < 1 且非大保底的 5★ 判定中收集 U_up 有效样本
        if rule.rate_up_share_5star is not None and 0.0 < rule.rate_up_share_5star < 1.0:
            share = float(rule.rate_up_share_5star)
            for ev in ps.gold_events:
                if ev.was_guaranteed_up:
                    continue
                if ev.is_rate_up is True:
                    fifty_fifty_trials.append((share, True))
                elif ev.is_rate_up is False:
                    fifty_fifty_trials.append((share, False))

    return obs_gold_metric, obs_burst_metric, obs_4star, fifty_fifty_trials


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
            "u_up": DimensionScore("u_up", "定向命中", None, 0.0, False, "暂无抽卡记录"),
            "u_pity": DimensionScore("u_pity", "提前爆发", None, 0.0, False, "暂无抽卡记录"),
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
    sim_burst_total = np.zeros(simulations, dtype=np.float64)
    sim_4star_total = np.zeros(simulations, dtype=np.int32)

    for pool_type in ALL_POOL_TYPES:
        ps = summary.pools[pool_type]
        if ps.total_pulls <= 0:
            continue
        rule = rules_config.pools[pool_type]
        g_sim, b_sim, f4_sim = _simulate_single_pool(rule, ps.total_pulls, simulations, rng)
        sim_gold_total += g_sim
        sim_burst_total += b_sim
        sim_4star_total += f4_sim

    obs_gold, obs_burst, obs_4star, fifty_fifty_trials = _collect_observed_metrics(
        summary, rules_config
    )

    u_gold = _mid_rank_percentile(sim_gold_total, obs_gold)
    u_pity = _mid_rank_percentile(sim_burst_total, obs_burst)
    u_4star = _mid_rank_percentile(sim_4star_total.astype(np.float64), float(obs_4star))

    # 定向命中 U_up：当不存在有效 0 < share < 1 小保底样本时触发退化权重重分配（P1-GC-03）
    if fifty_fifty_trials:
        sim_up_hits = np.zeros(simulations, dtype=np.int32)
        obs_up_hits = 0
        for share, won in fifty_fifty_trials:
            sim_up_hits += (rng.random(simulations) < share).astype(np.int32)
            if won:
                obs_up_hits += 1
        u_up: float | None = _mid_rank_percentile(
            sim_up_hits.astype(np.float64), float(obs_up_hits)
        )
        up_active = True
        up_redistributed = False
        weights = dict(BASE_WEIGHTS)
        up_note = f"小保底命中 {obs_up_hits}/{len(fifty_fifty_trials)} 次"
    else:
        u_up = None
        up_active = False
        up_redistributed = True
        remaining_base = BASE_WEIGHTS["u_gold"] + BASE_WEIGHTS["u_pity"] + BASE_WEIGHTS["u_4star"]
        weights = {
            "u_gold": BASE_WEIGHTS["u_gold"] / remaining_base,
            "u_up": 0.0,
            "u_pity": BASE_WEIGHTS["u_pity"] / remaining_base,
            "u_4star": BASE_WEIGHTS["u_4star"] / remaining_base,
        }
        up_note = "当前池规则不歪或无小保底样本，30% 权重已按比例重分配至其余维度"

    raw_score = (
        weights["u_gold"] * u_gold
        + (weights["u_up"] * u_up if u_up is not None else 0.0)
        + weights["u_pity"] * u_pity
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
            note=f"已出 {summary.total_5star} 金（含尾段已垫抽数）",
        ),
        "u_up": DimensionScore(
            key="u_up",
            label="定向命中",
            score=None if u_up is None else round(u_up, 2),
            weight=round(weights["u_up"], 4),
            active=up_active,
            note=up_note,
        ),
        "u_pity": DimensionScore(
            key="u_pity",
            label="提前爆发",
            score=round(u_pity, 2),
            weight=round(weights["u_pity"], 4),
            active=True,
            note="侧重早出惊喜与避开吃满硬保底",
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
                if guaranteed_up or float(rng.random()) < float(rule.rate_up_share_5star):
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
