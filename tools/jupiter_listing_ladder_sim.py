#!/usr/bin/env python3
"""Paper research: first-listing ladder exits on Solana (Jupiter-routable pools).

Idea (user):
  - buy ~$10 near listing (first minutes)
  - sell fraction at +110% (2.1x entry)  [default 50%; also test 60%]
  - sell remaining at +210% (3.1x entry)

This is NOT a live sniper. It estimates whether the exit ladder would pay
if you got a fill near early price. Real first-second entry on Jupiter
needs private RPC / Jito and competes with many bots.

Data: DexScreener + GeckoTerminal minute OHLCV (paged to pool creation).
"""

from __future__ import annotations

import argparse
import json
import random
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
OUT_MD = ROOT / "freqtrade" / "RESULTS_jupiter_listing_ladder.md"
OUT_JSON = ROOT / "data" / "jupiter_listing_ladder.json"

HEADERS = {
    "Accept": "application/json",
    "User-Agent": "pacmet-listing-research/1.0",
}

SKIP_SYMBOLS = {"SOL", "WSOL", "USDC", "USDT", "USD1", "USDS", "DAI"}


@dataclass
class Ladder:
    buy_usd: float = 10.0
    tp1_mult: float = 2.1  # +110%
    tp2_mult: float = 3.1  # +210%
    tp1_frac: float = 0.5  # sell half at TP1
    stop_loss_mult: float = 0.0  # 0=off; 0.5 = candidate SL at −50%
    stop_no_growth: bool = False  # SL on close only if not bouncing
    stop_confirm_bars: int = 2  # consecutive dead closes below SL
    fee_pct: float = 1.0  # friction proxy % per side
    max_hold_min: int = 24 * 60
    entry_delay_min: int = 0
    min_age_hours: float = 1.0
    max_age_hours: float = 72.0


def get_json(url: str, params: dict | None = None, sleep: float = 0.2) -> dict | list:
    last_err: Exception | None = None
    for attempt in range(5):
        r = requests.get(url, params=params, headers=HEADERS, timeout=40)
        if r.status_code == 429:
            time.sleep(1.5 * (attempt + 1))
            last_err = requests.HTTPError("429")
            continue
        r.raise_for_status()
        time.sleep(sleep)
        return r.json()
    if last_err:
        raise last_err
    raise RuntimeError(f"failed GET {url}")


def _age_hours(created_ms: int, now_ms: float | None = None) -> float:
    now_ms = now_ms or (datetime.now(timezone.utc).timestamp() * 1000)
    return (now_ms - created_ms) / 3_600_000


def collect_candidates(limit: int = 60) -> list[dict]:
    """Recent DexScreener profiles/boosts (short window)."""
    rows: list[dict] = []
    seen: set[str] = set()
    sources = [
        "https://api.dexscreener.com/token-profiles/latest/v1",
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-boosts/top/v1",
    ]
    tokens: list[str] = []
    for url in sources:
        try:
            data = get_json(url, sleep=0.25)
        except Exception as e:
            print(f"  skip source {url}: {e}", flush=True)
            continue
        if not isinstance(data, list):
            continue
        for item in data:
            if item.get("chainId") != "solana":
                continue
            addr = item.get("tokenAddress")
            if addr and addr not in seen:
                seen.add(addr)
                tokens.append(addr)

    print(f"token addresses: {len(tokens)}", flush=True)
    now_ms = datetime.now(timezone.utc).timestamp() * 1000

    for addr in tokens[: limit * 2]:
        if len(rows) >= limit:
            break
        try:
            data = get_json(f"https://api.dexscreener.com/latest/dex/tokens/{addr}", sleep=0.22)
        except Exception:
            continue
        pairs = [p for p in (data.get("pairs") or []) if p.get("chainId") == "solana"]
        if not pairs:
            continue
        pairs.sort(key=lambda p: (p.get("liquidity") or {}).get("usd") or 0, reverse=True)
        best = pairs[0]
        created = best.get("pairCreatedAt")
        if not created:
            continue
        sym = (best.get("baseToken") or {}).get("symbol") or ""
        if sym.upper() in SKIP_SYMBOLS:
            continue
        age_h = _age_hours(created, now_ms)
        liq = (best.get("liquidity") or {}).get("usd") or 0
        rows.append(
            {
                "token": addr,
                "pair": best.get("pairAddress"),
                "dex": best.get("dexId"),
                "symbol": sym,
                "name": (best.get("baseToken") or {}).get("name"),
                "created_ms": created,
                "age_hours": round(age_h, 2),
                "liq_usd": liq,
                "quote": (best.get("quoteToken") or {}).get("symbol"),
                "url": best.get("url"),
                "source": "dex_profiles",
            }
        )
    return rows


