"""Gate 2 抽卡统计与欧非模型测试：五池保底边界、规则解耦、规划器、固定种子与分布校准。"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from silver_palace.config_loader import RulesConfig, compute_config_content_hash, load_config_bundle
from silver_palace.gacha.luck_engine import (
    LUCK_ALGORITHM_VERSION,
    LUCK_DISCLAIMER,
    SMALL_SAMPLE_LABEL,
    evaluate_luck,
    simulate_synthetic_account_pulls,
)
from silver_palace.gacha.stats import (
    INCOMPLETE_HISTORY_NOTE,
    compute_all_pools_stats,
    compute_pool_stats,
    effective_gold_cost,
    plan_pulls,
)
from silver_palace.models.schema import GachaRecordInput, PoolType
from silver_palace.paths import AppPaths


def _repo_bundle() -> tuple[AppPaths, Any]:
    paths = AppPaths.create(project_root=Path(__file__).resolve().parents[1])
    return paths, load_config_bundle(paths)


def _custom_rules(overrides: dict[str, dict[str, Any]]) -> tuple[RulesConfig, str]:
    repo_root = Path(__file__).resolve().parents[1]
    raw: dict[str, Any] = json.loads((repo_root / "configs" / "rules.json").read_text("utf-8"))
    for pool_name, patch in overrides.items():
        raw["pools"][pool_name].update(patch)
    rules_hash = compute_config_content_hash(raw)
    raw["content_hash"] = rules_hash
    return RulesConfig.model_validate(raw), rules_hash


def _seq_pulls(
    pool_type: PoolType,
    rarities: Sequence[tuple[int, bool | None, str | None]],
) -> list[GachaRecordInput]:
    """根据 `(rarity, is_rate_up, banner_id)` 列表构造严格有序抽卡序列。"""
    out: list[GachaRecordInput] = []
    for idx, (rarity, is_up, banner_id) in enumerate(rarities, start=1):
        out.append(
            GachaRecordInput(
                remote_id=str(idx),
                pool_type=pool_type,
                banner_id=banner_id,
                item_id=f"item_{rarity}_{idx}",
                item_name=f"物品_{rarity}_{idx}",
                item_type="character" if rarity >= 4 else "motive",
                rarity=rarity,  # type: ignore[arg-type]
                is_rate_up=is_up,
                pulled_at="2026-12-14T08:00:00Z",
                source_order=idx,
                seq_in_batch=idx - 1,
            )
        )
    return out


# ---------------------------------------------------------------------------
# 1. 五卡池状态机：50/80/100 边界、歪常驻、UP 重置、跨期继承、新手池与断层提示
# ---------------------------------------------------------------------------


def test_five_pool_state_machine_boundaries_and_carryover() -> None:
    _, bundle = _repo_bundle()

    # 1. debut_drama（首演新手池）：50 抽硬保底、max_pulls=50 且不继承
    debut_seq = _seq_pulls(
        "debut_drama",
        [(3, None, "b_debut")] * 49 + [(5, None, "b_debut")],
    )
    debut_stats = compute_pool_stats("debut_drama", debut_seq, bundle.rules)
    assert debut_stats.total_pulls == 50
    assert debut_stats.hard_pity == 50
    assert debut_stats.max_pulls == 50
    assert debut_stats.remaining_max_pulls == 0
    assert debut_stats.is_exhausted is True
    assert debut_stats.hard_pity_carries_over is False
    assert debut_stats.gold_events[0].pulls_used == 50
    assert debut_stats.gold_events[0].was_hard_pity is True
    assert debut_stats.pity_5star_current == 0

    # 2. standard_drama（基础剧目）：80 抽硬保底，任意五星重置
    std_seq = _seq_pulls(
        "standard_drama",
        [(3, None, "b_std")] * 79 + [(5, None, "b_std")] + [(4, None, "b_std")] * 5,
    )
    std_stats = compute_pool_stats("standard_drama", std_seq, bundle.rules)
    assert std_stats.gold_events[0].pulls_used == 80
    assert std_stats.pity_5star_current == 5
    assert std_stats.pity_4star_current == 0

    # 3. limited_drama（限时剧目 100 抽）：跨期继承（第 1 期垫 60 抽 + 第 2 期第 40 抽吃满百抽）
    lim_seq = _seq_pulls(
        "limited_drama",
        [(3, False, "banner_01")] * 60
        + [(3, False, "banner_02")] * 39
        + [(5, True, "banner_02")]
        + [(3, False, "banner_02")] * 12,
    )
    lim_stats = compute_pool_stats("limited_drama", lim_seq, bundle.rules)
    assert lim_stats.gold_events[0].pulls_used == 100
    assert lim_stats.gold_events[0].banner_id == "banner_02"
    assert lim_stats.gold_events[0].was_hard_pity is True
    assert lim_stats.pity_5star_current == 12
    assert lim_stats.history_incomplete is False


def test_rules_decoupling_5050_off_banner_and_history_gap_warning() -> None:
    """P1-GC-01 & P1-GC-02：统计引擎完全由 rules.json 驱动，支持 50/50 歪常驻与历史断层提示。"""
    rules_5050, _ = _custom_rules(
        {
            "limited_drama": {
                "hard_pity": 70,
                "hard_pity_resets_on": "any_5star",
                "rate_up_share_5star": 0.5,
            }
        }
    )

    # 第 25 抽歪常驻 -> 触发 guaranteed_up_next；再 30 抽出 UP -> 重置大保底并记录 was_guaranteed_up
    seq = _seq_pulls(
        "limited_drama",
        [(3, False, "b1")] * 24
        + [(5, False, "b1")]
        + [(3, False, "b1")] * 29
        + [(5, True, "b2")]
        + [(3, False, "b2")] * 10,
    )
    stats = compute_pool_stats("limited_drama", seq, rules_5050)
    assert stats.hard_pity == 70
    assert stats.off_banner_5star_count == 1
    assert stats.rate_up_5star_count == 1
    assert stats.gold_events[0].pulls_used == 25
    assert stats.gold_events[0].is_rate_up is False
    assert stats.gold_events[1].pulls_used == 30
    assert stats.gold_events[1].was_guaranteed_up is True
    assert stats.guaranteed_up_next is False
    assert stats.pity_5star_current == 10

    # 歪常驻后尚未出大保底时，guaranteed_up_next 必须为 True
    stats_mid = compute_pool_stats("limited_drama", seq[:25], rules_5050)
    assert stats_mid.guaranteed_up_next is True

    # 显式标记历史断层或超硬保底间隔 -> 明确提示「基于已知记录计数」
    stats_gap = compute_pool_stats(
        "limited_drama",
        seq[:10],
        rules_5050,
        has_history_gap=True,
    )
    assert stats_gap.history_incomplete is True
    assert any(INCOMPLETE_HISTORY_NOTE in n for n in stats_gap.notes)

    summary = compute_all_pools_stats(seq, rules_5050, incomplete_pools=["limited_drama"])
    assert summary.has_incomplete_history is True
    assert summary.total_pulls == len(seq)


def test_offline_pull_planner_worst_case_dp_probability_and_soft_pity() -> None:
    """验证离线反应釜晶体规划器的最坏保底缺口、大保底与精确 DP 概率单调性。"""
    _, bundle = _repo_bundle()

    # 1. 不歪百抽池：已垫 40 抽，已有 60 抽晶体（21,600） -> 刚好满足最坏 60 抽，概率严格 1.0
    per_pull = bundle.rules.currency.per_pull
    assert per_pull == 360
    plan_exact = plan_pulls(
        "limited_drama",
        bundle.rules,
        current_currency=60 * per_pull,
        tickets=0,
        current_pity=40,
        target_copies=1,
    )
    assert plan_exact.total_available_pulls == 60
    assert plan_exact.worst_case_pulls_needed == 60
    assert plan_exact.pulls_shortfall_worst_case == 0
    assert plan_exact.currency_shortfall_worst_case == 0
    assert plan_exact.hit_probability == 1.0

    # 2. 抽数不足时缺口精确且概率随抽数严格单调递增
    plan_20 = plan_pulls("limited_drama", bundle.rules, tickets=20, current_pity=0)
    plan_50 = plan_pulls("limited_drama", bundle.rules, tickets=50, current_pity=0)
    assert plan_20.pulls_shortfall_worst_case == 80
    assert plan_20.currency_shortfall_worst_case == 80 * per_pull
    assert 0.0 < plan_20.hit_probability < plan_50.hit_probability < 1.0

    # 3. 经典 50/50 大小保底池（any_5star 重置 + share=0.5，最坏 200 抽）+ 软保底对比平直概率
    rules_flat, _ = _custom_rules(
        {
            "limited_drama": {
                "hard_pity": 100,
                "hard_pity_resets_on": "any_5star",
                "soft_pity_start": None,
                "soft_pity_step": 0.0,
                "rate_up_share_5star": 0.5,
            }
        }
    )
    rules_soft, _ = _custom_rules(
        {
            "limited_drama": {
                "hard_pity": 100,
                "hard_pity_resets_on": "any_5star",
                "soft_pity_start": 70,
                "soft_pity_step": 0.04,
                "rate_up_share_5star": 0.5,
            }
        }
    )
    p_flat = plan_pulls("limited_drama", rules_flat, tickets=85, current_pity=0)
    p_soft = plan_pulls("limited_drama", rules_soft, tickets=85, current_pity=0)
    assert p_flat.worst_case_pulls_needed == 200
    assert p_soft.hit_probability > p_flat.hit_probability

    # 已在大保底时最坏所需抽数减半为 100
    p_guar = plan_pulls(
        "limited_drama", rules_flat, tickets=100, current_pity=0, guaranteed_up_next=True
    )
    assert p_guar.worst_case_pulls_needed == 100
    assert p_guar.hit_probability == 1.0

    # 4. 定向保底不因歪常驻重置（hard_pity_resets_on == "rate_up_5star" + share=0.5）：
    #    100 抽必出 UP（最坏 100 抽，而非 200 抽），且 100 抽时精确 DP 概率 == 1.0
    rules_non_reset, _ = _custom_rules(
        {
            "limited_drama": {
                "hard_pity": 100,
                "hard_pity_resets_on": "rate_up_5star",
                "rate_up_share_5star": 0.5,
            }
        }
    )
    p_nr_100 = plan_pulls("limited_drama", rules_non_reset, tickets=100, current_pity=0)
    assert p_nr_100.worst_case_pulls_needed == 100
    assert p_nr_100.hit_probability == 1.0
    assert 0.0 < p_nr_100.expected_pulls_needed < 100.0


# ---------------------------------------------------------------------------
# 2. 确定性固定种子蒙特卡洛欧非引擎（P1-GC-03 / P1-GC-04）
# ---------------------------------------------------------------------------


def test_luck_engine_deterministic_seed_and_snapshot_metadata() -> None:
    _, bundle = _repo_bundle()
    seq = _seq_pulls(
        "limited_drama",
        [(3, False, "b1")] * 20
        + [(5, True, "b1")]
        + [(4, False, "b1")] * 4
        + [(3, False, "b1")] * 35,
    )

    rep1 = evaluate_luck(
        account_id=101,
        records=seq,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=5_000,
    )
    rep2 = evaluate_luck(
        account_id=101,
        records=seq,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=5_000,
    )

    # 同数据同规则重复刷新 100% 比特级一致
    assert rep1 == rep2
    assert rep1.simulations == 5_000
    assert rep1.rules_hash == bundle.rules_hash
    assert rep1.algorithm_version == LUCK_ALGORITHM_VERSION
    assert rep1.seed_used > 0
    assert rep1.disclaimer == LUCK_DISCLAIMER

    snap = rep1.to_snapshot()
    assert snap.seed_used == rep1.seed_used
    assert snap.rules_hash == bundle.rules_hash
    assert snap.algorithm_version == LUCK_ALGORITHM_VERSION


def test_luck_engine_tail_pity_99_pulls_no_gold_and_small_sample_notice() -> None:
    """P1-GC-03：99 抽未出金尾段必须纳入模拟，消除幸存者偏差，得分合理偏低。"""
    _, bundle = _repo_bundle()

    # 99 抽 0 金（仅有正常四星保底）
    unlucky_99 = _seq_pulls(
        "limited_drama",
        [(4 if i % 10 == 0 else 3, False, "b1") for i in range(1, 100)],
    )
    rep_99_zero = evaluate_luck(
        account_id=201,
        records=unlucky_99,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=5_000,
    )

    # 同样 99 抽，第 15 抽与第 40 抽出了 2 金且保持正常四星产出频率（欧皇）
    lucky_99_two = _seq_pulls(
        "limited_drama",
        [
            (
                5 if i in (15, 40) else (4 if i % 7 == 0 else 3),
                True if i in (15, 40) else False,
                "b1",
            )
            for i in range(1, 100)
        ],
    )
    rep_99_two = evaluate_luck(
        account_id=201,
        records=lucky_99_two,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=5_000,
    )

    # 99 抽 0 金得分显著偏低（出金维度 < 25 分，原始综合分 < 30，平滑后综合分远低于 50）
    assert rep_99_zero.dimensions["u_gold"].score is not None
    assert rep_99_zero.dimensions["u_gold"].score < 25.0
    assert rep_99_zero.raw_composite_score < 30.0
    assert rep_99_zero.composite_score < 38.0
    assert rep_99_two.composite_score > 65.0
    assert rep_99_two.composite_score > rep_99_zero.composite_score + 35.0

    # 小样本 (< 50 抽) 展示「样本不足（仅供参考）」
    small_seq = unlucky_99[:20]
    rep_small = evaluate_luck(
        account_id=202,
        records=small_seq,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=2_000,
    )
    assert rep_small.is_small_sample is True
    assert rep_small.sample_notice == SMALL_SAMPLE_LABEL


def test_luck_engine_weight_redistribution_for_guaranteed_and_standard_pools() -> None:
    """五维欧气权重校验：限定池激活五维、纯常驻池自动重分配限定效率、50/50 仍精准区分胜负。"""
    _, bundle = _repo_bundle()

    # 1. 白银之城限定池（限时剧目）-> 五维全部激活（0.30 / 0.24 / 0.16 / 0.18 / 0.12）
    seq_limited = _seq_pulls(
        "limited_drama",
        [(3, False, "b1")] * 30 + [(5, True, "b1")] + [(3, False, "b1")] * 29,
    )
    rep_limited = evaluate_luck(
        account_id=301,
        records=seq_limited,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=2_000,
    )
    assert rep_limited.up_dimension_redistributed is False
    assert set(rep_limited.dimensions) == {"u_gold", "u_limited", "u_pity", "u_steady", "u_4star"}
    assert rep_limited.dimensions["u_limited"].active is True
    assert rep_limited.dimensions["u_limited"].score is not None
    assert rep_limited.dimensions["u_limited"].weight == pytest.approx(0.24, abs=1e-4)
    assert rep_limited.dimensions["u_steady"].active is True
    assert rep_limited.dimensions["u_steady"].score is not None
    assert rep_limited.dimensions["u_steady"].weight == pytest.approx(0.18, abs=1e-4)

    # 2. 纯常驻池账号（无限定池记录）-> u_limited 优雅重分配给其余四维，u_steady 保持激活
    seq_std = _seq_pulls("standard_drama", [(3, None, "b_s")] * 40 + [(5, None, "b_s")])
    rep_std = evaluate_luck(
        account_id=302,
        records=seq_std,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=2_000,
    )
    assert rep_std.up_dimension_redistributed is True
    assert rep_std.dimensions["u_limited"].active is False
    assert rep_std.dimensions["u_limited"].score is None
    assert rep_std.dimensions["u_limited"].weight == 0.0
    assert rep_std.dimensions["u_gold"].weight == pytest.approx(30 / 76, abs=1e-3)
    assert rep_std.dimensions["u_pity"].weight == pytest.approx(16 / 76, abs=1e-3)
    assert rep_std.dimensions["u_steady"].weight == pytest.approx(18 / 76, abs=1e-3)
    assert rep_std.dimensions["u_4star"].weight == pytest.approx(12 / 76, abs=1e-3)

    # 3. 提前爆发（u_pity）与抗非稳健（u_steady）正交互补性验证：
    #    稳健型（50 + 50）抗非稳健远高于过山车型（8 + 98），而过山车型提前爆发远高于稳健型
    seq_steady = _seq_pulls(
        "limited_drama",
        [(3, False, "b1")] * 49
        + [(5, True, "b1")]
        + [(3, False, "b1")] * 49
        + [(5, True, "b1")]
        + [(3, False, "b1")] * 6,
    )
    seq_coaster = _seq_pulls(
        "limited_drama",
        [(3, False, "b1")] * 7 + [(5, True, "b1")] + [(3, False, "b1")] * 97 + [(5, True, "b1")],
    )
    rep_steady = evaluate_luck(
        account_id=304,
        records=seq_steady,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=3_000,
    )
    rep_coaster = evaluate_luck(
        account_id=304,
        records=seq_coaster,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=3_000,
    )
    assert rep_steady.dimensions["u_steady"].score is not None
    assert rep_coaster.dimensions["u_steady"].score is not None
    assert rep_steady.dimensions["u_pity"].score is not None
    assert rep_coaster.dimensions["u_pity"].score is not None
    assert rep_steady.dimensions["u_steady"].score > rep_coaster.dimensions["u_steady"].score + 20.0
    assert rep_coaster.dimensions["u_pity"].score > rep_steady.dimensions["u_pity"].score + 15.0

    # 4. 自定义 50/50 小保底池（share=0.5） -> u_limited 同样精准区分连胜与连歪
    rules_5050, hash_5050 = _custom_rules(
        {
            "limited_drama": {
                "rate_up_share_5star": 0.5,
                "hard_pity_resets_on": "any_5star",
            }
        }
    )
    seq_5050_win = _seq_pulls(
        "limited_drama",
        [(3, False, "b1")] * 59
        + [(5, True, "b1")]
        + [(3, False, "b1")] * 59
        + [(5, True, "b1")]
        + [(3, False, "b1")] * 59
        + [(5, True, "b1")],
    )
    seq_5050_lose = _seq_pulls(
        "limited_drama",
        [(3, False, "b1")] * 59
        + [(5, False, "b1")]
        + [(3, False, "b1")] * 59
        + [(5, True, "b1")]
        + [(3, False, "b1")] * 59
        + [(5, False, "b1")],
    )
    rep_win = evaluate_luck(
        account_id=303,
        records=seq_5050_win,
        rules_config=rules_5050,
        rules_hash=hash_5050,
        simulations=3_000,
    )
    rep_lose = evaluate_luck(
        account_id=303,
        records=seq_5050_lose,
        rules_config=rules_5050,
        rules_hash=hash_5050,
        simulations=3_000,
    )
    assert rep_win.up_dimension_redistributed is False
    assert rep_win.dimensions["u_limited"].active is True
    assert rep_win.dimensions["u_limited"].weight == pytest.approx(0.24, abs=1e-4)
    assert rep_win.dimensions["u_limited"].score is not None
    assert rep_lose.dimensions["u_limited"].score is not None
    assert rep_win.dimensions["u_limited"].score > rep_lose.dimensions["u_limited"].score + 30.0


def test_luck_engine_soft_pity_curve_impact_ci_calibration_and_speed() -> None:
    """P1-GC-03 & P1-GC-04：CI 1,000 组均值校准（≈50.0）、软保底对比与 50,000 次性能验证。"""
    _, bundle = _repo_bundle()
    rule = bundle.rules.pools["limited_drama"]

    # 1. 软保底开关对比：同样 95 抽 0 金，启用软保底时本应更容易出金，故该样本显得更非（分数更低）
    rules_soft, hash_soft = _custom_rules(
        {"limited_drama": {"soft_pity_start": 65, "soft_pity_step": 0.05}}
    )
    dry_95 = _seq_pulls(
        "limited_drama", [(4 if i % 10 == 0 else 3, False, "b1") for i in range(1, 96)]
    )
    rep_flat = evaluate_luck(
        account_id=401,
        records=dry_95,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=4_000,
    )
    rep_soft = evaluate_luck(
        account_id=401,
        records=dry_95,
        rules_config=rules_soft,
        rules_hash=hash_soft,
        simulations=4_000,
    )
    assert rep_soft.dimensions["u_gold"].score is not None
    assert rep_flat.dimensions["u_gold"].score is not None
    assert rep_soft.dimensions["u_gold"].score < rep_flat.dimensions["u_gold"].score

    # 2. CI 快速 1,000 组固定种子分布校准：无偏均值应紧贴 50.0（容差 ±2.5）
    rng = np.random.Generator(np.random.PCG64(20261206))
    scores: list[float] = []
    for idx in range(1_000):
        recs = simulate_synthetic_account_pulls(rule, "limited_drama", 100, rng)
        rep = evaluate_luck(
            account_id=10_000 + idx,
            records=recs,
            rules_config=bundle.rules,
            rules_hash=bundle.rules_hash,
            simulations=400,
        )
        scores.append(rep.raw_composite_score)

    mean_score = float(np.mean(scores))
    assert 47.5 <= mean_score <= 52.5, f"1,000 组固定种子校准均值偏离 50.0：{mean_score:.3f}"

    # 3. 50,000 次向量化性能检查（开发机目标 <0.2s，CI 留足安全余量 <1.5s）
    bench_recs = simulate_synthetic_account_pulls(rule, "limited_drama", 120, rng)
    t0 = time.perf_counter()
    evaluate_luck(
        account_id=99_999,
        records=bench_recs,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=50_000,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.5, f"50,000 次蒙特卡洛耗时过长：{elapsed:.3f}s"


def test_limited_pool_off_banner_does_not_reset_rate_up_cost() -> None:
    """回归：限定武器池第 15 抽歪常驻、第 75 抽出 UP，真实限定金消耗应为 75 而非 60。"""
    _, bundle = _repo_bundle()

    # 复现 B 站评论区案例：限时独白（80 保底）第 15 抽歪常驻 5★，第 75 抽出 UP 武器，再垫 10 抽
    seq_one_up = _seq_pulls(
        "limited_monologue",
        [(3, False, "w1")] * 14
        + [(5, False, "w1")]
        + [(3, False, "w1")] * 59
        + [(5, True, "w1")]
        + [(3, False, "w1")] * 10,
    )
    stats = compute_pool_stats("limited_monologue", seq_one_up, bundle.rules)
    assert stats.hard_pity == 80
    assert stats.hard_pity_resets_on == "rate_up_5star"
    assert stats.count_5star == 2
    assert stats.rate_up_5star_count == 1
    assert stats.off_banner_5star_count == 1
    assert stats.pity_5star_current == 10

    off_ev, up_ev = stats.gold_events
    assert off_ev.is_rate_up is False
    assert off_ev.pulls_used == 15
    assert off_ev.pity_used == 15
    assert effective_gold_cost(off_ev, hard_pity_resets_on=stats.hard_pity_resets_on) == 15

    assert up_ev.is_rate_up is True
    assert up_ev.pulls_used == 60
    assert up_ev.pity_used == 75
    assert effective_gold_cost(up_ev, hard_pity_resets_on=stats.hard_pity_resets_on) == 75

    # 限定金专项均值与最欧/最非均按真实大保底消耗（75 抽）统计
    assert stats.avg_pulls_per_rate_up_5star == pytest.approx(75.0)
    assert stats.best_rate_up_pulls == 75
    assert stats.worst_rate_up_pulls == 75

    # 欧非扎心洞察应准确识别 75/80 深度吃保底，而不会误按 60 抽漏判
    rep = evaluate_luck(
        account_id=777,
        records=seq_one_up,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=2_000,
    )
    assert any("75/80 抽" in line for line in rep.lowlights)
    assert not any("60" in line for line in rep.lowlights)

    # 再续抽 30 抽出第二把限定 UP 武器 -> 均抽 (75 + 30) / 2 = 52.5，最欧 30，最非 75
    seq_two_up = _seq_pulls(
        "limited_monologue",
        [(3, False, "w1")] * 14
        + [(5, False, "w1")]
        + [(3, False, "w1")] * 59
        + [(5, True, "w1")]
        + [(3, False, "w2")] * 29
        + [(5, True, "w2")],
    )
    stats_two = compute_pool_stats("limited_monologue", seq_two_up, bundle.rules)
    assert stats_two.rate_up_5star_count == 2
    assert stats_two.avg_pulls_per_rate_up_5star == pytest.approx(52.5)
    assert stats_two.best_rate_up_pulls == 30
    assert stats_two.worst_rate_up_pulls == 75
