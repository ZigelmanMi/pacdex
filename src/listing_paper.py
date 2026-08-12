"""Solana first-listing ladder — paper watcher (no real swaps).

Polls DexScreener / Gecko for fresh Solana pools, opens $N paper tickets,
exits with TP ladder (+110% / +210%). Entry is when the scanner *sees* the
pair (not block-0 sniping).
"""

from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "data" / "listing_paper_state.json"

HEADERS = {
    "Accept": "application/json",
    "User-Agent": "pacmet-listing-paper/1.0",
}
SKIP_SYMBOLS = {"SOL", "WSOL", "USDC", "USDT", "USD1", "USDS", "DAI"}
SOL_QUOTES = {"SOL", "WSOL"}


@dataclass
class ListingConfig:
    starting_cash: float = 50.0
    buy_usd: float = 10.0
    tp1_mult: float = 1.6  # +60% full take-profit
    tp2_mult: float = 1.6  # unused when tp1_frac=1
    tp1_frac: float = 1.0  # sell 100% at TP1
    stop_loss_mult: float = 0.35  # candidate SL when mark ≤ 35% of entry
    stop_no_growth: bool = True  # only SL if mark is not bouncing up
    stop_confirm_steps: int = 4  # need N scans below SL without growth
    stop_min_hold_min: float = 12.0  # no SL before this hold (rug still active)
    fee_pct: float = 1.0
    max_hold_min: int = 90  # listing heat is short-lived
    time_stop_min: float = 45.0  # cut if still weak by then
    time_stop_min_mult: float = 1.15  # need ≥+15% peak by time_stop
    max_open: int = 5
    max_entry_age_min: int = 10  # late leftovers (12m+) underperformed live
    min_confirm_age_min: float = 3.0  # join early heat before the full 5m spike finishes
    min_vol_5m_usd: float = 5_000.0  # USD volume in first ~5m from create
    min_early_mult: float = 2.5  # create→peak heat; skip weak 2.0–2.4 spikes
    # Entry timing: avoid buying the tip after heat already printed.
    max_mark_vs_create: float = 3.0  # mark/create_open; 0=off
    max_entry_vs_peak: float = 0.85  # mark/(create*heat); require dip vs early peak; 0=off
    min_liq_usd: float = 0.0  # volume filter is primary; pumpfun often shows ~0 liq
    max_liq_usd: float = 500_000.0


@dataclass
class ListingState:
    mode: str = "listing_paper"
    cash: float = 200.0
    starting_cash: float = 200.0
    created_at: str = ""
    updated_at: str = ""
    trading_paused: bool = False
    positions: list[dict] = field(default_factory=list)
    closed_trades: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    seen_pairs: list[str] = field(default_factory=list)
    config: dict = field(default_factory=dict)
    last_scan: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_ms() -> float:
    return datetime.now(timezone.utc).timestamp() * 1000


@contextmanager
def _state_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        if sys.platform != "win32":
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if sys.platform != "win32":
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_state(path: Path | None = None) -> ListingState | None:
    path = path or STATE_PATH
    if not path.exists():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    allowed = set(ListingState.__dataclass_fields__.keys())
    return ListingState(**{k: v for k, v in raw.items() if k in allowed})


def save_state(state: ListingState, path: Path | None = None) -> None:
    path = path or STATE_PATH
    state.updated_at = _now()
    _atomic_write(path, state.to_dict())


def _push_event(state: ListingState, etype: str, msg: str) -> None:
    state.events.append({"ts": _now(), "type": etype, "msg": msg})
    state.events = state.events[-200:]


def init_listing(
    cfg: ListingConfig | None = None,
    path: Path | None = None,
    force: bool = False,
    *,
    _holding_lock: bool = False,
) -> ListingState:
    path = path or STATE_PATH

    def _do() -> ListingState:
        if path.exists() and not force:
            st = load_state(path)
            if st is not None:
                return st
        cfg_local = cfg or ListingConfig()
        state = ListingState(
            cash=cfg_local.starting_cash,
            starting_cash=cfg_local.starting_cash,
            created_at=_now(),
            updated_at=_now(),
            config=asdict(cfg_local),
        )
        _push_event(
            state,
            "init",
            f"listing paper ${cfg_local.starting_cash:g} · ticket ${cfg_local.buy_usd:g} · "
            f"{cfg_local.tp1_frac:.0%}@{cfg_local.tp1_mult}x"
            + (f" + rest@{cfg_local.tp2_mult}x" if cfg_local.tp1_frac < 1.0 - 1e-12 else "")
            + (
                f" · SL@{cfg_local.stop_loss_mult:g}x"
                + (" no-growth" if cfg_local.stop_no_growth else "")
                if cfg_local.stop_loss_mult > 0
                else ""
            ),
        )
        save_state(state, path)
        return state

    if _holding_lock:
        return _do()
    with _state_lock(path):
        return _do()