def collect_month_candidates(days: int = 30, per_bucket: int = 28) -> list[dict]:
    """Harvest ~month of Solana new pools (biased: search/trending/profiles).

    Public APIs do not expose a clean archive of *all* launches; this mixes
    DexScreener search + profiles/boosts + Gecko pools/trending, then
    stratifies by age so older days are not drowned by last-hour noise.
    """
    now = datetime.now(timezone.utc)
    now_ms = now.timestamp() * 1000
    cutoff_ms = now_ms - days * 24 * 3_600_000
    cands: dict[str, dict] = {}

    queries = [
        "sol", "pump", "meme", "pepe", "dog", "cat", "ai", "trump", "elon", "moon",
        "inu", "bonk", "wif", "frog", "coin", "token", "based", "chad", "wojak",
        "doge", "shib", "baby", "king", "ape", "rich", "god", "bull", "bear",
    ]
    for q in queries:
        try:
            data = get_json(f"https://api.dexscreener.com/latest/dex/search?q={q}", sleep=0.22)
        except Exception:
            continue
        for p in data.get("pairs") or []:
            if p.get("chainId") != "solana":
                continue
            created = p.get("pairCreatedAt")
            addr = p.get("pairAddress")
            if not created or not addr or created < cutoff_ms or addr in cands:
                continue
            sym = (p.get("baseToken") or {}).get("symbol") or ""
            if sym.upper() in SKIP_SYMBOLS:
                continue
            liq = float(((p.get("liquidity") or {}).get("usd") or 0))
            if liq > 5_000_000:
                continue
            cands[addr] = {
                "token": (p.get("baseToken") or {}).get("address"),
                "pair": addr,
                "dex": p.get("dexId"),
                "symbol": sym,
                "name": (p.get("baseToken") or {}).get("name"),
                "created_ms": created,
                "age_hours": round(_age_hours(created, now_ms), 2),
                "liq_usd": liq,
                "quote": (p.get("quoteToken") or {}).get("symbol"),
                "url": p.get("url"),
                "source": "dex_search",
            }

    for url in [
        "https://api.dexscreener.com/token-profiles/latest/v1",
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-boosts/top/v1",
    ]:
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
                    sleep=0.28,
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
                sym = (p.get("baseToken") or {}).get("symbol") or ""
                if sym.upper() in SKIP_SYMBOLS:
                    continue
                liq = float(((p.get("liquidity") or {}).get("usd") or 0))
                if liq > 5_000_000:
                    continue
                cands[addr] = {
                    "token": (p.get("baseToken") or {}).get("address"),
                    "pair": addr,
                    "dex": p.get("dexId"),
                    "symbol": sym,
                    "name": (p.get("baseToken") or {}).get("name"),
                    "created_ms": created,
                    "age_hours": round(_age_hours(created, now_ms), 2),
                    "liq_usd": liq,
                    "quote": (p.get("quoteToken") or {}).get("symbol"),
                    "url": p.get("url"),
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
                sym = (attrs.get("name") or "").split(" / ")[0].strip()
                if sym.upper() in SKIP_SYMBOLS:
                    continue
                liq = float(attrs.get("reserve_in_usd") or 0)
                if liq > 5_000_000:
                    continue
                rel = ((item.get("relationships") or {}).get("base_token") or {}).get("data") or {}
                base_id = rel.get("id") or ""
                cands[addr] = {
                    "token": base_id.split("_", 1)[-1] if base_id else None,
                    "pair": addr,
                    "dex": attrs.get("dex_id") or "",
                    "symbol": sym,
                    "name": attrs.get("name"),
                    "created_ms": created_ms,
                    "age_hours": round(_age_hours(created_ms, now_ms), 2),
                    "liq_usd": liq,
                    "quote": None,
                    "url": None,
                    "source": f"gecko_{kind}",
                }

    all_rows = list(cands.values())
    print(f"month harvest raw: {len(all_rows)}", flush=True)

    # Stratify so older listings are represented.
    buckets = [
        (1, 24, per_bucket),       # 1h–1d
        (24, 72, per_bucket),      # 1–3d
        (72, 168, per_bucket),     # 3–7d
        (168, 336, per_bucket),    # 7–14d
        (336, days * 24, per_bucket + 4),  # 14–30d
    ]
    rng = random.Random(42)
    picked: list[dict] = []
    for lo, hi, n in buckets:
        pool = [r for r in all_rows if lo <= r["age_hours"] < hi and r.get("pair")]
        rng.shuffle(pool)
        # prefer pump / pumpswap / raydium / meteora
        pool.sort(
            key=lambda r: (
                0
                if any(x in (r.get("dex") or "").lower() for x in ("pump", "raydium", "meteora"))
                else 1,
                -float(r.get("liq_usd") or 0),
            )
        )
        take = pool[:n]
        print(f"  bucket {lo}-{hi}h: pool={len(pool)} take={len(take)}", flush=True)
        picked.extend(take)

    picked.sort(key=lambda r: r["created_ms"], reverse=True)
    return picked


def fetch_minute_ohlcv(
    pair: str,
    created_ms: int | None = None,
    max_hold_min: int = 1440,
    limit_per_page: int = 1000,
    max_pages: int = 6,
) -> list[list]:
    """Fetch minute OHLCV covering [create, create+max_hold], paging backward."""
    all_bars: dict[int, list] = {}
    created_ts = int(created_ms / 1000) if created_ms else None
    # Start at end of hold window so older pools don't page from "now".
    before: int | None = None
    if created_ts is not None:
        before = created_ts + max_hold_min * 60 + 600

    for _ in range(max_pages):
        params: dict = {"aggregate": 1, "limit": limit_per_page, "currency": "usd"}
        if before is not None:
            params["before_timestamp"] = before
        data = get_json(
            f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pair}/ohlcv/minute",
            params=params,
            sleep=0.4,
        )
        lst = ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        if not lst:
            break
        for row in lst:
            all_bars[int(row[0])] = row
        oldest = min(int(r[0]) for r in lst)
        if created_ts is not None and oldest <= created_ts + 120:
            break
        if before is not None and oldest >= before:
            break
        before = oldest
        if len(lst) < limit_per_page // 2 and created_ts is None:
            break

    bars = [all_bars[k] for k in sorted(all_bars)]
    if created_ts is not None and bars:
        end_ts = created_ts + max_hold_min * 60 + 120
        bars = [b for b in bars if created_ts - 60 <= int(b[0]) <= end_ts]
    return bars


