#!/usr/bin/env python3
"""Pacdex CLI — Solana Dex listing paper + Jupiter micro-live."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.listing_live import (  # noqa: E402
    close_positions as live_close_positions,
    init_live,
    live_step,
    status_snapshot as live_status,
)
from src.listing_paper import (  # noqa: E402
    ListingConfig,
    close_all_positions as paper_close_all,
    init_listing,
    listing_step,
    status_snapshot as listing_status,
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pacdex — Solana Dex listing scout / micro-live")
    sub = p.add_subparsers(dest="cmd", required=True)

    listing = sub.add_parser("listing", help="Paper listing scout (no swaps)")
    listing_sub = listing.add_subparsers(dest="listing_cmd", required=True)
    l_init = listing_sub.add_parser("init", help="Init paper state")
    l_init.add_argument("--force", action="store_true")
    l_init.add_argument("--cash", type=float, default=200.0)
    l_init.add_argument("--buy-usd", type=float, default=10.0)
    l_init.add_argument("--tp1", type=float, default=1.6)
    l_init.add_argument("--stop-loss", type=float, default=0.35)
    l_init.add_argument("--stop-confirm-steps", type=int, default=4)
    listing_sub.add_parser("step", help="Scan + manage paper positions")
    listing_sub.add_parser("status", help="Show paper status")
    listing_sub.add_parser("close", help="Close all paper positions")

    live = sub.add_parser("listing-live", help="MICRO-LIVE Jupiter swaps")
    live_sub = live.add_subparsers(dest="live_cmd", required=True)
    live_init = live_sub.add_parser("init", help="Init live state from .env wallet")
    live_init.add_argument("--force", action="store_true")
    live_sub.add_parser("step", help="Manage exits + optionally open new tickets")
    live_sub.add_parser("status", help="Show live status / balances")
    live_close = live_sub.add_parser("close", help="Force-close open live positions")
    live_close.add_argument("--symbol", default=None, help="Close only this symbol")
    live_sub.add_parser("smoke", help="Tiny SOL→USDC swap to verify signing (0.001 SOL)")

    dash = sub.add_parser("dashboard", help="Run listing dashboard")
    dash.add_argument("--host", default="0.0.0.0")
    dash.add_argument("--port", type=int, default=8090)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "listing":
        if args.listing_cmd == "init":
            cfg = ListingConfig(
                starting_cash=args.cash,
                buy_usd=args.buy_usd,
                tp1_mult=args.tp1,
                tp2_mult=args.tp1,
                tp1_frac=1.0,
                stop_loss_mult=args.stop_loss,
                stop_confirm_steps=args.stop_confirm_steps,
            )
            state = init_listing(cfg, force=args.force)
            print(json.dumps({"initialized": True, "cash": state.cash, "config": state.config}, indent=2))
            return 0
        if args.listing_cmd == "step":
            print(json.dumps(listing_step(), indent=2, ensure_ascii=False))
            return 0
        if args.listing_cmd == "status":
            print(json.dumps(listing_status(), indent=2, ensure_ascii=False))
            return 0
        if args.listing_cmd == "close":
            state = paper_close_all()
            print(json.dumps({"ok": True, "open": len(state.positions)}, indent=2))
            return 0

    if args.cmd == "listing-live":
        if args.live_cmd == "init":
            state = init_live(force=args.force)
            print(
                json.dumps(
                    {
                        "initialized": True,
                        "pubkey": state.pubkey,
                        "enabled": state.enabled,
                        "starting_sol": state.starting_sol,
                        "config": state.config,
                    },
                    indent=2,
                )
            )
            return 0
        if args.live_cmd == "step":
            print(json.dumps(live_step(), indent=2, ensure_ascii=False))
            return 0
        if args.live_cmd == "status":
            print(json.dumps(live_status(), indent=2, ensure_ascii=False))
            return 0
        if args.live_cmd == "close":
            state = live_close_positions(symbol=args.symbol)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "symbol": args.symbol,
                        "open_positions": len(state.positions),
                        "events_tail": state.events[-5:],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.live_cmd == "smoke":
            from src.solana_swap import buy_token_with_sol, load_wallet, sell_token_all

            usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
            w = load_wallet()
            buy = buy_token_with_sol(w, usdc, 0.001)
            sell = sell_token_all(w, usdc, amount_raw=int(buy.get("token_raw") or buy["out_amount"]))
            print(json.dumps({"buy": buy, "sell": sell}, indent=2, default=str))
            return 0

    if args.cmd == "dashboard":
        import uvicorn

        uvicorn.run("dashboard.app:app", host=args.host, port=args.port, reload=False)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