def _cfg_from_state(state: ListingState) -> ListingConfig:
    raw = state.config or {}
    allowed = set(ListingConfig.__dataclass_fields__.keys())
    return ListingConfig(**{k: v for k, v in raw.items() if k in allowed})


def set_trading_paused(paused: bool, path: Path | None = None) -> ListingState:
    path = path or STATE_PATH
    with _state_lock(path):
        state = load_state(path) or init_listing(path=path, _holding_lock=True)
        state.trading_paused = paused
        _push_event(state, "pause" if paused else "resume", "пауза" if paused else "старт")
        save_state(state, path)
        return state


def get_json(url: str, params: dict | None = None, sleep: float = 0.15) -> dict | list:
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=25)
            if r.status_code == 429:
                time.sleep(1.2 * (attempt + 1))
                last_err = requests.HTTPError("429")
                continue
            r.raise_for_status()
            time.sleep(sleep)
            return r.json()
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"GET failed {url}: {last_err}")


def discover_candidates(max_entry_age_min: int = 60) -> list[dict]:
    """Fresh Solana pairs from Dex profiles/boosts + Gecko new_pools."""
    now_ms = _now_ms()
    cutoff_ms = now_ms - max_entry_age_min * 60_000
    out: dict[str, dict] = {}

    tokens: list[str] = []
    seen_tok: set[str] = set()
    for url in (
        "https://api.dexscreener.com/token-profiles/latest/v1",
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-boosts/top/v1",
    ):
        try:
            data = get_json(url, sleep=0.2)
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        for item in data:
            if item.get("chainId") != "solana":
                continue
            addr = item.get("tokenAddress")
            if addr and addr not in seen_tok:
                seen_tok.add(addr)
                tokens.append(addr)

    for i in range(0, len(tokens), 30):
        batch = tokens[i : i + 30]
        try:
            data = get_json(
                "https://api.dexscreener.com/latest/dex/tokens/" + ",".join(batch),
                sleep=0.22,
            )
        except Exception:
            continue
        for p in data.get("pairs") or []:
            row = _normalize_dex_pair(p, now_ms, cutoff_ms)
            if row:
                out[row["pair"]] = row

    try:
        data = get_json(
            "https://api.geckoterminal.com/api/v2/networks/solana/new_pools",
            params={"page": 1},
            sleep=0.3,
        )
        for item in data.get("data") or []:
            attrs = item.get("attributes") or {}
            addr = attrs.get("address")
            created_s = attrs.get("pool_created_at")
            if not addr or not created_s or addr in out:
                continue
            created = datetime.fromisoformat(created_s.replace("Z", "+00:00"))
            created_ms = int(created.timestamp() * 1000)
            if created_ms < cutoff_ms:
                continue
            name = attrs.get("name") or ""
            # Expect "TOKEN / SOL" style names from Gecko.
            parts = [x.strip() for x in name.split("/")]
            sym = parts[0] if parts else ""
            quote = parts[1].upper() if len(parts) > 1 else ""
            if sym.upper() in SKIP_SYMBOLS:
                continue
            if quote and quote not in SOL_QUOTES:
                continue
            if not quote:
                # no parseable quote — skip rather than guess
                continue
            price = float(attrs.get("base_token_price_usd") or 0)
            liq = float(attrs.get("reserve_in_usd") or 0)
            if price <= 0:
                continue
            base_id = (
                ((item.get("relationships") or {}).get("base_token") or {}).get("data") or {}
            ).get("id") or ""
            token = base_id.split("_", 1)[-1] if base_id else None
            vol_usd = attrs.get("volume_usd") or {}
            vol_m5 = float(vol_usd.get("m5") or 0) if isinstance(vol_usd, dict) else 0.0
            out[addr] = {
                "pair": addr,
                "token": token,
                "symbol": sym,
                "quote": quote,
                "dex": attrs.get("dex_id") or "gecko",
                "created_ms": created_ms,
                "age_min": round((now_ms - created_ms) / 60_000, 2),
                "price": price,
                "liq_usd": liq,
                "vol_m5_usd": vol_m5,
                "url": None,
                "source": "gecko_new_pools",
            }
    except Exception:
        pass

    rows = sorted(out.values(), key=lambda r: r["created_ms"], reverse=True)
    return rows