def simulate(bars: list[list], cfg: Ladder) -> dict | None:
    if len(bars) < cfg.entry_delay_min + 3:
        return None
    entry_i = min(cfg.entry_delay_min, len(bars) - 1)
    entry = float(bars[entry_i][1])
    if entry <= 0:
        return None

    fee = cfg.fee_pct / 100.0
    spend = cfg.buy_usd
    tokens = (spend * (1 - fee)) / entry
    tp1 = entry * cfg.tp1_mult
    tp2 = entry * cfg.tp2_mult

    sold1 = False
    sold2 = False
    cash = 0.0
    rem = tokens
    exit_reason = "max_hold"
    peak = entry
    trough = entry
    hit_tp1_bar = None
    hit_tp2_bar = None
    rug = False
    entry_ts = int(bars[entry_i][0])
    exit_ts = int(bars[min(len(bars) - 1, entry_i + cfg.max_hold_min)][0])

    end_i = min(len(bars) - 1, entry_i + cfg.max_hold_min)
    sl = entry * cfg.stop_loss_mult if cfg.stop_loss_mult and cfg.stop_loss_mult > 0 else None
    prev_close = entry
    below_streak = 0
    for i in range(entry_i + 1, end_i + 1):
        _ts, _o, h, l, c, _v = bars[i]
        high, low, close = float(h), float(l), float(c)
        peak = max(peak, high)
        trough = min(trough, low)

        # Take profit first on this bar (prefer realizing +TP over wick SL)
        if not sold1 and high >= tp1:
            qty = tokens * cfg.tp1_frac
            cash += qty * tp1 * (1 - fee)
            rem -= qty
            sold1 = True
            hit_tp1_bar = i - entry_i
            if rem <= 1e-18:
                exit_reason = "tp1"
                exit_ts = int(_ts)
                break
        if sold1 and not sold2 and rem > 1e-18 and high >= tp2:
            cash += rem * tp2 * (1 - fee)
            rem = 0
            sold2 = True
            hit_tp2_bar = i - entry_i
            exit_reason = "tp2"
            exit_ts = int(_ts)
            break

        if low <= entry * 0.05:
            if rem > 0:
                cash += rem * close * (1 - fee)
                rem = 0
            exit_reason = "rug"
            rug = True
            exit_ts = int(_ts)
            break

        if sl is not None and rem > 1e-18:
            if cfg.stop_no_growth:
                # Confirmed dead: mark(close) already ≤ SL and not growing
                if close <= sl:
                    growing = close > prev_close * 1.02
                    below_streak = 0 if growing else below_streak + 1
                    need = max(1, int(cfg.stop_confirm_bars))
                    if below_streak >= need:
                        cash += rem * close * (1 - fee)
                        rem = 0
                        exit_reason = "stop_loss"
                        exit_ts = int(_ts)
                        break
                else:
                    below_streak = 0
            elif low <= sl:
                cash += rem * sl * (1 - fee)
                rem = 0
                exit_reason = "stop_loss"
                exit_ts = int(_ts)
                break

        prev_close = close

    if rem > 0:
        last_close = float(bars[end_i][4])
        cash += rem * last_close * (1 - fee)
        rem = 0
        exit_ts = int(bars[end_i][0])
        if sold1 and not sold2:
            exit_reason = "tp1_then_flat"
        elif not sold1:
            exit_reason = "max_hold_no_tp"

    pnl = cash - spend
    return {
        "entry": entry,
        "peak_mult": peak / entry,
        "trough_mult": trough / entry,
        "pnl_usd": round(pnl, 4),
        "pnl_pct": round(100 * pnl / spend, 2),
        "hit_tp1": sold1,
        "hit_tp2": sold2,
        "hit_tp1_min": hit_tp1_bar,
        "hit_tp2_min": hit_tp2_bar,
        "exit_reason": exit_reason,
        "rug": rug,
        "bars": end_i - entry_i + 1,
        "final_usd": round(cash, 4),
        "entry_ts": entry_ts,
        "exit_ts": exit_ts,
    }


