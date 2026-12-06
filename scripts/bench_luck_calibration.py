"""P3-02：本地手动执行的 10,000+ 组蒙特卡洛欧非分布重型校准与性能基准脚本（不纳入日常 CI）。"""

from __future__ import annotations

import argparse
import sys
import time

import numpy as np

from silver_palace.config_loader import load_config_bundle
from silver_palace.gacha.luck_engine import (
    evaluate_luck,
    simulate_synthetic_account_pulls,
)
from silver_palace.paths import AppPaths


def run_calibration(
    *,
    num_accounts: int = 10_000,
    pulls_per_account: int = 120,
    simulations_per_eval: int = 1_000,
    bench_simulations: int = 50_000,
) -> None:
    paths = AppPaths.create()
    bundle = load_config_bundle(paths)
    rule = bundle.rules.pools["limited_drama"]

    # 1. 50,000 次单账号向量化性能基准（目标 < 0.2s）
    bench_rng = np.random.Generator(np.random.PCG64(20261214))
    sample_records = simulate_synthetic_account_pulls(
        rule, "limited_drama", pulls_per_account, bench_rng
    )
    t0 = time.perf_counter()
    report = evaluate_luck(
        account_id=1,
        records=sample_records,
        rules_config=bundle.rules,
        rules_hash=bundle.rules_hash,
        simulations=bench_simulations,
    )
    elapsed_bench = time.perf_counter() - t0
    print(
        f"[性能基准] {bench_simulations} 次蒙特卡洛（{pulls_per_account} 抽）耗时："
        f"{elapsed_bench:.4f}s | 综合分={report.composite_score} ({report.title})"
    )

    # 2. 10,000+ 组虚拟玩家分布均值校准（验证无偏期望 ≈ 50.0）
    rng = np.random.Generator(np.random.PCG64(42))
    raw_scores = np.zeros(num_accounts, dtype=np.float64)
    final_scores = np.zeros(num_accounts, dtype=np.float64)

    t1 = time.perf_counter()
    for idx in range(num_accounts):
        recs = simulate_synthetic_account_pulls(rule, "limited_drama", pulls_per_account, rng)
        rep = evaluate_luck(
            account_id=idx + 1,
            records=recs,
            rules_config=bundle.rules,
            rules_hash=bundle.rules_hash,
            simulations=simulations_per_eval,
        )
        raw_scores[idx] = rep.raw_composite_score
        final_scores[idx] = rep.composite_score
    elapsed_cal = time.perf_counter() - t1

    print(
        f"[分布校准] 样本组数={num_accounts} | 每组抽数={pulls_per_account} | "
        f"耗时={elapsed_cal:.2f}s"
    )
    print(
        f"  原始分均值={raw_scores.mean():.3f} (std={raw_scores.std():.2f}, "
        f"P5={np.percentile(raw_scores, 5):.2f}, P95={np.percentile(raw_scores, 95):.2f})"
    )
    print(
        f"  收缩分均值={final_scores.mean():.3f} (std={final_scores.std():.2f}, "
        f"P5={np.percentile(final_scores, 5):.2f}, P95={np.percentile(final_scores, 95):.2f})"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="重型蒙特卡洛欧非分布校准脚本（P3-02）")
    parser.add_argument("--accounts", type=int, default=10_000, help="虚拟账号组数（默认 10000）")
    parser.add_argument("--pulls", type=int, default=120, help="每组抽数（默认 120）")
    parser.add_argument("--sims", type=int, default=1_000, help="每组蒙特卡洛模拟次数（默认 1000）")
    parser.add_argument("--bench-sims", type=int, default=50_000, help="单次性能基准模拟次数")
    args = parser.parse_args(argv)
    run_calibration(
        num_accounts=args.accounts,
        pulls_per_account=args.pulls,
        simulations_per_eval=args.sims,
        bench_simulations=args.bench_sims,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
