#!/usr/bin/env python3
"""Portfolio backtest: listing ladder with fixed deposit ($50 default).

Windows: 1d / 7d / 30d / 90d.
Rules match paper bot intent:
  - TOKEN/SOL only
  - ticket $10
  - 50% @ 2.1x, rest @ 3.1x
  - fee 1%/side
  - max hold 24h
  - enter near create (first minute bar; skip if first bar >15m after create)
  - max concurrent = floor(cash_at_start / ticket) unless overridden
  - sequential capital: need free cash for new ticket

Sample is promo/survivorship-biased (Dex search + Gecko pools/trending).
Not a full mint archive; older windows are thinner.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

# Reuse OHLCV + ladder simulate from research sim
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from jupiter_listing_ladder_sim import (  # noqa: E402
    Ladder,
    fetch_minute_ohlcv,
    get_json,
    simulate,
)

OUT_MD = ROOT / "freqtrade" / "RESULTS_listing_ladder_portfolio.md"
OUT_JSON = ROOT / "data" / "listing_ladder_portfolio.json"

SKIP = {"SOL", "WSOL", "USDC", "USDT", "USD1", "USDS", "DAI"}
SOL_QUOTES = {"SOL", "WSOL"}
HEADERS = {"Accept": "application/json", "User-Agent": "pacmet-listing-portfolio/1.0"}


@dataclass
class PortCfg:
    starting_cash: float = 50.0
    buy_usd: float = 10.0
    max_open: int = 5
    tp1_mult: float = 2.1
    tp2_mult: float = 3.1
    tp1_frac: float = 0.5
    fee_pct: float = 1.0
    max_hold_min: int = 1440


def harvest(days: int = 90) -> list[dict]:
    now = datetime.now(timezone.utc)
    now_ms = now.timestamp() * 1000
    cutoff_ms = now_ms - days * 24 * 3_600_000
    cands: dict[str, dict] = {}

    queries = [
        "sol", "pump", "meme", "pepe", "dog", "cat", "ai", "trump", "elon", "moon",
        "inu", "bonk", "wif", "frog", "coin", "token", "based", "chad", "wojak",
        "doge", "shib", "baby", "king", "ape", "rich", "god", "bull", "bear",
        "goat", "neiro", "popcat", "mog", "pengu", "mew", "bome", "wen", "jup",
        "ray", "tiktok", "chrome", "ruby", "cash", "open",
    ]
    for q in queries:
        try:
            data = get_json(f"https://api.dexscreener.com/latest/dex/search?q={q}", sleep=0.2)
        except Exception:
            continue
        for p in data.get("pairs") or []:
            if p.get("chainId") != "solana":
                continue
            created = p.get("pairCreatedAt")
            addr = p.get("pairAddress")
            if not created or not addr or created < cutoff_ms or addr in cands:
                continue
            sym = ((p.get("baseToken") or {}).get("symbol") or "")
            quote = ((p.get("quoteToken") or {}).get("symbol") or "").upper()
            if sym.upper() in SKIP or quote not in SOL_QUOTES:
                continue
            liq = float(((p.get("liquidity") or {}).get("usd") or 0))
            if liq > 5_000_000:
                continue
            cands[addr] = {
                "pair": addr,
                "token": (p.get("baseToken") or {}).get("address"),
                "symbol": sym,
                "quote": quote,
                "dex": p.get("dexId"),
                "created_ms": int(created),
                "liq_usd": liq,
                "source": "dex_search",
            }

    for url in (
        "https://api.dexscreener.com/token-profiles/latest/v1",
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-boosts/top/v1",
    ):
        try:
            items = get_json(url, sleep=0.25)
        except Exception:
            continue
        if not isinstance(items, list):
            continue
        tokens = [
            it["tokenAddress"]
            for it in items
            if it.get("chainId") == "solana" and it.get("tokenAddress")
        ]
        for i in range(0, len(tokens), 30):
            batch = tokens[i : i + 30]
            try:
                data = get_json(
                    "https://api.dexscreener.com/latest/dex/tokens/" + ",".join(batch),
                    sleep=0.25,
                )
            except Exception:
                continue
            for p in data.get("pairs") or []:
                if p.get("chainId") != "solana":
                    continue
                created = p.get("pairCreatedAt")
                addr = p.get("pairAddress")
                if not created or not addr or created < cutoff_ms or addr in cands:
                    continue
                sym = ((p.get("baseToken") or {}).get("symbol") or "")
                quote = ((p.get("quoteToken") or {}).get("symbol") or "").upper()
                if sym.upper() in SKIP or quote not in SOL_QUOTES:
                    continue
                liq = float(((p.get("liquidity") or {}).get("usd") or 0))
                if liq > 5_000_000:
                    continue
                cands[addr] = {
                    "pair": addr,
                    "token": (p.get("baseToken") or {}).get("address"),
                    "symbol": sym,
                    "quote": quote,
                    "dex": p.get("dexId"),
                    "created_ms": int(created),
                    "liq_usd": liq,
                    "source": "dex_profiles",
                }

    for kind in ("pools", "trending_pools"):
        for page in range(1, 11):
            try:
                data = get_json(
                    f"https://api.geckoterminal.com/api/v2/networks/solana/{kind}",
                    params={"page": page},
                    sleep=0.35,
                )
            except Exception:
                break
            for item in data.get("data") or []:
                attrs = item.get("attributes") or {}
                addr = attrs.get("address")
                created_s = attrs.get("pool_created_at")
                if not addr or not created_s or addr in cands:
                    continue
                created = datetime.fromisoformat(created_s.replace("Z", "+00:00"))
                created_ms = int(created.timestamp() * 1000)
                if created_ms < cutoff_ms:
                    continue
                name = attrs.get("name") or ""
                parts = [x.strip() for x in name.split("/")]
                if len(parts) < 2 or parts[1].upper() not in SOL_QUOTES:
                    continue
                sym = parts[0]
                if sym.upper() in SKIP:
                    continue
                liq = float(attrs.get("reserve_in_usd") or 0)
                if liq > 5_000_000:
                    continue
                base_id = (
                    ((item.get("relationships") or {}).get("base_token") or {}).get("data") or {}
                ).get("id") or ""
                cands[addr] = {
                    "pair": addr,
                    "token": base_id.split("_", 1)[-1] if base_id else None,
                    "symbol": sym,
                    "quote": parts[1].upper(),
                    "dex": attrs.get("dex_id") or kind,
                    "created_ms": created_ms,
                    "liq_usd": liq,
                    "source": f"gecko_{kind}",
                }

    rows = list(cands.values())
    print(f"harvested {len(rows)} TOKEN/SOL candidates over ~{days}d", flush=True)
    return rows


def stratify(rows: list[dict], now_ms: float, per_bucket: dict[str, int]) -> list[dict]:
    """Cap per age bucket so OHLCV fetch stays tractable."""
    buckets = {
        "0-1d": (0, 1),
        "1-7d": (1, 7),
        "7-30d": (7, 30),
        "30-90d": (30, 90),
    }
    rng = random.Random(42)
    picked: list[dict] = []
    for name, (lo, hi) in buckets.items():
        n = per_bucket.get(name, 40)
        pool = []
        for r in rows:
            age_d = (now_ms - r["created_ms"]) / 86_400_000
            if lo <= age_d < hi:
                pool.append(r)
        rng.shuffle(pool)
        # prefer pump/raydium/meteora
        pool.sort(
            key=lambda r: (
                0
                if any(x in (r.get("dex") or "").lower() for x in ("pump", "raydium", "meteora"))
                else 1,
                -float(r.get("liq_usd") or 0),
            )
        )
        take = pool[:n]
        print(f"  {name}: pool={len(pool)} take={len(take)}", flush=True)
        picked.extend(take)
    # dedupe token
    by_tok: dict[str, dict] = {}
    no_tok = []
    for r in picked:
        tok = r.get("token") or r["pair"]
        prev = by_tok.get(tok)
        if prev is None:
            by_tok[tok] = r
        else:
            # keep earlier create
            if r["created_ms"] < prev["created_ms"]:
                by_tok[tok] = r
    out = list(by_tok.values())
    out.sort(key=lambda r: r["created_ms"])
    print(f"stratified unique tokens: {len(out)}", flush=True)
    return out


def sim_trade(c: dict, ladder: Ladder) -> dict | None:
    try:
        bars = fetch_minute_ohlcv(
            c["pair"], created_ms=c["created_ms"], max_hold_min=ladder.max_hold_min
        )
    except Exception as e:
        print(f"  ohlcv fail {c.get('symbol')}: {e}", flush=True)
        return None
    if len(bars) < 5:
        return None
    lag_min = (int(bars[0][0]) - int(c["created_ms"] / 1000)) / 60.0
    if lag_min > 15:
        print(f"  skip {c.get('symbol')}: first bar {lag_min:.0f}m late", flush=True)
        return None
    sim = simulate(bars, ladder)
    if not sim:
        return None
    entry_ts = int(sim["entry_ts"])
    exit_ts = int(sim["exit_ts"])
    return {
        **c,
        **sim,
        "entry_ts": entry_ts,
        "exit_ts": exit_ts,
        "bars_n": len(bars),
    }


def portfolio_run(trades: list[dict], cfg: PortCfg, window_start_ms: int, window_end_ms: int) -> dict:
    """Chronological portfolio over listings created inside the window."""
    pool = [
        t
        for t in trades
        if window_start_ms <= t["created_ms"] < window_end_ms
    ]
    pool.sort(key=lambda t: t["entry_ts"])

    cash = cfg.starting_cash
    open_pos: list[dict] = []
    closed: list[dict] = []
    equity_curve = []
    skipped_no_cash = 0
    skipped_max_open = 0
    peak_eq = cfg.starting_cash
    max_dd = 0.0

    # event loop: merge entries and exits
    events: list[tuple[int, str, dict]] = []
    for t in pool:
        events.append((t["entry_ts"], "entry", t))
        events.append((t["exit_ts"], "exit", t))
    events.sort(key=lambda x: (x[0], 0 if x[1] == "exit" else 1))

    open_ids: set[str] = set()
    accepted: set[str] = set()

    def equity_now() -> float:
        # open tickets mark at final_usd if we knew path; use conservative:
        # locked: cash + remaining cost basis approx via pnl not yet realized.
        # Better: each open trade's "final_usd" is end-of-trade; while open use
        # buy_usd as capital tied (mark-to-entry) until exit event applies pnl.
        return cash + cfg.buy_usd * len(open_ids)

    for ts, kind, t in events:
        tid = t["pair"]
        if kind == "entry":
            if tid in accepted:
                continue
            if cash < cfg.buy_usd:
                skipped_no_cash += 1
                continue
            if len(open_ids) >= cfg.max_open:
                skipped_max_open += 1
                continue
            cash -= cfg.buy_usd
            open_ids.add(tid)
            accepted.add(tid)
            open_pos.append(t)
        else:  # exit
            if tid not in open_ids:
                continue
            open_ids.remove(tid)
            # trade pnl already net of fees vs buy_usd
            cash += cfg.buy_usd + float(t["pnl_usd"])
            closed.append(t)

        eq = cash + cfg.buy_usd * len(open_ids)
        peak_eq = max(peak_eq, eq)
        dd = (peak_eq - eq) / peak_eq if peak_eq > 0 else 0
        max_dd = max(max_dd, dd)
        equity_curve.append({"ts": ts, "equity": round(eq, 4), "open": len(open_ids), "cash": round(cash, 4)})

    # force-close any still open at window end using their sim exit (should have exited)
    for tid in list(open_ids):
        t = next(x for x in pool if x["pair"] == tid)
        cash += cfg.buy_usd + float(t["pnl_usd"])
        open_ids.remove(tid)
        closed.append(t)

    final = round(cash, 4)
    wins = sum(1 for t in closed if t["pnl_usd"] > 0)
    n = len(closed)
    return {
        "window_listings_available": len(pool),
        "trades_taken": n,
        "skipped_no_cash": skipped_no_cash,
        "skipped_max_open": skipped_max_open,
        "win_rate": round(100 * wins / n, 1) if n else 0.0,
        "starting_cash": cfg.starting_cash,
        "final_equity": final,
        "pnl_usd": round(final - cfg.starting_cash, 4),
        "pnl_pct": round(100 * (final - cfg.starting_cash) / cfg.starting_cash, 2),
        "avg_pnl_per_trade": round(sum(t["pnl_usd"] for t in closed) / n, 4) if n else 0.0,
        "median_pnl_per_trade": sorted(t["pnl_usd"] for t in closed)[n // 2] if n else 0.0,
        "tp1_rate": round(100 * sum(1 for t in closed if t["hit_tp1"]) / n, 1) if n else 0.0,
        "tp2_rate": round(100 * sum(1 for t in closed if t["hit_tp2"]) / n, 1) if n else 0.0,
        "rug_rate": round(100 * sum(1 for t in closed if t.get("rug")) / n, 1) if n else 0.0,
        "max_drawdown_pct": round(100 * max_dd, 2),
        "peak_equity": round(peak_eq, 4),
        "best": max((t["pnl_usd"] for t in closed), default=0.0),
        "worst": min((t["pnl_usd"] for t in closed), default=0.0),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cash", type=float, default=50.0)
    ap.add_argument("--buy-usd", type=float, default=10.0)
    ap.add_argument("--max-open", type=int, default=5)
    ap.add_argument("--tp1-frac", type=float, default=0.5)
    ap.add_argument("--tp1", type=float, default=2.1)
    ap.add_argument("--tp2", type=float, default=3.1)
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--out-suffix", type=str, default="", help="Optional suffix for output files")
    ap.add_argument("--per-0-1", type=int, default=45)
    ap.add_argument("--per-1-7", type=int, default=50)
    ap.add_argument("--per-7-30", type=int, default=45)
    ap.add_argument("--per-30-90", type=int, default=40)
    args = ap.parse_args()

    cfg = PortCfg(
        starting_cash=args.cash,
        buy_usd=args.buy_usd,
        max_open=args.max_open,
        tp1_mult=args.tp1,
        tp2_mult=args.tp2,
        tp1_frac=args.tp1_frac,
    )
    ladder = Ladder(
        buy_usd=args.buy_usd,
        tp1_mult=cfg.tp1_mult,
        tp2_mult=cfg.tp2_mult,
        tp1_frac=cfg.tp1_frac,
        fee_pct=cfg.fee_pct,
        max_hold_min=cfg.max_hold_min,
    )
    out_md = OUT_MD
    out_json = OUT_JSON
    if args.out_suffix:
        stem = f"RESULTS_listing_ladder_portfolio_{args.out_suffix}.md"
        out_md = ROOT / "freqtrade" / stem
        out_json = ROOT / "data" / f"listing_ladder_portfolio_{args.out_suffix}.json"

    now = datetime.now(timezone.utc)
    now_ms = now.timestamp() * 1000

    print("Harvesting candidates…", flush=True)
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
    for i, c in enumerate(picked):
        age_d = (now_ms - c["created_ms"]) / 86_400_000
        print(
            f"[{i+1}/{len(picked)}] {c.get('symbol')} age={age_d:.1f}d dex={c.get('dex')}",
            flush=True,
        )
        row = sim_trade(c, ladder)
        if row:
            trades.append(row)
            print(
                f"  pnl={row['pnl_pct']}% exit={row['exit_reason']} peak={row['peak_mult']:.2f}x",
                flush=True,
            )

    print(f"usable trades: {len(trades)}", flush=True)

    windows = {
        "1d": 1,
        "7d": 7,
        "30d": 30,
        "90d": 90,
    }
    results = {}
    for name, d in windows.items():
        start = now_ms - d * 86_400_000
        results[name] = portfolio_run(trades, cfg, start, now_ms)
        print(f"=== {name} === {json.dumps(results[name])}", flush=True)

    # independent ticket stats by window (no capital constraint)
    indep = {}
    for name, d in windows.items():
        start = now_ms - d * 86_400_000
        pool = [t for t in trades if start <= t["created_ms"] < now_ms]
        n = len(pool)
        if not n:
            indep[name] = {"n": 0}
            continue
        wins = sum(1 for t in pool if t["pnl_usd"] > 0)
        indep[name] = {
            "n": n,
            "win_rate": round(100 * wins / n, 1),
            "avg_pnl_usd": round(sum(t["pnl_usd"] for t in pool) / n, 4),
            "total_if_all_tickets": round(sum(t["pnl_usd"] for t in pool), 4),
        }

    payload = {
        "asof": now.isoformat(),
        "config": asdict(cfg),
        "ladder": asdict(ladder),
        "harvest_raw": len(raw),
        "simulated": len(trades),
        "portfolio": results,
        "independent_tickets": indep,
        "caveats": [
            "Survivorship/promo bias: Dex search + Gecko trending/pools, not all mints",
            "Entry at early minute bar — optimistic vs real snipers",
            "30-90d coverage thinner than 0-7d",
            "TOKEN/SOL only",
        ],
        "rows": [
            {
                "symbol": t.get("symbol"),
                "pair": t["pair"],
                "dex": t.get("dex"),
                "created_ms": t["created_ms"],
                "pnl_usd": t["pnl_usd"],
                "pnl_pct": t["pnl_pct"],
                "exit_reason": t["exit_reason"],
                "hit_tp1": t["hit_tp1"],
                "hit_tp2": t["hit_tp2"],
            }
            for t in trades
        ],
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    payload["out_suffix"] = args.out_suffix or None
    out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    lines = [
        f"# Listing ladder portfolio backtest (${cfg.starting_cash:g})",
        "",
        "> **Warning:** survivorship/promo-biased sample + optimistic create-bar entry. Not expected live edge.",
        "",
        f"As of `{payload['asof']}` · ticket **${cfg.buy_usd:g}** · start **${cfg.starting_cash:g}** · "
        f"max_open **{cfg.max_open}** · ladder **{cfg.tp1_frac:.0%}@{cfg.tp1_mult}x → {cfg.tp2_mult}x** · "
        f"fee **{cfg.fee_pct}%**/side · TOKEN/SOL only.",
        "",
        f"Harvested **{len(raw)}** candidates · simulated OHLCV **{len(trades)}** usable trades "
        f"(stratified sample; not every mint).",
        "",
        "## Portfolio results (sequential capital)",
        "",
        "| window | listings in sample | trades taken | win% | final $ | PnL $ | PnL % | max DD % | skip no-cash | skip max-open |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name in ("1d", "7d", "30d", "90d"):
        r = results[name]
        lines.append(
            f"| {name} | {r['window_listings_available']} | {r['trades_taken']} | {r['win_rate']} | "
            f"{r['final_equity']} | {r['pnl_usd']} | {r['pnl_pct']} | {r['max_drawdown_pct']} | "
            f"{r['skipped_no_cash']} | {r['skipped_max_open']} |"
        )

    lines += [
        "",
        "## Independent $10 tickets (no capital limit, same sample)",
        "",
        "| window | n | win% | avg $/ticket | Σ PnL if all taken |",
        "|---|---:|---:|---:|---:|",
    ]
    for name in ("1d", "7d", "30d", "90d"):
        r = indep[name]
        if r.get("n", 0) == 0:
            lines.append(f"| {name} | 0 | — | — | — |")
        else:
            lines.append(
                f"| {name} | {r['n']} | {r['win_rate']} | {r['avg_pnl_usd']} | {r['total_if_all_tickets']} |"
            )

    lines += [
        "",
        "## Notes",
        "",
        "- Portfolio respects cash: with $50 and $10 tickets, at most 5 concurrent.",
        "- Older windows are thinner / more survivor-biased (free APIs lack full mint archives).",
        "- Live paper bot entry is first *sighting* (≤15m); this backtest enters at create-bar (optimistic).",
        "",
        "## Reproduce",
        "",
        "```bash",
        (
            f"python3 tools/listing_ladder_portfolio_backtest.py --cash {cfg.starting_cash:g} "
            f"--buy-usd {cfg.buy_usd:g} --max-open {cfg.max_open} "
            f"--tp1-frac {cfg.tp1_frac} --tp1 {cfg.tp1_mult} --tp2 {cfg.tp2_mult}"
            + (f" --out-suffix {args.out_suffix}" if args.out_suffix else "")
        ),
        "```",
        "",
        f"JSON: `{out_json.relative_to(ROOT)}`",
        "",
    ]
    out_md.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {out_md}")
    print(f"Wrote {out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