def _normalize_dex_pair(p: dict, now_ms: float, cutoff_ms: float) -> dict | None:
    if p.get("chainId") != "solana":
        return None
    created = p.get("pairCreatedAt")
    pair = p.get("pairAddress")
    if not created or not pair or created < cutoff_ms:
        return None
    sym = (p.get("baseToken") or {}).get("symbol") or ""
    quote = ((p.get("quoteToken") or {}).get("symbol") or "").upper()
    if sym.upper() in SKIP_SYMBOLS:
        return None
    if quote not in SOL_QUOTES:
        return None
    try:
        price = float(p.get("priceUsd") or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    liq = float(((p.get("liquidity") or {}).get("usd") or 0))
    vol = p.get("volume") or {}
    vol_m5 = float(vol.get("m5") or 0)
    return {
        "pair": pair,
        "token": (p.get("baseToken") or {}).get("address"),
        "symbol": sym,
        "quote": quote,
        "dex": p.get("dexId"),
        "created_ms": int(created),
        "age_min": round((now_ms - created) / 60_000, 2),
        "price": price,
        "liq_usd": liq,
        "vol_m5_usd": vol_m5,
        "url": p.get("url"),
        "source": "dex",
    }


def measure_early_activity(pair: str, created_ms: int, window_min: int = 5) -> dict | None:
    """Sum USD volume + peak multiple over first window_min from pool create."""
    created_ts = int(created_ms / 1000)
    before = created_ts + window_min * 60 + 180
    bars: dict[int, list] = {}
    for _ in range(3):
        try:
            data = get_json(
                f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pair}/ohlcv/minute",
                params={
                    "aggregate": 1,
                    "limit": 200,
                    "currency": "usd",
                    "before_timestamp": before,
                },
                sleep=0.3,
            )
        except Exception:
            break
        lst = ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        if not lst:
            break
        for row in lst:
            bars[int(row[0])] = row
        oldest = min(int(r[0]) for r in lst)
        if oldest <= created_ts + 60:
            break
        before = oldest

    seq = [bars[k] for k in sorted(bars) if k >= created_ts - 60]
    end_ts = created_ts + window_min * 60
    seq = [b for b in seq if int(b[0]) <= end_ts + 30]
    if len(seq) < 2:
        return None
    entry = float(seq[0][1])
    if entry <= 0:
        return None
    peak = max(float(b[2]) for b in seq)
    vol = sum(float(b[5] or 0) for b in seq)
    last = float(seq[-1][4] or seq[-1][1] or 0)
    return {
        "create_open": entry,
        "last_close": last,
        "peak_mult": peak / entry,
        "vol_usd": vol,
        "bars": len(seq),
    }


def evaluate_entry_timing(
    cfg: ListingConfig,
    *,
    mark: float,
    create_open: float,
    early_mult: float,
) -> tuple[bool, str, dict]:
    """Reject late chase / tip buys. Pure helper for filter + unit tests."""
    metrics: dict = {}
    if create_open <= 0 or mark <= 0 or early_mult <= 0:
        return False, "bad_timing_inputs", metrics
    mark_vs_create = mark / create_open
    early_peak = create_open * early_mult
    entry_vs_peak = mark / early_peak
    metrics["mark_vs_create"] = round(mark_vs_create, 4)
    metrics["entry_vs_peak"] = round(entry_vs_peak, 4)
    max_chase = float(getattr(cfg, "max_mark_vs_create", 0) or 0)
    if max_chase > 0 and mark_vs_create > max_chase:
        return False, "chase_high", metrics
    max_vs_peak = float(getattr(cfg, "max_entry_vs_peak", 0) or 0)
    if max_vs_peak > 0 and entry_vs_peak > max_vs_peak:
        return False, "near_peak", metrics
    return True, "ok", metrics


