#!/usr/bin/env python3
"""3d A/B: old ladder(+110% half) vs TP+50% full + confirmed mark SL.

New exit rules:
  - full take-profit at +50% (1.5x)
  - stop only when close/mark already ≤0.5x AND not growing (2 bars)
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from listing_ladder_portfolio_backtest import PortCfg, harvest, portfolio_run, stratify  # noqa: E402
from listing_rocket_mark_backtest import RocketCfg, sim_rocket_trade  # noqa: E402

OUT_MD = ROOT / "freqtrade" / "RESULTS_listing_tp50_sl_confirm_3d.md"
OUT_JSON = ROOT / "data" / "listing_tp50_sl_confirm_3d.json"


def _hold_min(t: dict) -> float:
    return max(0.0, (int(t["exit_ts"]) - int(t["entry_ts"])) / 60.0)


def _summarize(trades: list[dict]) -> dict:
    if not trades:
        return {"n": 0}
    holds = [_hold_min(t) for t in trades]
    reasons = Counter(t["exit_reason"] for t in trades)
    wins = sum(1 for t in trades if t["pnl_usd"] > 0)
    return {
        "n": len(trades),
        "win_rate": round(100 * wins / len(trades), 1),
        "avg_pnl_usd": round(sum(t["pnl_usd"] for t in trades) / len(trades), 4),
        "sum_pnl_usd": round(sum(t["pnl_usd"] for t in trades), 4),
        "avg_hold_min": round(sum(holds) / len(holds), 1),
        "med_hold_min": round(sorted(holds)[len(holds) // 2], 1),
        "exits": dict(reasons),
    }


def run_variant(cands: list[dict], cfg: RocketCfg, label: str) -> list[dict]:
    trades: list[dict] = []
    rejected = Counter()
    for i, c in enumerate(cands):
        print(f"  [{i+1}/{len(cands)}] {c.get('symbol')} {label}", flush=True)
        row = sim_rocket_trade(c, cfg)
        if not row:
            continue
        if row.get("rejected"):
            rejected[row["reason"]] += 1
            continue
        trades.append(row)
        print(
            f"    pnl={row['pnl_pct']}% hold={_hold_min(row):.0f}m exit={row['exit_reason']}",
            flush=True,
        )
    print(f"  accepted={len(trades)} rejected={dict(rejected)}", flush=True)
    return trades


def main() -> int:
    now = datetime.now(timezone.utc)
    now_ms = now.timestamp() * 1000
    start_ms = now_ms - 3 * 86_400_000

    old = RocketCfg(
        starting_cash=50.0,
        buy_usd=10.0,
        max_open=5,
        min_confirm_age_min=3,
        max_entry_age_min=15,
        min_vol_5m_usd=2000.0,
        min_early_mult=2.0,
        tp1_mult=2.1,
        tp2_mult=3.1,
        tp1_frac=0.5,
        stop_loss_mult=0.0,
    )
    new = RocketCfg(
        starting_cash=50.0,
        buy_usd=10.0,
        max_open=5,
        min_confirm_age_min=3,
        max_entry_age_min=15,
        min_vol_5m_usd=2000.0,
        min_early_mult=2.0,
        tp1_mult=1.5,
        tp2_mult=1.5,
        tp1_frac=1.0,
        stop_loss_mult=0.5,
        stop_no_growth=True,
        stop_confirm_bars=2,
    )

    print("Harvesting ~5d…", flush=True)
    raw = harvest(days=5)
    picked = stratify(raw, now_ms, {"0-1d": 60, "1-7d": 80, "7-30d": 0, "30-90d": 0})
    cands = [c for c in picked if c["created_ms"] >= start_ms - 6 * 3_600_000]
    cands.sort(key=lambda c: c["created_ms"])
    print(f"Candidates: {len(cands)}", flush=True)

    print("\n=== OLD: ladder 50%@2.1→3.1, no SL ===", flush=True)
    t_old = run_variant(cands, old, "old")
    print("\n=== NEW: TP+50% full + SL mark≤0.5 no-growth ===", flush=True)
    t_new = run_variant(cands, new, "new")

    port = PortCfg(starting_cash=50.0, buy_usd=10.0, max_open=5)
    p_old = portfolio_run(t_old, port, start_ms, now_ms)
    p_new = portfolio_run(t_new, port, start_ms, now_ms)
    i_old = _summarize([t for t in t_old if start_ms <= t["created_ms"] < now_ms])
    i_new = _summarize([t for t in t_new if start_ms <= t["created_ms"] < now_ms])

    payload = {
        "asof": now.isoformat(),
        "candidates": len(cands),
        "old": {"config": asdict(old), "independent": i_old, "portfolio": p_old},
        "new": {"config": asdict(new), "independent": i_new, "portfolio": p_new},
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def row(name: str, p: dict, i: dict) -> str:
        return (
            f"| {name} | {p['trades_taken']} | {p['win_rate']} | {p['final_equity']} | "
            f"{p['pnl_pct']} | {i.get('avg_hold_min','—')} | {i.get('med_hold_min','—')} | "
            f"{p['skipped_max_open']} | `{i.get('exits',{})}` |"
        )

    lines = [
        "# Listing exits A/B — 3d (TP+50% + confirmed SL)",
        "",
        f"As of `{payload['asof']}` · $50 · ticket $10 · max_open 5 · confirm≥3m · vol5≥$2000 · heat≥2x.",
        "",
        "**New:** full TP at **+50% (1.5x)**; SL when **mark≤0.5x** for **2 closes** with **no growth**.",
        "",
        "## Portfolio 3d",
        "",
        "| variant | taken | win% | final $ | PnL % | avg hold | med hold | skip max_open | exits |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
        row("old ladder 2.1/3.1", p_old, i_old),
        row("TP50 + SL confirm", p_new, i_new),
        "",
        "## Reproduce",
        "",
        "```bash",
        "python3 tools/listing_tp50_sl_confirm_3d.py",
        "```",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")
    print("\n" + "\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