def capital_stats(results: list[dict], buy_usd: float) -> dict:
    """Rough concurrent capital from overlapping [entry_ts, exit_ts]."""
    events: list[tuple[int, int]] = []
    for r in results:
        a, b = r.get("entry_ts"), r.get("exit_ts")
        if a is None or b is None:
            continue
        events.append((int(a), +1))
        events.append((int(b), -1))
    if not events:
        return {"peak_concurrent": 0, "peak_capital_usd": 0.0, "all_parallel_usd": buy_usd * len(results)}
    events.sort(key=lambda x: (x[0], x[1]))
    cur = peak = 0
    for _, d in events:
        cur += d
        peak = max(peak, cur)
    return {
        "peak_concurrent": peak,
        "peak_capital_usd": round(peak * buy_usd, 2),
        "all_parallel_usd": round(buy_usd * len(results), 2),
    }


def run_batch(
    cands: list[dict],
    cfg: Ladder,
    extra_fracs: list[float] | None = None,
) -> tuple[list[dict], dict[float, list[dict]]]:
    """Simulate primary cfg; optionally other tp1_frac on the same OHLCV."""
    results: list[dict] = []
    by_frac: dict[float, list[dict]] = {cfg.tp1_frac: results}
    for f in extra_fracs or []:
        by_frac.setdefault(f, [])

    for i, c in enumerate(cands):
        print(
            f"[{i+1}/{len(cands)}] {c.get('symbol')} {c.get('dex')} age={c.get('age_hours')}h src={c.get('source')}",
            flush=True,
        )
        try:
            bars = fetch_minute_ohlcv(
                c["pair"],
                created_ms=c.get("created_ms"),
                max_hold_min=cfg.max_hold_min,
            )
        except Exception as e:
            print(f"  ohlcv fail: {e}", flush=True)
            continue
        if len(bars) < 5:
            print(f"  skip: few bars ({len(bars)})", flush=True)
            continue
        if c.get("created_ms"):
            lag_min = (int(bars[0][0]) - int(c["created_ms"] / 1000)) / 60.0
            if lag_min > 15:
                print(f"  skip: first bar {lag_min:.0f}m after create", flush=True)
                continue

        for frac, bucket in by_frac.items():
            scfg = cfg if abs(frac - cfg.tp1_frac) < 1e-12 else Ladder(**{**asdict(cfg), "tp1_frac": frac})
            sim = simulate(bars, scfg)
            if not sim:
                continue
            row = {**c, **sim, "bars_n": len(bars), "tp1_frac": frac}
            bucket.append(row)
            if abs(frac - cfg.tp1_frac) < 1e-12:
                print(
                    f"  bars={len(bars)} peak={sim['peak_mult']:.2f}x pnl={sim['pnl_pct']}% "
                    f"tp1={sim['hit_tp1']} tp2={sim['hit_tp2']} exit={sim['exit_reason']}",
                    flush=True,
                )
    return results, by_frac