def passes_early_filter(cand: dict, cfg: ListingConfig) -> tuple[bool, str, dict]:
    """Return (ok, reason, metrics). Young pools are deferred (not rejected).

    early_mult / vol_5m are measured from pool *create* (to spot rockets).
    Entry price is the *current* market price when the filter passes — not create open.
    Waiting for a full 10x then buying at the top is not the goal; we confirm early
    heat (vol + min_early_mult), require a dip vs that heat, and join at mark.
    """
    age = float(cand.get("age_min") or 0)
    if age < cfg.min_confirm_age_min:
        return False, "too_young", {"age_min": age}
    if age > cfg.max_entry_age_min:
        return False, "too_old", {"age_min": age}

    metrics: dict = {
        "age_min": age,
        "liq_usd": float(cand.get("liq_usd") or 0),
        "api_vol_m5": float(cand.get("vol_m5_usd") or 0),
    }
    liq = metrics["liq_usd"]
    if liq > cfg.max_liq_usd:
        return False, "liq_high", metrics
    if cfg.min_liq_usd > 0 and liq < cfg.min_liq_usd:
        return False, "liq_low", metrics

    early = None
    if cand.get("created_ms"):
        early = measure_early_activity(cand["pair"], int(cand["created_ms"]), window_min=5)
    if early:
        metrics.update(
            {
                "vol_5m": early["vol_usd"],
                "early_mult": early["peak_mult"],
                "early_bars": early["bars"],
                "create_open": early["create_open"],
            }
        )
        vol = early["vol_usd"]
        mult = early["peak_mult"]
    else:
        # Fallback to API m5 volume; cannot confirm momentum → reject.
        vol = metrics["api_vol_m5"]
        mult = 0.0
        metrics["vol_5m"] = vol
        metrics["early_mult"] = None
        if vol < cfg.min_vol_5m_usd:
            return False, "no_ohlcv_low_vol", metrics
        return False, "no_ohlcv_no_mult", metrics

    if vol < cfg.min_vol_5m_usd:
        return False, "low_vol", metrics
    if mult < cfg.min_early_mult:
        return False, "low_momentum", metrics

    # Honest paper fill: current mark when we decide to enter.
    mark = fetch_pair_price(cand["pair"]) or float(cand.get("price") or 0) or early.get("last_close")
    if not mark or mark <= 0:
        return False, "no_mark", metrics
    cand["price"] = float(mark)
    metrics["entry_mark"] = float(mark)
    ok_t, reason_t, timing = evaluate_entry_timing(
        cfg,
        mark=float(mark),
        create_open=float(early["create_open"]),
        early_mult=float(mult),
    )
    metrics.update(timing)
    if not ok_t:
        return False, reason_t, metrics
    return True, "ok", metrics


def fetch_pair_price(pair: str) -> float | None:
    try:
        data = get_json(
            f"https://api.dexscreener.com/latest/dex/pairs/solana/{pair}",
            sleep=0.18,
        )
        pairs = data.get("pairs") or []
        if not pairs:
            return None
        return float(pairs[0].get("priceUsd") or 0) or None
    except Exception:
        pass
    try:
        data = get_json(
            f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pair}",
            sleep=0.25,
        )
        price = float(((data.get("data") or {}).get("attributes") or {}).get("base_token_price_usd") or 0)
        return price or None
    except Exception:
        return None


def _mark_to_market(pos: dict, price: float, cfg: ListingConfig) -> None:
    fee = cfg.fee_pct / 100.0
    rem = float(pos.get("tokens_rem") or 0)
    cash_part = float(pos.get("realized_usd") or 0)
    mtm = cash_part + rem * price * (1 - fee)
    pos["mark"] = price
    pos["unrealized_pnl"] = round(mtm - cfg.buy_usd, 4)
    pos["mult"] = round(price / float(pos["entry"]), 4) if pos.get("entry") else None


