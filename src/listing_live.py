"""Solana listing micro-live — same filters/exits as paper, real Jupiter swaps.

Safety:
  - disabled unless LISTING_LIVE_ENABLED=1 in .env
  - small ticket (LISTING_LIVE_BUY_SOL)
  - max open positions
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from src.listing_paper import (
    ListingConfig,
    discover_candidates,
    fetch_pair_price,
    passes_early_filter,
)
from src.solana_swap import (
    buy_token_with_sol,
    get_sol_balance,
    get_token_balance_raw,
    load_wallet,
    sell_token_all,
)

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "data" / "listing_live_state.json"
ENV_PATH = ROOT / ".env"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class LiveConfig:
    buy_sol: float = 0.03
    max_open: int = 2
    tp1_mult: float = 1.6
    stop_loss_mult: float = 0.35  # −65%: fewer premature stops than 0.5x
    stop_no_growth: bool = True
    stop_confirm_steps: int = 4  # ~8m below SL on 2m cron before exit
    stop_min_hold_min: float = 12.0  # no SL in first N minutes (rug still active)
    # Listing heat windows are short (sniper bots hold minutes, not a day).
    max_hold_min: int = 90
    time_stop_min: float = 45.0  # flat/dead bag: exit if still weak by then
    time_stop_min_mult: float = 1.15  # need ≥+15% by time_stop, else cut
    price_fail_max: int = 3  # consecutive Dex price misses → force Jupiter sell
    max_entry_age_min: int = 10
    min_confirm_age_min: float = 3.0
    min_vol_5m_usd: float = 5_000.0
    min_early_mult: float = 2.5
    max_mark_vs_create: float = 3.0
    max_entry_vs_peak: float = 0.85
    min_liq_usd: float = 0.0
    max_liq_usd: float = 500_000.0
    min_sol_reserve: float = 0.04  # fees/ATA headroom; keep ticket+reserve ≤ wallet


@dataclass
class LiveState:
    mode: str = "listing_live"
    enabled: bool = False
    pubkey: str = ""
    created_at: str = ""
    updated_at: str = ""
    trading_paused: bool = False
    positions: list[dict] = field(default_factory=list)
    closed_trades: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    seen_pairs: list[str] = field(default_factory=list)
    config: dict = field(default_factory=dict)
    last_scan: dict | None = None
    starting_sol: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


@contextmanager
def _state_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        fh.close()


def _push(state: LiveState, etype: str, msg: str) -> None:
    state.events.append({"ts": _now(), "type": etype, "msg": msg})
    state.events = state.events[-300:]


def save_state(state: LiveState, path: Path | None = None) -> None:
    path = path or STATE_PATH
    state.updated_at = _now()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state.to_dict(), indent=2), encoding="utf-8")


def load_state(path: Path | None = None) -> LiveState | None:
    path = path or STATE_PATH
    if not path.exists():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    return LiveState(**{k: v for k, v in raw.items() if k in LiveState.__dataclass_fields__})


def _cfg(state: LiveState) -> LiveConfig:
    allowed = set(LiveConfig.__dataclass_fields__.keys())
    return LiveConfig(**{k: v for k, v in (state.config or {}).items() if k in allowed})


def _filter_cfg(cfg: LiveConfig) -> ListingConfig:
    return ListingConfig(
        buy_usd=1.0,  # unused for live sizing
        tp1_mult=cfg.tp1_mult,
        tp1_frac=1.0,
        tp2_mult=cfg.tp1_mult,
        stop_loss_mult=cfg.stop_loss_mult,
        stop_no_growth=cfg.stop_no_growth,
        stop_confirm_steps=cfg.stop_confirm_steps,
        stop_min_hold_min=cfg.stop_min_hold_min,
        max_hold_min=cfg.max_hold_min,
        time_stop_min=cfg.time_stop_min,
        time_stop_min_mult=cfg.time_stop_min_mult,
        max_open=cfg.max_open,
        max_entry_age_min=cfg.max_entry_age_min,
        min_confirm_age_min=cfg.min_confirm_age_min,
        min_vol_5m_usd=cfg.min_vol_5m_usd,
        min_early_mult=cfg.min_early_mult,
        max_mark_vs_create=cfg.max_mark_vs_create,
        max_entry_vs_peak=cfg.max_entry_vs_peak,
        min_liq_usd=cfg.min_liq_usd,
        max_liq_usd=cfg.max_liq_usd,
    )


def init_live(
    force: bool = False,
    path: Path | None = None,
    *,
    _holding_lock: bool = False,
) -> LiveState:
    path = path or STATE_PATH
    wallet = load_wallet(ENV_PATH)

    def _do() -> LiveState:
        if path.exists() and not force:
            st = load_state(path)
            if st is not None:
                return st
        bal = get_sol_balance(wallet.rpc_url, wallet.pubkey)
        cfg = LiveConfig(buy_sol=wallet.buy_sol, max_open=wallet.max_open)
        state = LiveState(
            enabled=wallet.enabled,
            pubkey=wallet.pubkey,
            created_at=_now(),
            updated_at=_now(),
            starting_sol=bal,
            config=asdict(cfg),
        )
        _push(
            state,
            "init",
            f"live {wallet.pubkey[:8]}… bal={bal:.4f} SOL · ticket {cfg.buy_sol} SOL · "
            f"max_open {cfg.max_open} · TP@{cfg.tp1_mult}x · SL@{cfg.stop_loss_mult}x "
            f"confirm={cfg.stop_confirm_steps} min_hold={cfg.stop_min_hold_min:g}m · "
            f"enabled={wallet.enabled}",
        )
        save_state(state, path)
        return state

    if _holding_lock:
        return _do()
    with _state_lock(path):
        return _do()


def _held_min(pos: dict) -> float:
    entry_dt = datetime.fromisoformat(pos["entry_ts"].replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - entry_dt).total_seconds() / 60.0


def _should_exit(cfg: LiveConfig, pos: dict, price: float) -> str | None:
    """Return exit reason or None. TP / soft-SL / time-stop / max-hold."""
    entry = float(pos["entry"])
    prev_mark = pos.get("last_mark")
    pos["mark"] = price
    mult = (price / entry) if entry else 0.0
    pos["mult"] = round(mult, 4) if entry else None
    peak = float(pos.get("peak_mult") or mult or 0.0)
    if mult > peak:
        pos["peak_mult"] = round(mult, 4)
        peak = mult

    if price <= entry * 0.05:
        return "rug"

    held_min = _held_min(pos)
    if held_min >= cfg.max_hold_min:
        return "max_hold"

    if price >= entry * cfg.tp1_mult:
        return "tp1"

    # Dead / flat bag: sniper-style time cap — don't babysit for hours.
    tstop = float(getattr(cfg, "time_stop_min", 0) or 0)
    tmult = float(getattr(cfg, "time_stop_min_mult", 0) or 0)
    if tstop > 0 and tmult > 0 and held_min >= tstop and peak < tmult:
        return "time_stop"

    # Soft SL: wait min hold so early dumps can bounce; rug (≤5%) still exits immediately.
    if (
        cfg.stop_loss_mult > 0
        and held_min >= float(cfg.stop_min_hold_min or 0)
        and price <= entry * cfg.stop_loss_mult
    ):
        if cfg.stop_no_growth:
            growing = prev_mark is not None and price > float(prev_mark) * 1.02
            if growing:
                pos["below_sl_streak"] = 0
            else:
                pos["below_sl_streak"] = int(pos.get("below_sl_streak") or 0) + 1
            if int(pos.get("below_sl_streak") or 0) >= max(1, cfg.stop_confirm_steps):
                return "stop_loss"
        else:
            return "stop_loss"
    else:
        # Reset streak only when above SL or still inside min-hold window with price recovering.
        if price > entry * cfg.stop_loss_mult:
            pos["below_sl_streak"] = 0

    pos["last_mark"] = price
    return None


def _close_live(state: LiveState, cfg: LiveConfig, wallet, pos: dict, price: float, reason: str) -> None:
    mint = pos["token"]
    try:
        raw = get_token_balance_raw(wallet.rpc_url, wallet.pubkey, mint)
        if raw <= 0:
            raw = int(pos.get("token_raw") or 0)
        sell = sell_token_all(wallet, mint, amount_raw=raw if raw > 0 else None)
        sol_out = float(sell.get("sol_received") or 0)
        sig = sell.get("signature")
    except Exception as e:  # noqa: BLE001
        _push(state, "error", f"sell fail {pos.get('symbol')}: {e}")
        # Write off illiquid / missing-price zombies instead of retrying forever.
        force_drop = reason in {
            "rug",
            "zombie",
            "max_hold",
            "time_stop",
            "manual_close",
        } or "no token balance" in str(e).lower()
        if force_drop:
            sol_out = 0.0
            sig = None
        else:
            raise

    sol_in = float(pos.get("sol_spent") or cfg.buy_sol)
    pnl_sol = round(sol_out - sol_in, 6)
    trade = {
        "id": pos["id"],
        "pair": pos["pair"],
        "token": mint,
        "symbol": pos.get("symbol"),
        "entry": pos["entry"],
        "exit_price": price,
        "sol_in": sol_in,
        "sol_out": sol_out,
        "pnl_sol": pnl_sol,
        "pnl_pct": round(100 * pnl_sol / sol_in, 2) if sol_in else 0.0,
        "reason": reason,
        "entry_ts": pos.get("entry_ts"),
        "exit_ts": _now(),
        "sell_sig": sig,
        "mult": pos.get("mult"),
        "age_min_at_entry": pos.get("age_min_at_entry"),
        "vol_5m_at_entry": pos.get("vol_5m_at_entry"),
        "early_mult_at_entry": pos.get("early_mult_at_entry"),
        "mark_vs_create_at_entry": pos.get("mark_vs_create_at_entry"),
        "entry_vs_peak_at_entry": pos.get("entry_vs_peak_at_entry"),
    }
    state.closed_trades.append(trade)
    state.closed_trades = state.closed_trades[-300:]
    state.positions = [p for p in state.positions if p["id"] != pos["id"]]
    _push(
        state,
        "close",
        f"{trade['symbol']} {reason} pnl={pnl_sol:+.4f} SOL ({trade['pnl_pct']}%) sig={sig}",
    )


def _open_live(state: LiveState, cfg: LiveConfig, wallet, cand: dict, metrics: dict) -> dict | None:
    if len(state.positions) >= cfg.max_open:
        return None
    bal = get_sol_balance(wallet.rpc_url, wallet.pubkey)
    if bal < cfg.buy_sol + cfg.min_sol_reserve:
        return None
    mint = cand.get("token")
    if not mint:
        return None
    entry = float(cand["price"])
    buy = buy_token_with_sol(wallet, mint, cfg.buy_sol)
    pos = {
        "id": f"{cand['pair'][:8]}-{int(time.time())}",
        "pair": cand["pair"],
        "token": mint,
        "symbol": cand.get("symbol"),
        "dex": cand.get("dex"),
        "url": cand.get("url"),
        "entry": entry,
        "entry_ts": _now(),
        "created_ms": cand.get("created_ms"),
        "age_min_at_entry": cand.get("age_min"),
        "vol_5m_at_entry": metrics.get("vol_5m"),
        "early_mult_at_entry": metrics.get("early_mult"),
        "mark_vs_create_at_entry": metrics.get("mark_vs_create"),
        "entry_vs_peak_at_entry": metrics.get("entry_vs_peak"),
        "sol_spent": float(buy.get("sol_spent") or cfg.buy_sol),
        "token_raw": int(buy.get("token_raw") or buy.get("out_amount") or 0),
        "buy_sig": buy.get("signature"),
        "mark": entry,
        "mult": 1.0,
        "below_sl_streak": 0,
        "source": cand.get("source"),
    }
    state.positions.append(pos)
    _push(
        state,
        "open",
        f"{pos['symbol']} @{entry:.8g} sol={pos['sol_spent']} "
        f"age={pos['age_min_at_entry']}m vol5=${metrics.get('vol_5m', 0):.0f} "
        f"heat={metrics.get('early_mult', 0):.2f}x "
        f"chase={metrics.get('mark_vs_create', '?')} "
        f"vs_peak={metrics.get('entry_vs_peak', '?')} sig={pos['buy_sig']}",
    )
    return pos


def live_step(path: Path | None = None) -> dict:
    path = path or STATE_PATH
    wallet = load_wallet(ENV_PATH)
    with _state_lock(path):
        state = load_state(path)
        if state is None:
            state = init_live(path=path, _holding_lock=True)

        # sync enabled flag from env each step
        state.enabled = wallet.enabled
        state.pubkey = wallet.pubkey
        cfg = _cfg(state)
        cfg.buy_sol = wallet.buy_sol
        cfg.max_open = wallet.max_open
        state.config = asdict(cfg)

        opened = closed = managed = 0
        errors: list[str] = []

        if not wallet.enabled:
            _push(state, "skip", "LISTING_LIVE_ENABLED=0 — manage-only skipped, no new buys")
            # still allow manage if positions exist and enabled was turned off mid-flight
            # Actually if disabled, still manage exits for safety
            pass

        # 1) manage exits always if we have positions (safety)
        before = len(state.closed_trades)
        for pos in list(state.positions):
            try:
                price = fetch_pair_price(pos["pair"])
                if price is None:
                    pos["price_fail_streak"] = int(pos.get("price_fail_streak") or 0) + 1
                    errors.append(f"price fail {pos.get('symbol')}")
                    held = _held_min(pos)
                    fail_max = max(1, int(getattr(cfg, "price_fail_max", 3) or 3))
                    # Zombie: Dex dead, or past max_hold with no mark — sell via Jupiter anyway.
                    if pos["price_fail_streak"] >= fail_max or held >= cfg.max_hold_min:
                        fallback = float(pos.get("mark") or pos.get("entry") or 0)
                        managed += 1
                        _close_live(state, cfg, wallet, pos, fallback, "zombie")
                    continue
                pos["price_fail_streak"] = 0
                reason = _should_exit(cfg, pos, price)
                managed += 1
                if reason:
                    _close_live(state, cfg, wallet, pos, price, reason)
            except Exception as e:  # noqa: BLE001
                errors.append(f"manage {pos.get('symbol')}: {e}")
                _push(state, "error", errors[-1])
        closed = len(state.closed_trades) - before

        # 2) new entries only if enabled and not paused
        cands: list[dict] = []
        deferred = rejected = 0
        reject_reasons: dict[str, int] = {}
        if wallet.enabled and not state.trading_paused:
            try:
                cands = discover_candidates(max_entry_age_min=cfg.max_entry_age_min)
            except Exception as e:  # noqa: BLE001
                errors.append(f"discover: {e}")

            fcfg = _filter_cfg(cfg)
            seen = set(state.seen_pairs)
            open_tokens = {p.get("token") for p in state.positions if p.get("token")}
            for c in cands:
                pair = c["pair"]
                if pair in seen:
                    continue
                if c["age_min"] > cfg.max_entry_age_min:
                    seen.add(pair)
                    continue
                tok = c.get("token")
                if tok and tok in open_tokens:
                    seen.add(pair)
                    continue
                ok, reason, metrics = passes_early_filter(c, fcfg)
                if reason == "too_young":
                    deferred += 1
                    continue
                if not ok:
                    seen.add(pair)
                    rejected += 1
                    reject_reasons[reason] = reject_reasons.get(reason, 0) + 1
                    continue
                try:
                    if _open_live(state, cfg, wallet, c, metrics):
                        seen.add(pair)
                        opened += 1
                        if tok:
                            open_tokens.add(tok)
                    else:
                        deferred += 1
                except Exception as e:  # noqa: BLE001
                    errors.append(f"open {c.get('symbol')}: {e}")
                    _push(state, "error", errors[-1])
                    seen.add(pair)  # avoid retry storm on broken mint
            state.seen_pairs = list(seen)[-2000:]

        bal = get_sol_balance(wallet.rpc_url, wallet.pubkey)
        state.last_scan = {
            "ts": _now(),
            "candidates": len(cands),
            "opened": opened,
            "closed": closed,
            "managed": managed,
            "deferred": deferred,
            "rejected": rejected,
            "reject_reasons": reject_reasons,
            "errors": errors[:10],
            "sol_balance": bal,
            "enabled": wallet.enabled,
        }
        save_state(state, path)
        return {
            "ok": True,
            "enabled": wallet.enabled,
            "opened": opened,
            "closed": closed,
            "managed": managed,
            "open_positions": len(state.positions),
            "sol_balance": bal,
            "errors": errors,
            "pubkey": wallet.pubkey,
        }


def set_trading_paused(paused: bool, path: Path | None = None) -> LiveState:
    path = path or STATE_PATH
    with _state_lock(path):
        state = load_state(path) or init_live(path=path, _holding_lock=True)
        state.trading_paused = paused
        _push(state, "pause" if paused else "resume", "пауза входов" if paused else "входы снова")
        save_state(state, path)
        return state


def close_positions(
    path: Path | None = None,
    *,
    symbol: str | None = None,
) -> LiveState:
    """Force-close open live positions (optionally one symbol) via Jupiter."""
    path = path or STATE_PATH
    wallet = load_wallet(ENV_PATH)
    with _state_lock(path):
        state = load_state(path)
        if state is None:
            return init_live(path=path, _holding_lock=True)
        cfg = _cfg(state)
        targets = list(state.positions)
        if symbol:
            sym_u = symbol.strip().upper()
            targets = [p for p in targets if str(p.get("symbol") or "").upper() == sym_u]
            if not targets:
                _push(state, "error", f"manual close: no open position matching {symbol!r}")
                save_state(state, path)
                return state
        for pos in targets:
            price = fetch_pair_price(pos["pair"]) or float(pos.get("mark") or pos["entry"] or 0)
            try:
                _close_live(state, cfg, wallet, pos, float(price), "manual_close")
            except Exception as e:  # noqa: BLE001
                _push(state, "error", f"manual close {pos.get('symbol')}: {e}")
        save_state(state, path)
        return state


def close_all_positions(path: Path | None = None) -> LiveState:
    return close_positions(path=path, symbol=None)


def status_snapshot(path: Path | None = None) -> dict:
    path = path or STATE_PATH
    wallet = load_wallet(ENV_PATH)
    state = load_state(path)
    bal = get_sol_balance(wallet.rpc_url, wallet.pubkey)
    if state is None:
        return {
            "initialized": False,
            "enabled": wallet.enabled,
            "pubkey": wallet.pubkey,
            "sol_balance": bal,
        }
    cfg = _cfg(state)
    closed = state.closed_trades
    wins = sum(1 for t in closed if float(t.get("pnl_sol") or 0) > 0)
    n_closed = len(closed)
    # Mark open positions with rough uPnL in SOL (price ratio vs entry * sol_spent)
    positions = []
    for p in state.positions:
        pp = dict(p)
        entry = float(p.get("entry") or 0)
        mark = float(p.get("mark") or entry or 0)
        sol_in = float(p.get("sol_spent") or cfg.buy_sol)
        mult = (mark / entry) if entry else None
        pp["mult"] = round(mult, 4) if mult else p.get("mult")
        if mult is not None:
            pp["unrealized_pnl_sol"] = round(sol_in * (mult - 1.0), 6)
        positions.append(pp)
    return {
        "initialized": True,
        "mode": "listing_live",
        "enabled": bool(wallet.enabled),
        "trading_paused": bool(state.trading_paused),
        "env_enabled": bool(wallet.enabled),
        "scanner_on": bool(wallet.enabled) and not state.trading_paused,
        "pubkey": wallet.pubkey,
        "sol_balance": bal,
        "starting_sol": state.starting_sol,
        "pnl_sol": round(bal - state.starting_sol, 6),
        "pnl_pct": round(100 * (bal - state.starting_sol) / state.starting_sol, 2)
        if state.starting_sol
        else 0.0,
        "positions": positions,
        "closed_trades": closed[-40:],
        "closed_trades_total": n_closed,
        "win_rate": round(100 * wins / n_closed, 1) if n_closed else 0.0,
        "events_tail": state.events[-40:],
        "config": asdict(cfg),
        "last_scan": state.last_scan,
        "seen_pairs": len(state.seen_pairs),
        "updated_at": state.updated_at,
        "note": "REAL Jupiter swaps. Kill: LISTING_LIVE_ENABLED=0 in .env",
    }