def summarize(results: list[dict], cfg: Ladder) -> dict:
    n = len(results)
    wins = sum(1 for r in results if r["pnl_usd"] > 0)
    pnls = sorted(r["pnl_usd"] for r in results)
    avg = sum(pnls) / n
    med = pnls[n // 2]
    total = sum(pnls)
    cap = capital_stats(results, cfg.buy_usd)
    by_bucket = {}
    for r in results:
        ah = r.get("age_hours") or 0
        if ah < 24:
            b = "0-1d"
        elif ah < 72:
            b = "1-3d"
        elif ah < 168:
            b = "3-7d"
        elif ah < 336:
            b = "7-14d"
        else:
            b = "14-30d"
        by_bucket.setdefault(b, []).append(r)
    bucket_stats = {
        k: {
            "n": len(v),
            "win_rate": round(100 * sum(1 for x in v if x["pnl_usd"] > 0) / len(v), 1),
            "avg_pnl_usd": round(sum(x["pnl_usd"] for x in v) / len(v), 4),
            "total_pnl_usd": round(sum(x["pnl_usd"] for x in v), 4),
        }
        for k, v in by_bucket.items()
    }
    return {
        "trades": n,
        "win_rate": round(100 * wins / n, 1),
        "avg_pnl_usd": round(avg, 4),
        "median_pnl_usd": round(med, 4),
        "total_pnl_usd": round(total, 4),
        "tp1_hit_rate": round(100 * sum(1 for r in results if r["hit_tp1"]) / n, 1),
        "tp2_hit_rate": round(100 * sum(1 for r in results if r["hit_tp2"]) / n, 1),
        "rug_rate": round(100 * sum(1 for r in results if r["rug"]) / n, 1),
        "expectancy_usd_per_trade": round(avg, 4),
        "capital": cap,
        "by_age_bucket": bucket_stats,
    }


def write_report(payload: dict, cfg: Ladder, variants: dict[str, dict] | None = None) -> None:
    results = payload["rows"]
    n = len(results)
    by_pnl = sorted(results, key=lambda r: r["pnl_usd"], reverse=True)
    s = payload["summary"]
    lines = [
        "# Jupiter / Solana first-listing ladder — paper research",
        "",
        f"**Not live sniping.** Simulates: buy `${cfg.buy_usd:g}` near listing, sell "
        f"**{cfg.tp1_frac:.0%} at +110% ({cfg.tp1_mult}x)**, rest at **+210% ({cfg.tp2_mult}x)**.",
        "",
        "Jupiter is a router — “listing” = new pool on Pump/Raydium/etc that Jupiter can swap.",
        "Entry assumed at early minute-bar open (optimistic vs real first-second competition).",
        "",
        f"As of `{payload['asof']}` · window **~{payload.get('days', 3)}d stratified** · "
        f"fee/slip proxy **{cfg.fee_pct}%** per side · max hold **{cfg.max_hold_min}m** · "
        f"entry delay **{cfg.entry_delay_min}m** · tp1_frac **{cfg.tp1_frac}**.",
        "",
        "## Summary",
        "",
        "| metric | value |",
        "|---|---:|",
        f"| samples | {n} |",
        f"| win rate | {s['win_rate']}% |",
        f"| avg PnL / trade | ${s['avg_pnl_usd']} |",
        f"| median PnL | ${s['median_pnl_usd']} |",
        f"| total PnL (Σ ${cfg.buy_usd:g} tickets) | ${s['total_pnl_usd']} |",
        f"| hit TP1 (+110%) | {s['tp1_hit_rate']}% |",
        f"| hit TP2 (+210%) | {s['tp2_hit_rate']}% |",
        f"| rug-like (−95%) | {s['rug_rate']}% |",
        f"| peak concurrent tickets | {s['capital']['peak_concurrent']} |",
        f"| peak capital (overlap) | ${s['capital']['peak_capital_usd']} |",
        f"| all-parallel capital | ${s['capital']['all_parallel_usd']} |",
        "",
        "### By age bucket (listing age at sample time)",
        "",
        "| bucket | n | win% | avg $ | total $ |",
        "|---|---:|---:|---:|---:|",
    ]
    for k in ("0-1d", "1-3d", "3-7d", "7-14d", "14-30d"):
        b = s.get("by_age_bucket", {}).get(k)
        if not b:
            continue
        lines.append(
            f"| {k} | {b['n']} | {b['win_rate']} | {b['avg_pnl_usd']} | {b['total_pnl_usd']} |"
        )

    if variants:
        lines += [
            "",
            "## Ladder variants (same sample)",
            "",
            "| variant | win% | avg $ | median $ | total $ | tp1% | tp2% |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for name, vs in variants.items():
            lines.append(
                f"| {name} | {vs['win_rate']} | {vs['avg_pnl_usd']} | {vs['median_pnl_usd']} | "
                f"{vs['total_pnl_usd']} | {vs['tp1_hit_rate']} | {vs['tp2_hit_rate']} |"
            )

    lines += [
        "",
        "## Best / worst (by $ PnL)",
        "",
        "| symbol | dex | age_h | peak | pnl% | exit |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in by_pnl[:10]:
        lines.append(
            f"| {r.get('symbol')} | {r.get('dex')} | {r.get('age_hours')} | {r['peak_mult']:.2f}x | "
            f"{r['pnl_pct']} | {r['exit_reason']} |"
        )
    lines += [
        "",
        "| symbol | dex | age_h | peak | pnl% | exit |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in by_pnl[-8:]:
        lines.append(
            f"| {r.get('symbol')} | {r.get('dex')} | {r.get('age_hours')} | {r['peak_mult']:.2f}x | "
            f"{r['pnl_pct']} | {r['exit_reason']} |"
        )

    lines += [
        "",
        "## GitHub landscape (similar projects)",
        "",
        "| project | stars | note |",
        "|---|---:|---|",
        "| [cutupdev/Solana-Raydium-Sniper-Bot](https://github.com/cutupdev/Solana-Raydium-Sniper-Bot) | ~200 | Raydium launchlab/amm rust sniper |",
        "| [leionion/solana-new-pair-sniper-jupiter-v6](https://github.com/leionion/solana-new-pair-sniper-jupiter-v6) | — | new pair → Jupiter V6 |",
        "| [yuto-kazuma/solana-sniper-bot](https://github.com/yuto-kazuma/solana-sniper-bot) | — | Yellowstone gRPC + Jupiter exits |",
        "| [happylifedev/Solana-Auto-Sniper-Bot](https://github.com/happylifedev/Solana-Auto-Sniper-Bot) | — | Pump/Raydium + TP/SL |",
        "",
        "Many “Jupiter sniper” repos are empty, paid, or spam. Real edge needs **paid RPC + speed**, not just the TP ladder.",
        "",
        "## Reproduce",
        "",
        "```bash",
        "python3 tools/jupiter_listing_ladder_sim.py --days 30 --limit 140 --buy-usd 10 --tp1 2.1 --tp2 3.1",
        "python3 tools/jupiter_listing_ladder_sim.py --days 30 --limit 140 --tp1-frac 0.6",
        "```",
        "",
        f"JSON: `{OUT_JSON.relative_to(ROOT)}`",
        "",
        "## Caveats",
        "",
        "1. Entry price is optimistic (not competing in the same block as snipers).",
        "2. Minute bars miss sub-minute wicks; TP fills assumed on touch.",
        "3. Month sample = Dex search + profiles/boosts + Gecko trending/pools — **survivorship / promo biased**, not every mint.",
        "4. Pump.fun public coin API only exposes ~1h history; true blind archive needs paid indexers.",
        "5. Jupiter routes swaps; listing itself is pool creation on Pump/Raydium/Meteora.",
        "6. No live trading / no private keys in this tool.",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--days", type=int, default=0, help="If >0, harvest ~N days stratified sample")
    ap.add_argument("--per-bucket", type=int, default=28)
    ap.add_argument("--buy-usd", type=float, default=10.0)
    ap.add_argument("--tp1", type=float, default=2.1)
    ap.add_argument("--tp2", type=float, default=3.1)
    ap.add_argument("--tp1-frac", type=float, default=0.5)
    ap.add_argument("--entry-delay", type=int, default=0)
    ap.add_argument("--fee-pct", type=float, default=1.0)
    ap.add_argument("--compare-fracs", type=str, default="", help="e.g. 0.5,0.6 to compare ladders")
    ap.add_argument("--candidates-file", type=str, default="", help="Optional JSON list of candidates")
    args = ap.parse_args()

    max_age = float(args.days * 24) if args.days > 0 else 72.0
    cfg = Ladder(
        buy_usd=args.buy_usd,
        tp1_mult=args.tp1,
        tp2_mult=args.tp2,
        tp1_frac=args.tp1_frac,
        entry_delay_min=args.entry_delay,
        fee_pct=args.fee_pct,
        max_age_hours=max_age,
        min_age_hours=1.0 if args.days > 0 else 1.0,
    )

    if args.candidates_file:
        raw = json.loads(Path(args.candidates_file).read_text(encoding="utf-8"))
        cands = []
        now_ms = datetime.now(timezone.utc).timestamp() * 1000
        for r in raw:
            pair = r.get("pair") or r.get("pair_address")
            created = r.get("created_ms")
            if not pair or not created:
                continue
            sym = r.get("symbol") or ""
            if str(sym).upper() in SKIP_SYMBOLS:
                continue
            age_h = _age_hours(int(created), now_ms)
            if age_h > cfg.max_age_hours or age_h < cfg.min_age_hours:
                continue
            cands.append(
                {
                    "token": r.get("token") or r.get("base_token"),
                    "pair": pair,
                    "dex": r.get("dex"),
                    "symbol": sym,
                    "name": r.get("name"),
                    "created_ms": int(created),
                    "age_hours": round(age_h, 2),
                    "liq_usd": r.get("liq_usd") or 0,
                    "quote": r.get("quote"),
                    "url": r.get("url"),
                    "source": r.get("source") or "file",
                }
            )
        cands = cands[: args.limit]
        print(f"Loaded {len(cands)} from file", flush=True)
    elif args.days > 0:
        print(f"Collecting ~{args.days}d stratified Solana launch candidates…", flush=True)
        cands = collect_month_candidates(days=args.days, per_bucket=args.per_bucket)
        cands = cands[: args.limit]
    else:
        print("Collecting Solana launch candidates…", flush=True)
        cands = collect_candidates(limit=args.limit)
        cands = [
            c
            for c in cands
            if cfg.min_age_hours <= c["age_hours"] <= cfg.max_age_hours and c.get("pair")
        ]

    print(f"candidates to simulate: {len(cands)}", flush=True)
    extra_fracs: list[float] = []
    if args.compare_fracs.strip():
        extra_fracs = [
            float(x)
            for x in args.compare_fracs.split(",")
            if x.strip() and abs(float(x) - cfg.tp1_frac) > 1e-12
        ]
    results, by_frac = run_batch(cands, cfg, extra_fracs=extra_fracs)
    if not results:
        print("No results")
        return 1

    summary = summarize(results, cfg)
    variants_out: dict[str, dict] = {}
    if by_frac and (extra_fracs or args.compare_fracs.strip()):
        for frac, rows in sorted(by_frac.items(), key=lambda kv: kv[0]):
            if not rows:
                continue
            scfg = Ladder(**{**asdict(cfg), "tp1_frac": frac})
            variants_out[f"tp1_frac={frac}"] = summarize(rows, scfg)

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "asof": datetime.now(timezone.utc).isoformat(),
        "days": args.days or None,
        "config": asdict(cfg),
        "n": len(results),
        "summary": summary,
        "variants": variants_out,
        "rows": results,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    write_report(payload, cfg, variants=variants_out or None)

    print("\n=== SUMMARY ===")
    print(json.dumps(summary, indent=2))
    if variants_out:
        print("\n=== VARIANTS ===")
        print(json.dumps(variants_out, indent=2))
    print(f"Wrote {OUT_MD}")
    print(f"Wrote {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