def _open_ticket(
    state: ListingState,
    cfg: ListingConfig,
    cand: dict,
    metrics: dict | None = None,
) -> dict | None:
    if state.cash < cfg.buy_usd:
        return None
    if len(state.positions) >= cfg.max_open:
        return None
    liq = float(cand.get("liq_usd") or 0)
    if liq > cfg.max_liq_usd:
        return None
    if cfg.min_liq_usd > 0 and liq < cfg.min_liq_usd:
        return None
    entry = float(cand["price"])
    fee = cfg.fee_pct / 100.0
    tokens = (cfg.buy_usd * (1 - fee)) / entry
    state.cash = round(state.cash - cfg.buy_usd, 6)
    metrics = metrics or {}
    pos = {
        "id": f"{cand['pair'][:8]}-{int(time.time())}",
        "pair": cand["pair"],
        "token": cand.get("token"),
        "symbol": cand.get("symbol"),
        "quote": cand.get("quote") or "SOL",
        "dex": cand.get("dex"),
        "url": cand.get("url"),
        "entry": entry,
        "entry_ts": _now(),
        "created_ms": cand.get("created_ms"),
        "age_min_at_entry": cand.get("age_min"),
        "vol_5m_at_entry": metrics.get("vol_5m"),
        "early_mult_at_entry": metrics.get("early_mult"),
        "tokens_total": tokens,
        "tokens_rem": tokens,
        "tp1_done": False,
        "tp2_done": False,
        "realized_usd": 0.0,
        "mark": entry,
        "unrealized_pnl": round(-cfg.buy_usd * fee, 4),
        "mult": 1.0,
        "source": cand.get("source"),
    }
    state.positions.append(pos)
    _push_event(
        state,
        "open",
        f"{pos['symbol']} @{entry:.8g} age={pos['age_min_at_entry']}m "
        f"vol5=${metrics.get('vol_5m', 0):.0f} heat={metrics.get('early_mult', 0):.2f}x "
        f"mark/create={metrics.get('mark_vs_create', '?')} "
        f"dex={pos['dex']} ${cfg.buy_usd:g}",
    )
    return pos


def _close_remainder(state: ListingState, cfg: ListingConfig, pos: dict, price: float, reason: str) -> None:
    fee = cfg.fee_pct / 100.0
    rem = float(pos.get("tokens_rem") or 0)
    if rem > 0:
        state.cash = round(state.cash + rem * price * (1 - fee), 6)
        pos["realized_usd"] = float(pos.get("realized_usd") or 0) + rem * price * (1 - fee)
        pos["tokens_rem"] = 0.0
    pnl = round(float(pos["realized_usd"]) - cfg.buy_usd, 4)
    trade = {
        "id": pos["id"],
        "pair": pos["pair"],
        "symbol": pos.get("symbol"),
        "dex": pos.get("dex"),
        "entry": pos["entry"],
        "exit_price": price,
        "pnl": pnl,
        "pnl_pct": round(100 * pnl / cfg.buy_usd, 2),
        "reason": reason,
        "entry_ts": pos.get("entry_ts"),
        "exit_ts": _now(),
        "tp1_done": pos.get("tp1_done"),
        "tp2_done": pos.get("tp2_done"),
        "peak_mult": pos.get("mult"),
    }
    state.closed_trades.append(trade)
    state.closed_trades = state.closed_trades[-300:]
    state.positions = [p for p in state.positions if p["id"] != pos["id"]]
    _push_event(state, "close", f"{trade['symbol']} {reason} pnl=${pnl:+.2f} ({trade['pnl_pct']}%)")


