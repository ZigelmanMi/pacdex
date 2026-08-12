#!/usr/bin/env python3
"""A/B: rocket@mark portfolio over ~3d — no SL vs stop_loss 0.5x.

Shows whether cutting losers frees slots / improves turnover vs sitting to max_hold.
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

OUT_MD = ROOT / "freqtrade" / "RESULTS_listing_sl_ab_3d.md"
OUT_JSON = ROOT / "data" / "listing_sl_ab_3d.json"


def _hold_min(t: dict) -> float:
    return max(0.0, (int(t["exit_ts"]) - int(t["entry_ts"])) / 60.0)


def _summarize_trades(trades: list[dict]) -> dict:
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
        "stop_or_rug": reasons.get("stop_loss", 0) + reasons.get("rug", 0),
        "max_hold_exits": reasons.get("max_hold_no_tp", 0) + reasons.get("max_hold", 0),
    }


def run_variant(cands: list[dict], cfg: RocketCfg) -> list[dict]:
    trades: list[dict] = []
    rejected = Counter()
    for i, c in enumerate(cands):
        print(
            f"  [{i+1}/{len(cands)}] {c.get('symbol')} SL={cfg.stop_loss_mult:g}",
            flush=True,
        )
        row = sim_rocket_trade(c, cfg)
        if not row:
            continue
        if row.get("rejected"):
            rejected[row["reason"]] += 1
            continue
        trades.append(row)
        print(
            f"    heat={row['heat']:.2f} vol5=${row['vol5']:.0f} "
            f"pnl={row['pnl_pct']}% hold={_hold_min(row):.0f}m exit={row['exit_reason']}",
            flush=True,
        )
    print(f"  accepted={len(trades)} rejected={dict(rejected)}", flush=True)
    return trades


def main() -> int:
    now = datetime.now(timezone.utc)
    now_ms = now.timestamp() * 1000
    window_days = 3
    start_ms = now_ms - window_days * 86_400_000

    base = RocketCfg(
        starting_cash=50.0,
        buy_usd=10.0,
        max_open=5,
        min_confirm_age_min=3,
        max_entry_age_min=15,
        min_vol_5m_usd=2000.0,
        min_early_mult=2.0,
        stop_loss_mult=0.0,
    )
    with_sl = replace(base, stop_loss_mult=0.5)

    print("Harvesting ~5d candidates…", flush=True)
    raw = harvest(days=5)
    # Bias sample to last 3d (+ a little buffer)
    picked = stratify(
        raw,
        now_ms,
        {"0-1d": 60, "1-7d": 80, "7-30d": 0, "30-90d": 0},
    )
    cands = [c for c in picked if c["created_ms"] >= start_ms - 6 * 3_600_000]
    cands.sort(key=lambda c: c["created_ms"])
    print(f"Candidates in ~3d window(+6h): {len(cands)}", flush=True)

    print("\n=== NO STOP ===", flush=True)
    trades_off = run_variant(cands, base)
    print("\n=== STOP 0.5x (−50%) ===", flush=True)
    trades_on = run_variant(cands, with_sl)

    port = PortCfg(
        starting_cash=50.0,
        buy_usd=10.0,
        max_open=5,
        tp1_mult=2.1,
        tp2_mult=3.1,
        tp1_frac=0.5,
        fee_pct=1.0,
        max_hold_min=1440,
    )
    port_off = portfolio_run(trades_off, port, start_ms, now_ms)
    port_on = portfolio_run(trades_on, port, start_ms, now_ms)
    indep_off = _summarize_trades(
        [t for t in trades_off if start_ms <= t["created_ms"] < now_ms]
    )
    indep_on = _summarize_trades(
        [t for t in trades_on if start_ms <= t["created_ms"] < now_ms]
    )

    # Pairwise: same symbols that got accepted in both
    by_sym_off = {t["pair"]: t for t in trades_off}
    by_sym_on = {t["pair"]: t for t in trades_on}
    both = sorted(set(by_sym_off) & set(by_sym_on))
    flipped_to_sl = [
        by_sym_on[p]["symbol"]
        for p in both
        if by_sym_off[p]["exit_reason"] != "stop_loss"
        and by_sym_on[p]["exit_reason"] == "stop_loss"
    ]
    hold_saved = []
    for p in both:
        a, b = by_sym_off[p], by_sym_on[p]
        if b["exit_reason"] == "stop_loss":
            hold_saved.append(_hold_min(a) - _hold_min(b))

    payload = {
        "asof": now.isoformat(),
        "window_days": window_days,
        "candidates": len(cands),
        "harvest_raw": len(raw),
        "no_sl": {
            "config": asdict(base),
            "independent": indep_off,
            "portfolio": port_off,
        },
        "with_sl": {
            "config": asdict(with_sl),
            "independent": indep_on,
            "portfolio": port_on,
        },
        "paired": {
            "n": len(both),
            "flipped_to_stop_loss": len(flipped_to_sl),
            "examples": flipped_to_sl[:15],
            "avg_hold_minutes_saved_on_stopped": round(
                sum(hold_saved) / len(hold_saved), 1
            )
            if hold_saved
            else 0.0,
        },
        "rows_no_sl": [
            {
                "symbol": t.get("symbol"),
                "pnl_usd": t["pnl_usd"],
                "exit_reason": t["exit_reason"],
                "hold_min": round(_hold_min(t), 1),
            }
            for t in trades_off
            if start_ms <= t["created_ms"] < now_ms
        ],
        "rows_with_sl": [
            {
                "symbol": t.get("symbol"),
                "pnl_usd": t["pnl_usd"],
                "exit_reason": t["exit_reason"],
                "hold_min": round(_hold_min(t), 1),
            }
            for t in trades_on
            if start_ms <= t["created_ms"] < now_ms
        ],
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def port_line(name: str, r: dict) -> str:
        return (
            f"| {name} | {r['window_listings_available']} | {r['trades_taken']} | "
            f"{r['win_rate']} | {r['final_equity']} | {r['pnl_usd']} | {r['pnl_pct']} | "
            f"{r['max_drawdown_pct']} | {r.get('skipped_max_open', r.get('skipped_no_slot', '—'))} |"
        )

    lines = [
        "# Listing SL A/B — last 3 days (rocket@mark)",
        "",
        f"As of `{payload['asof']}` · cash **$50** · ticket **$10** · max_open **5** · "
        "confirm ≥3m · vol5≥$2000 · heat≥2x · ladder 50%@2.1x→3.1x.",
        "",
        f"Candidates simulated: **{len(cands)}** (survivorship-biased harvest).",
        "",
        "## Portfolio (sequential capital, 3d)",
        "",
        "| variant | avail | taken | win% | final $ | PnL $ | PnL % | max DD % | skipped max_open |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        port_line("no SL", port_off),
        port_line("SL 0.5x", port_on),
        "",
        "## Independent tickets (same window)",
        "",
        "| variant | n | win% | avg $ | Σ $ | avg hold min | med hold | stop/rug | max_hold exits |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, s in (("no SL", indep_off), ("SL 0.5x", indep_on)):
        if not s.get("n"):
            lines.append(f"| {name} | 0 | — | — | — | — | — | — | — |")
        else:
            lines.append(
                f"| {name} | {s['n']} | {s['win_rate']} | {s['avg_pnl_usd']} | {s['sum_pnl_usd']} | "
                f"{s['avg_hold_min']} | {s['med_hold_min']} | {s['stop_or_rug']} | {s['max_hold_exits']} |"
            )
    lines += [
        "",
        "## Slot-freeing effect",
        "",
        f"- Paired accepts: **{len(both)}**",
        f"- Flipped to `stop_loss`: **{len(flipped_to_sl)}** "
        f"(examples: {', '.join(flipped_to_sl[:8]) or '—'})",
        f"- Avg hold minutes saved on those stopped: "
        f"**{payload['paired']['avg_hold_minutes_saved_on_stopped']}**",
        f"- Portfolio trades taken: **{port_off['trades_taken']}** → **{port_on['trades_taken']}**",
        "",
        "## Reproduce",
        "",
        "```bash",
        "python3 tools/listing_sl_ab_3d.py",
        "```",
        "",
        f"JSON: `{OUT_JSON.relative_to(ROOT)}`",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")
    print("\n" + "\n".join(lines))
    print(f"Wrote {OUT_MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
