#!/usr/bin/env python3
"""Sweep wallet SPL leftovers back to SOL with a min-recovery / impact gate.

Dry-run by default (quotes only). Live send requires .env keys and --execute.

  python tools/sweep_to_sol.py --wallet 21Ct6...
  python tools/sweep_to_sol.py --execute --min-recovery 0.85 --max-impact-pct 8
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.solana_swap import (  # noqa: E402
    WSOL,
    get_sol_balance,
    jupiter_quote,
    load_wallet,
    rpc_call,
    swap_exact_in,
)

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"


def list_holdings(rpc_url: str, wallet: str) -> list[dict]:
    out: list[dict] = []
    for program in (TOKEN_PROGRAM, TOKEN_2022):
        res = rpc_call(
            rpc_url,
            "getTokenAccountsByOwner",
            [wallet, {"programId": program}, {"encoding": "jsonParsed"}],
        )
        for acct in res.get("value") or []:
            info = acct["account"]["data"]["parsed"]["info"]
            ta = info["tokenAmount"]
            raw = int(ta.get("amount") or 0)
            if raw <= 0:
                continue
            out.append(
                {
                    "mint": info["mint"],
                    "raw": raw,
                    "ui": float(ta.get("uiAmount") or 0),
                    "decimals": int(ta.get("decimals") or 0),
                }
            )
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Sweep SPL → SOL with exit quality gates")
    p.add_argument("--wallet", default=None, help="Public key (dry-run). With --execute uses .env key.")
    p.add_argument("--rpc", default=os.environ.get("SOLANA_RPC_URL") or DEFAULT_RPC)
    p.add_argument("--slippage-bps", type=int, default=1000)
    p.add_argument(
        "--min-out-sol",
        type=float,
        default=0.0005,
        help="Skip dust quotes below this SOL out",
    )
    p.add_argument(
        "--max-impact-pct",
        type=float,
        default=8.0,
        help="Skip if Jupiter priceImpactPct above this",
    )
    p.add_argument(
        "--min-recovery",
        type=float,
        default=0.0,
        help="Optional: require out_sol >= min_recovery * ref_cost_sol (needs --ref-cost-sol)",
    )
    p.add_argument(
        "--ref-cost-sol",
        type=float,
        default=0.0,
        help="Reference SOL spent acquiring bag (for min-recovery gate)",
    )
    p.add_argument("--execute", action="store_true", help="Sign+send swaps (needs SOLANA_PRIVATE_KEY)")
    args = p.parse_args(argv)

    wallet_env = None
    if args.execute:
        wallet_env = load_wallet()
        wallet = wallet_env.pubkey
        rpc_url = wallet_env.rpc_url
    else:
        wallet = args.wallet
        if not wallet:
            print("Need --wallet for dry-run or --execute with .env", file=sys.stderr)
            return 2
        rpc_url = args.rpc

    sol0 = get_sol_balance(rpc_url, wallet)
    holdings = list_holdings(rpc_url, wallet)
    plan: list[dict] = []
    for h in holdings:
        item = {
            "mint": h["mint"],
            "ui": h["ui"],
            "action": "skip",
            "reason": None,
            "out_sol": None,
            "impact_pct": None,
        }
        try:
            q = jupiter_quote(h["mint"], WSOL, h["raw"], args.slippage_bps)
        except Exception as e:  # noqa: BLE001
            item["reason"] = f"quote_fail: {e}"
            plan.append(item)
            continue
        out_sol = int(q["outAmount"]) / 1e9
        impact = float(q.get("priceImpactPct") or 0)
        item["out_sol"] = round(out_sol, 6)
        item["impact_pct"] = impact
        if out_sol < args.min_out_sol:
            item["reason"] = f"dust_out<{args.min_out_sol}"
            plan.append(item)
            continue
        if impact > args.max_impact_pct:
            item["reason"] = f"impact>{args.max_impact_pct}%"
            plan.append(item)
            continue
        if args.min_recovery > 0 and args.ref_cost_sol > 0:
            need = args.min_recovery * args.ref_cost_sol
            if out_sol < need:
                item["reason"] = f"recovery<{args.min_recovery:.0%} of ref ({out_sol:.6f}<{need:.6f})"
                plan.append(item)
                continue
        item["action"] = "swap" if args.execute else "would_swap"
        item["quote"] = {
            "inAmount": q.get("inAmount"),
            "outAmount": q.get("outAmount"),
            "priceImpactPct": q.get("priceImpactPct"),
        }
        plan.append(item)

    results = []
    if args.execute and wallet_env is not None:
        for item in plan:
            if item["action"] != "swap":
                continue
            h = next(x for x in holdings if x["mint"] == item["mint"])
            try:
                res = swap_exact_in(
                    wallet_env,
                    h["mint"],
                    WSOL,
                    h["raw"],
                    args.slippage_bps,
                )
                item["tx"] = res
                results.append(res)
            except Exception as e:  # noqa: BLE001
                item["action"] = "failed"
                item["reason"] = str(e)

    sol1 = get_sol_balance(rpc_url, wallet)
    report = {
        "wallet": wallet,
        "execute": bool(args.execute),
        "sol_before": sol0,
        "sol_after": sol1,
        "delta_sol": round(sol1 - sol0, 9),
        "gates": {
            "min_out_sol": args.min_out_sol,
            "max_impact_pct": args.max_impact_pct,
            "min_recovery": args.min_recovery,
            "ref_cost_sol": args.ref_cost_sol,
        },
        "plan": plan,
        "note": (
            "Dry-run only."
            if not args.execute
            else "Live swaps sent for plan rows with action=swap."
        ),
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