def manage_position(state: ListingState, cfg: ListingConfig, pos: dict, price: float) -> None:
    entry = float(pos["entry"])
    fee = cfg.fee_pct / 100.0
    tp1 = entry * cfg.tp1_mult
    tp2 = entry * cfg.tp2_mult
    prev_mark = pos.get("last_mark")
    _mark_to_market(pos, price, cfg)

    # hard rug
    if price <= entry * 0.05:
        _close_remainder(state, cfg, pos, price, "rug")
        return

    # max hold
    entry_dt = datetime.fromisoformat(pos["entry_ts"].replace("Z", "+00:00"))
    held_min = (datetime.now(timezone.utc) - entry_dt).total_seconds() / 60.0
    if held_min >= cfg.max_hold_min:
        _close_remainder(state, cfg, pos, price, "max_hold")
        return

    mult = (price / entry) if entry else 0.0
    peak = float(pos.get("peak_mult") or mult or 0.0)
    if mult > peak:
        pos["peak_mult"] = round(mult, 4)
        peak = mult
    tstop = float(getattr(cfg, "time_stop_min", 0) or 0)
    tmult = float(getattr(cfg, "time_stop_min_mult", 0) or 0)
    if tstop > 0 and tmult > 0 and held_min >= tstop and peak < tmult:
        _close_remainder(state, cfg, pos, price, "time_stop")
        return

    # take profit (full close when tp1_frac≈1)
    if not pos.get("tp1_done") and price >= tp1:
        qty = float(pos["tokens_total"]) * cfg.tp1_frac
        qty = min(qty, float(pos["tokens_rem"]))
        proceeds = qty * tp1 * (1 - fee)
        state.cash = round(state.cash + proceeds, 6)
        pos["realized_usd"] = float(pos.get("realized_usd") or 0) + proceeds
        pos["tokens_rem"] = float(pos["tokens_rem"]) - qty
        pos["tp1_done"] = True
        _push_event(state, "tp1", f"{pos['symbol']} sold {cfg.tp1_frac:.0%} @ {cfg.tp1_mult}x")
        _mark_to_market(pos, price, cfg)
        if float(pos.get("tokens_rem") or 0) <= 1e-18:
            _close_remainder(state, cfg, pos, tp1, "tp1")
            return

    if pos.get("tp1_done") and not pos.get("tp2_done") and price >= tp2:
        _close_remainder(state, cfg, pos, tp2, "tp2")
        return

    if float(pos.get("tokens_rem") or 0) <= 1e-18:
        _close_remainder(state, cfg, pos, price, "flat")
        return

    # confirmed dead bag: after min hold, mark ≤ SL and not growing (rug already handled)
    if (
        cfg.stop_loss_mult > 0
        and held_min >= float(getattr(cfg, "stop_min_hold_min", 0) or 0)
        and price <= entry * cfg.stop_loss_mult
    ):
        if cfg.stop_no_growth:
            growing = prev_mark is not None and price > float(prev_mark) * 1.02
            if growing:
                pos["below_sl_streak"] = 0
            else:
                pos["below_sl_streak"] = int(pos.get("below_sl_streak") or 0) + 1
            need = max(1, int(cfg.stop_confirm_steps))
            if int(pos.get("below_sl_streak") or 0) >= need:
                _close_remainder(state, cfg, pos, price, "stop_loss")
                return
        else:
            _close_remainder(state, cfg, pos, price, "stop_loss")
            return
    elif cfg.stop_loss_mult > 0 and price > entry * cfg.stop_loss_mult:
        pos["below_sl_streak"] = 0

    pos["last_mark"] = price


def close_all_positions(path: Path | None = None) -> ListingState:
    path = path or STATE_PATH
    with _state_lock(path):
        state = load_state(path)
        if state is None:
            return init_listing(path=path, _holding_lock=True)
        cfg = _cfg_from_state(state)
        for pos in list(state.positions):
            price = fetch_pair_price(pos["pair"]) or float(pos.get("mark") or pos["entry"])
            _close_remainder(state, cfg, pos, price, "manual_close")
        save_state(state, path)
        return state


def listing_step(path: Path | None = None) -> dict:
    path = path or STATE_PATH
    with _state_lock(path):
        state = load_state(path)
        if state is None:
            state = init_listing(path=path, _holding_lock=True)
        cfg = _cfg_from_state(state)
        opened = 0
        closed = 0
        managed = 0
        errors: list[str] = []

        # 1) manage open
        before_closed = len(state.closed_trades)
        for pos in list(state.positions):
            try:
                price = fetch_pair_price(pos["pair"])
                if price is None:
                    errors.append(f"price fail {pos.get('symbol')}")
                    continue
                manage_position(state, cfg, pos, price)
                managed += 1
            except Exception as e:  # noqa: BLE001
                errors.append(f"manage {pos.get('symbol')}: {e}")
        closed = len(state.closed_trades) - before_closed

        # 2) discover + enter (with early volume/momentum filter)
        cands: list[dict] = []
        try:
            cands = discover_candidates(max_entry_age_min=cfg.max_entry_age_min)
        except Exception as e:  # noqa: BLE001
            errors.append(f"discover: {e}")

        seen = set(state.seen_pairs)
        open_tokens = {
            p.get("token") for p in state.positions if p.get("token")
        }
        deferred = 0
        rejected = 0
        reject_reasons: dict[str, int] = {}
        for c in cands:
            pair = c["pair"]
            if pair in seen:
                continue
            if state.trading_paused:
                seen.add(pair)
                continue
            if c["age_min"] > cfg.max_entry_age_min:
                seen.add(pair)
                continue
            tok = c.get("token")
            if tok and tok in open_tokens:
                seen.add(pair)
                continue

            ok, reason, metrics = passes_early_filter(c, cfg)
            if reason == "too_young":
                deferred += 1
                continue  # retry next scan — do not mark seen yet
            if not ok:
                seen.add(pair)
                rejected += 1
                reject_reasons[reason] = reject_reasons.get(reason, 0) + 1
                continue

            if _open_ticket(state, cfg, c, metrics=metrics):
                seen.add(pair)
                opened += 1
                if tok:
                    open_tokens.add(tok)
            else:
                # no cash / max open — keep unseen so we can retry when a slot frees
                deferred += 1

        state.seen_pairs = list(seen)[-2000:]
        state.last_scan = {
            "ts": _now(),
            "candidates": len(cands),
            "opened": opened,
            "deferred": deferred,
            "rejected": rejected,
            "reject_reasons": reject_reasons,
            "managed": managed,
            "closed": closed,
            "errors": errors[:10],
            "filters": {
                "min_confirm_age_min": cfg.min_confirm_age_min,
                "min_vol_5m_usd": cfg.min_vol_5m_usd,
                "min_early_mult": cfg.min_early_mult,
            },
        }
        if errors:
            _push_event(state, "error", "; ".join(errors[:3]))
        save_state(state, path)

        return {
            "ok": True,
            "opened": opened,
            "closed": closed,
            "managed": managed,
            "candidates": len(cands),
            "deferred": deferred,
            "rejected": rejected,
            "reject_reasons": reject_reasons,
            "open_positions": len(state.positions),
            "cash": state.cash,
            "paused": state.trading_paused,
            "errors": errors,
        }


