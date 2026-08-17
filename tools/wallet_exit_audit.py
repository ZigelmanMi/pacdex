#!/usr/bin/env python3
"""Audit SOL bleed from buy→sell round-trips and leftover SPL bags.

Usage:
  python tools/wallet_exit_audit.py --wallet 21Ct6...
  python tools/wallet_exit_audit.py --wallet 21Ct6... --limit 50
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

WSOL = "So11111111111111111111111111111111111111112"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
JUP_QUOTE = "https://lite-api.jup.ag/swap/v1/quote"


def rpc(rpc_url: str, method: str, params: list[Any] | None = None) -> Any:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode()
    req = urllib.request.Request(
        rpc_url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "pacdex-exit-audit/1.0"},
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read())
    if "error" in data:
        raise RuntimeError(data["error"])
    return data["result"]


def http_get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "pacdex-exit-audit/1.0"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read())


def classify(logs: str) -> str:
    checks = [
        ("BuyExactQuoteIn", "buy_token"),
        ("Instruction: Route", "jupiter_route"),
        ("removeLiquidity", "remove_liq"),
        ("addLiquidity", "add_liq"),
        ("closePosition", "close_pos"),
        ("initializePosition", "open_pos"),
        ("InitializePosition", "open_pos"),
        ("Instruction: Swap", "swap"),
    ]
    for needle, name in checks:
        if needle in logs:
            return name
    return "other"


def list_holdings(rpc_url: str, wallet: str) -> list[dict]:
    out: list[dict] = []
    for program in (TOKEN_PROGRAM, TOKEN_2022):
        res = rpc(
            rpc_url,
            "getTokenAccountsByOwner",
            [wallet, {"programId": program}, {"encoding": "jsonParsed"}],
        )
        for acct in res.get("value") or []:
            info = acct["account"]["data"]["parsed"]["info"]
            ta = info["tokenAmount"]
            raw = int(ta.get("amount") or 0)
            ui = float(ta.get("uiAmount") or 0)
            if raw <= 0:
                continue
            out.append(
                {
                    "mint": info["mint"],
                    "raw": raw,
                    "ui": ui,
                    "decimals": int(ta.get("decimals") or 0),
                }
            )
    return out


def quote_to_sol(mint: str, raw: int, slippage_bps: int = 1000) -> dict | None:
    qs = urllib.parse.urlencode(
        {
            "inputMint": mint,
            "outputMint": WSOL,
            "amount": str(raw),
            "slippageBps": str(slippage_bps),
            "swapMode": "ExactIn",
        }
    )
    try:
        return http_get_json(f"{JUP_QUOTE}?{qs}")
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return None


def audit(wallet: str, rpc_url: str, limit: int, min_recovery: float) -> dict:
    bal = int(rpc(rpc_url, "getBalance", [wallet])["value"]) / 1e9
    sigs = rpc(rpc_url, "getSignaturesForAddress", [wallet, {"limit": limit}])
    rows: list[dict] = []
    buy_spent = 0.0
    sell_back = 0.0

    for s in sigs:
        tx = rpc(
            rpc_url,
            "getTransaction",
            [s["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
        )
        if not tx:
            continue
        meta = tx["meta"]
        msg = tx["transaction"]["message"]
        keys = [a["pubkey"] if isinstance(a, dict) else a for a in msg.get("accountKeys", [])]
        if wallet not in keys:
            continue
        i = keys.index(wallet)
        pre = meta["preBalances"][i] / 1e9
        post = meta["postBalances"][i] / 1e9
        d = post - pre
        logs = "\n".join(meta.get("logMessages") or [])
        kind = classify(logs)
        err = meta.get("err")
        t = datetime.fromtimestamp(tx["blockTime"], timezone.utc).isoformat()
        row = {
            "time": t,
            "delta_sol": round(d, 6),
            "kind": kind,
            "err": err,
            "signature": s["signature"],
        }
        rows.append(row)
        if err:
            continue
        if kind in {"buy_token", "jupiter_route", "swap"} and d < 0:
            buy_spent += -d
        elif kind in {"buy_token", "jupiter_route", "swap"} and d > 0:
            sell_back += d

    holdings = list_holdings(rpc_url, wallet)
    leftover_quotes: list[dict] = []
    leftover_sol = 0.0
    for h in holdings:
        q = quote_to_sol(h["mint"], h["raw"])
        item = {
            "mint": h["mint"],
            "ui": h["ui"],
            "out_sol": None,
            "price_impact_pct": None,
            "ok_quote": False,
        }
        if q and q.get("outAmount"):
            out_sol = int(q["outAmount"]) / 1e9
            item["out_sol"] = round(out_sol, 6)
            item["price_impact_pct"] = q.get("priceImpactPct")
            item["ok_quote"] = True
            leftover_sol += out_sol
        leftover_quotes.append(item)

    net_swap = sell_back - buy_spent
    recovery = (sell_back / buy_spent) if buy_spent > 0 else None
    report = {
        "wallet": wallet,
        "sol_balance": round(bal, 9),
        "swap_roundtrip": {
            "spent_sol": round(buy_spent, 6),
            "back_sol": round(sell_back, 6),
            "net_sol": round(net_swap, 6),
            "recovery_pct": round(100 * recovery, 2) if recovery is not None else None,
            "min_recovery_pct_target": round(100 * min_recovery, 2),
            "bleed": bool(recovery is not None and recovery < min_recovery),
        },
        "leftovers": {
            "count": len(holdings),
            "approx_sol_if_sold_now": round(leftover_sol, 6),
            "tokens": leftover_quotes,
        },
        "equity_approx_sol": round(bal + leftover_sol, 6),
        "recent_txs": rows[:25],
        "diagnosis": [],
    }
    if report["swap_roundtrip"]["bleed"]:
        report["diagnosis"].append(
            "Buy→sell cycles return far less SOL than spent — treat successful-but-tiny swaps as failures "
            "(min recovery gate), tighten pool filters, halt deploys after bad exits."
        )
    if holdings:
        report["diagnosis"].append(
            "SPL leftovers sit unsold after close/swap — run sweep with min-recovery, or force swapAllTokensToSol."
        )
    if bal < 0.08:
        report["diagnosis"].append("SOL balance too low for ~0.1 deploy ticket; recover leftovers or top up before trading.")
    if not report["diagnosis"]:
        report["diagnosis"].append("No major exit bleed detected in this window.")
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Audit wallet SOL exit bleed")
    p.add_argument("--wallet", required=True)
    p.add_argument("--rpc", default=DEFAULT_RPC)
    p.add_argument("--limit", type=int, default=40)
    p.add_argument(
        "--min-recovery",
        type=float,
        default=0.85,
        help="Target fraction of buy SOL that sell-back should recover (default 0.85)",
    )
    args = p.parse_args(argv)
    report = audit(args.wallet, args.rpc, args.limit, args.min_recovery)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
