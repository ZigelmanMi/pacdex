#!/usr/bin/env python3
"""Backtest listing paper logic: scout create-window rockets, enter at mark.

Mirrors live filters:
  - TOKEN/SOL
  - wait min_confirm_age_min (default 3m)
  - first-5m USD volume >= min_vol_5m
  - create→peak heat >= min_early_mult
  - enter at mark (bar close at confirm minute), NOT create open
  - ladder: tp1_frac @ tp1_mult, rest @ tp2_mult
  - portfolio: starting_cash, buy_usd, max_open
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from jupiter_listing_ladder_sim import Ladder, fetch_minute_ohlcv, simulate  # noqa: E402
from listing_ladder_portfolio_backtest import (  # noqa: E402
    PortCfg,
    harvest,
    portfolio_run,
    stratify,
)

OUT_MD = ROOT / "freqtrade" / "RESULTS_listing_rocket_mark.md"
OUT_JSON = ROOT / "data" / "listing_rocket_mark.json"


@dataclass
class RocketCfg:
    starting_cash: float = 50.0
    buy_usd: float = 10.0
    max_open: int = 5
    min_confirm_age_min: int = 3
    max_entry_age_min: int = 15
    min_vol_5m_usd: float = 2000.0
    min_early_mult: float = 2.0
    heat_window_min: int = 5
    tp1_mult: float = 2.1
    tp2_mult: float = 3.1
    tp1_frac: float = 0.5
    stop_loss_mult: float = 0.0
    stop_no_growth: bool = False
    stop_confirm_bars: int = 2
    fee_pct: float = 1.0
    max_hold_min: int = 1440


def sim_rocket_trade(c: dict, cfg: RocketCfg) -> dict | None:
    try:
        bars = fetch_minute_ohlcv(
            c["pair"],
            created_ms=c["created_ms"],
            max_hold_min=max(cfg.max_hold_min, cfg.max_entry_age_min + 60),
        )
    except Exception as e:
        print(f"  ohlcv fail {c.get('symbol')}: {e}", flush=True)
        return None
    if len(bars) < cfg.min_confirm_age_min + 5:
        return None

    created_ts = int(c["created_ms"] / 1000)
    lag_min = (int(bars[0][0]) - created_ts) / 60.0
    if lag_min > 15:
        print(f"  skip {c.get('symbol')}: first bar {lag_min:.0f}m late", flush=True)
        return None

    create_open = float(bars[0][1])
    if create_open <= 0:
        return None

    # Confirm bar: first bar at/after create + min_confirm_age
    confirm_ts = created_ts + cfg.min_confirm_age_min * 60
    entry_i = None
    for i, b in enumerate(bars):
        if int(b[0]) >= confirm_ts:
            entry_i = i
            break
    if entry_i is None:
        return None

    # Must still be within max entry age at confirm
    age_at_entry = (int(bars[entry_i][0]) - created_ts) / 60.0
    if age_at_entry > cfg.max_entry_age_min:
        return None

    # Heat/vol using ONLY bars available at confirm (no look-ahead into later minutes).
    # Live also only sees minutes that already printed.
    heat_end = min(
        created_ts + cfg.heat_window_min * 60,
        int(bars[entry_i][0]),
    )
    heat_bars = [b for b in bars[: entry_i + 1] if int(b[0]) <= heat_end + 30]
    if len(heat_bars) < 2:
        return None
    peak = max(float(b[2]) for b in heat_bars)
    vol5 = sum(float(b[5] or 0) for b in heat_bars)
    heat = peak / create_open

    # Filters (same as live scout)
    if vol5 < cfg.min_vol_5m_usd:
        return {
            "rejected": True,
            "reason": "low_vol",
            "symbol": c.get("symbol"),
            "vol5": vol5,
            "heat": heat,
        }
    if heat < cfg.min_early_mult:
        return {
            "rejected": True,
            "reason": "low_heat",
            "symbol": c.get("symbol"),
            "vol5": vol5,
            "heat": heat,
        }

    mark = float(bars[entry_i][4] or bars[entry_i][1])
    if mark <= 0:
        return None

    # Simulate ladder from mark bar onward (reuse Ladder.simulate via sliced bars
    # by rewriting bar0 open to mark path: build synthetic series from entry_i)
    slice_bars = bars[entry_i:]
    # Force entry at mark: set first bar open to mark
    b0 = list(slice_bars[0])
    b0[1] = mark
    slice_bars = [b0] + list(slice_bars[1:])

    ladder = Ladder(
        buy_usd=cfg.buy_usd,
        tp1_mult=cfg.tp1_mult,
        tp2_mult=cfg.tp2_mult,
        tp1_frac=cfg.tp1_frac,
        stop_loss_mult=cfg.stop_loss_mult,
        stop_no_growth=cfg.stop_no_growth,
        stop_confirm_bars=cfg.stop_confirm_bars,
        fee_pct=cfg.fee_pct,
        max_hold_min=cfg.max_hold_min,
        entry_delay_min=0,
    )
    sim = simulate(slice_bars, ladder)
    if not sim:
        return None

    return {
        **c,
        **sim,
        "rejected": False,
        "vol5": round(vol5, 2),
        "heat": round(heat, 4),
        "create_open": create_open,
        "entry_mark": mark,
        "mark_vs_create": round(mark / create_open, 4),
        "age_at_entry_min": round(age_at_entry, 2),
        "entry_ts": int(sim["entry_ts"]),
        "exit_ts": int(sim["exit_ts"]),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cash", type=float, default=50.0)
    ap.add_argument("--buy-usd", type=float, default=10.0)
    ap.add_argument("--max-open", type=int, default=5)
    ap.add_argument("--min-confirm-age-min", type=int, default=3)
    ap.add_argument("--max-entry-age-min", type=int, default=15)
    ap.add_argument("--min-vol-5m", type=float, default=2000.0)
    ap.add_argument("--min-early-mult", type=float, default=2.0)
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--per-0-1", type=int, default=45)
    ap.add_argument("--per-1-7", type=int, default=50)
    ap.add_argument("--per-7-30", type=int, default=45)
    ap.add_argument("--per-30-90", type=int, default=40)
    args = ap.parse_args()

    cfg = RocketCfg(
        starting_cash=args.cash,
        buy_usd=args.buy_usd,
        max_open=args.max_open,
        min_confirm_age_min=args.min_confirm_age_min,
        max_entry_age_min=args.max_entry_age_min,
        min_vol_5m_usd=args.min_vol_5m,
        min_early_mult=args.min_early_mult,
    )
    port = PortCfg(
        starting_cash=cfg.starting_cash,
        buy_usd=cfg.buy_usd,
        max_open=cfg.max_open,
        tp1_mult=cfg.tp1_mult,
        tp2_mult=cfg.tp2_mult,
        tp1_frac=cfg.tp1_frac,
        fee_pct=cfg.fee_pct,
        max_hold_min=cfg.max_hold_min,
    )

    now = datetime.now(timezone.utc)
    now_ms = now.timestamp() * 1000
    print("Harvesting…", flush=True)
    raw = harvest(days=args.days)
    picked = stratify(
        raw,
        now_ms,
        {
            "0-1d": args.per_0_1,
            "1-7d": args.per_1_7,
            "7-30d": args.per_7_30,
            "30-90d": args.per_30_90,
        },
    )

    trades: list[dict] = []
    rejected = {"low_vol": 0, "low_heat": 0}
    for i, c in enumerate(picked):
        age_d = (now_ms - c["created_ms"]) / 86_400_000
        print(f"[{i+1}/{len(picked)}] {c.get('symbol')} age={age_d:.1f}d", flush=True)
        row = sim_rocket_trade(c, cfg)
        if not row:
            continue
        if row.get("rejected"):
            rejected[row["reason"]] = rejected.get(row["reason"], 0) + 1
            print(f"  REJECT {row['reason']} vol5={row.get('vol5'):.0f} heat={row.get('heat'):.2f}", flush=True)
            continue
        trades.append(row)
        print(
            f"  OK heat={row['heat']:.2f}x vol5=${row['vol5']:.0f} mark/create={row['mark_vs_create']} "
            f"pnl={row['pnl_pct']}% exit={row['exit_reason']}",
            flush=True,
        )

    print(f"accepted={len(trades)} rejected={rejected}", flush=True)

    windows = {"1d": 1, "7d": 7, "30d": 30, "90d": 90}
    results = {}
    indep = {}
    for name, d in windows.items():
        start = now_ms - d * 86_400_000
        results[name] = portfolio_run(trades, port, start, now_ms)
        pool = [t for t in trades if start <= t["created_ms"] < now_ms]
        n = len(pool)
        if n:
            wins = sum(1 for t in pool if t["pnl_usd"] > 0)
            indep[name] = {
                "n": n,
                "win_rate": round(100 * wins / n, 1),
                "avg_pnl_usd": round(sum(t["pnl_usd"] for t in pool) / n, 4),
                "avg_heat": round(sum(t["heat"] for t in pool) / n, 2),
                "avg_mark_vs_create": round(sum(t["mark_vs_create"] for t in pool) / n, 2),
                "total_if_all": round(sum(t["pnl_usd"] for t in pool), 4),
            }
        else:
            indep[name] = {"n": 0}
        print(f"=== {name} portfolio {results[name]}", flush=True)

    payload = {
        "asof": now.isoformat(),
        "config": asdict(cfg),
        "harvest_raw": len(raw),
        "sampled": len(picked),
        "accepted": len(trades),
        "rejected": rejected,
        "portfolio": results,
        "independent": indep,
        "rows": [
            {
                "symbol": t.get("symbol"),
                "dex": t.get("dex"),
                "created_ms": t["created_ms"],
                "heat": t["heat"],
                "vol5": t["vol5"],
                "mark_vs_create": t["mark_vs_create"],
                "pnl_usd": t["pnl_usd"],
                "pnl_pct": t["pnl_pct"],
                "exit_reason": t["exit_reason"],
            }
            for t in trades
        ],
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    lines = [
        "# Listing rocket@mark backtest ($50)",
        "",
        "> Scout create-window heat/vol, **enter at confirm mark** (not create open). Survivorship-biased sample.",
        "",
        f"As of `{payload['asof']}` · cash **${cfg.starting_cash:g}** · ticket **${cfg.buy_usd:g}** · "
        f"max_open **{cfg.max_open}** · confirm **≥{cfg.min_confirm_age_min}m** · "
        f"vol5≥**${cfg.min_vol_5m_usd:g}** · heat≥**{cfg.min_early_mult:g}x** · "
        f"ladder **{cfg.tp1_frac:.0%}@{cfg.tp1_mult}x→{cfg.tp2_mult}x**.",
        "",
        f"Sampled **{len(picked)}** · accepted by filter **{len(trades)}** · "
        f"rejected low_vol={rejected.get('low_vol',0)} low_heat={rejected.get('low_heat',0)}.",
        "",
        "## Portfolio (sequential capital)",
        "",
        "| window | avail | taken | win% | final $ | PnL $ | PnL % | max DD % |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name in ("1d", "7d", "30d", "90d"):
        r = results[name]
        lines.append(
            f"| {name} | {r['window_listings_available']} | {r['trades_taken']} | {r['win_rate']} | "
            f"{r['final_equity']} | {r['pnl_usd']} | {r['pnl_pct']} | {r['max_drawdown_pct']} |"
        )
    lines += [
        "",
        "## Independent tickets (same accepts)",
        "",
        "| window | n | win% | avg $ | avg heat | avg mark/create | Σ PnL |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name in ("1d", "7d", "30d", "90d"):
        r = indep[name]
        if not r.get("n"):
            lines.append(f"| {name} | 0 | — | — | — | — | — |")
        else:
            lines.append(
                f"| {name} | {r['n']} | {r['win_rate']} | {r['avg_pnl_usd']} | "
                f"{r['avg_heat']} | {r['avg_mark_vs_create']} | {r['total_if_all']} |"
            )
    lines += [
        "",
        "## Reproduce",
        "",
        "```bash",
        "python3 tools/listing_rocket_mark_backtest.py --cash 50 --min-confirm-age-min 3 "
        "--min-vol-5m 2000 --min-early-mult 2.0",
        "```",
        "",
        f"JSON: `{OUT_JSON.relative_to(ROOT)}`",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {OUT_MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