def status_snapshot(path: Path | None = None) -> dict:
    path = path or STATE_PATH
    state = load_state(path)
    if state is None:
        return {"initialized": False}
    cfg = _cfg_from_state(state)
    open_pnl = sum(float(p.get("unrealized_pnl") or 0) for p in state.positions)
    # equity ≈ cash + mark value of remainders + already counted realized in cash
    # unrealized_pnl is already (realized_partial + rem*mark*(1-fee) - buy)
    # so equity = cash + sum(buy + upnl - realized_partial_already_in_cash?)
    # Simpler: cash holds free + realized exits; open capital still "in" positions:
    equity = state.cash
    for p in state.positions:
        rem = float(p.get("tokens_rem") or 0)
        mark = float(p.get("mark") or p.get("entry") or 0)
        fee = cfg.fee_pct / 100.0
        equity += rem * mark * (1 - fee)
    equity = round(equity, 4)
    realized = sum(float(t.get("pnl") or 0) for t in state.closed_trades)
    wins = sum(1 for t in state.closed_trades if float(t.get("pnl") or 0) > 0)
    n_closed = len(state.closed_trades)
    return {
        "initialized": True,
        "mode": "listing_paper",
        "trading_paused": state.trading_paused,
        "cash": state.cash,
        "starting_cash": state.starting_cash,
        "equity": equity,
        "pnl_usd": round(equity - state.starting_cash, 4),
        "pnl_pct": round(100 * (equity - state.starting_cash) / state.starting_cash, 2)
        if state.starting_cash
        else 0.0,
        "open_pnl": round(open_pnl, 4),
        "realized_pnl": round(realized, 4),
        "positions": state.positions,
        "closed_trades": state.closed_trades[-40:],
        "closed_trades_total": n_closed,
        "win_rate": round(100 * wins / n_closed, 1) if n_closed else 0.0,
        "events_tail": state.events[-40:],
        "config": asdict(cfg),
        "last_scan": state.last_scan,
        "seen_pairs": len(state.seen_pairs),
        "updated_at": state.updated_at,
        "created_at": state.created_at,
        "note": (
            "Paper only. Scout rockets (create-window heat), enter at current mark: "
            f"age {cfg.min_confirm_age_min:g}–{cfg.max_entry_age_min:g}m, "
            f"vol5≥${cfg.min_vol_5m_usd:g}, heat≥{cfg.min_early_mult:g}x, "
            f"chase≤{cfg.max_mark_vs_create:g}x, vs_peak≤{cfg.max_entry_vs_peak:g}, "
            f"TOKEN/SOL, TP {cfg.tp1_frac:.0%}@{cfg.tp1_mult:g}x"
            + (
                f", SL@{cfg.stop_loss_mult:g}x"
                + (" no-growth" if cfg.stop_no_growth else "")
                if cfg.stop_loss_mult > 0
                else ""
            )
            + "."
        ),
    }
