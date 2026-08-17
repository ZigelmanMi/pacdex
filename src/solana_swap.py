"""Jupiter swap helpers for Solana micro-live."""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

WSOL = "So11111111111111111111111111111111111111112"
# lite-api works without auth; override if you have a paid Jupiter key/base.
JUP_BASE = os.environ.get("JUPITER_SWAP_API", "https://lite-api.jup.ag/swap/v1")
HEADERS = {"Accept": "application/json", "User-Agent": "pacmet-listing-live/1.0"}


@dataclass
class WalletEnv:
    pubkey: str
    keypair: Keypair
    rpc_url: str
    enabled: bool
    buy_sol: float
    max_open: int
    buy_slippage_bps: int
    sell_slippage_bps: int


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    path = path or Path(__file__).resolve().parents[1] / ".env"
    vals: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    # process env overrides
    for k, v in os.environ.items():
        if k.startswith(("SOLANA_", "HELIUS_", "LISTING_LIVE_", "JUPITER_")):
            vals[k] = v
    return vals


def load_wallet(path: Path | None = None) -> WalletEnv:
    vals = load_dotenv(path)
    secret = vals.get("SOLANA_PRIVATE_KEY") or ""
    if not secret:
        raise RuntimeError("SOLANA_PRIVATE_KEY missing in .env")
    kp = Keypair.from_base58_string(secret)
    pub = str(kp.pubkey())
    expected = vals.get("SOLANA_PUBLIC_KEY")
    if expected and expected != pub:
        raise RuntimeError(f"key mismatch: derived {pub} != {expected}")
    rpc = vals.get("SOLANA_RPC_URL") or (
        f"https://mainnet.helius-rpc.com/?api-key={vals.get('HELIUS_API_KEY','')}"
    )
    return WalletEnv(
        pubkey=pub,
        keypair=kp,
        rpc_url=rpc,
        enabled=vals.get("LISTING_LIVE_ENABLED", "0") in {"1", "true", "TRUE", "yes"},
        buy_sol=float(vals.get("LISTING_LIVE_BUY_SOL", "0.03")),
        max_open=int(vals.get("LISTING_LIVE_MAX_OPEN", "2")),
        buy_slippage_bps=int(vals.get("LISTING_LIVE_BUY_SLIPPAGE_BPS", "800")),
        sell_slippage_bps=int(vals.get("LISTING_LIVE_SELL_SLIPPAGE_BPS", "1200")),
    )


def rpc_call(rpc_url: str, method: str, params: list[Any] | None = None) -> Any:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            r = requests.post(rpc_url, json=payload, headers=HEADERS, timeout=45)
            r.raise_for_status()
            data = r.json()
            if "error" in data:
                raise RuntimeError(data["error"])
            return data.get("result")
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"rpc {method} failed: {last_err}")


def get_sol_balance(rpc_url: str, pubkey: str) -> float:
    lamports = int(rpc_call(rpc_url, "getBalance", [pubkey])["value"])
    return lamports / 1e9


def get_token_balance_raw(rpc_url: str, owner: str, mint: str) -> int:
    """Sum raw token amount for mint owned by wallet."""
    res = rpc_call(
        rpc_url,
        "getTokenAccountsByOwner",
        [
            owner,
            {"mint": mint},
            {"encoding": "jsonParsed"},
        ],
    )
    total = 0
    for acct in res.get("value") or []:
        try:
            info = acct["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += int(info["amount"])
        except Exception:  # noqa: BLE001
            continue
    return total


def get_mint_decimals(rpc_url: str, mint: str) -> int:
    res = rpc_call(rpc_url, "getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    value = res.get("value") if isinstance(res, dict) else None
    if not value:
        return 6
    try:
        return int(value["data"]["parsed"]["info"]["decimals"])
    except Exception:  # noqa: BLE001
        # binary layout fallback
        try:
            raw = base64.b64decode(value["data"][0])
            return int(raw[44])
        except Exception:  # noqa: BLE001
            return 6


def jupiter_quote(
    input_mint: str,
    output_mint: str,
    amount: int,
    slippage_bps: int,
) -> dict:
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(amount),
        "slippageBps": str(slippage_bps),
        "swapMode": "ExactIn",
    }
    r = requests.get(f"{JUP_BASE}/quote", params=params, headers=HEADERS, timeout=40)
    if r.status_code >= 400:
        raise RuntimeError(f"jupiter quote {r.status_code}: {r.text[:300]}")
    data = r.json()
    if not data.get("outAmount"):
        raise RuntimeError(f"jupiter quote empty: {data}")
    return data


def jupiter_swap_tx(quote: dict, user_pubkey: str) -> bytes:
    body = {
        "quoteResponse": quote,
        "userPublicKey": user_pubkey,
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": "auto",
    }
    r = requests.post(f"{JUP_BASE}/swap", json=body, headers=HEADERS, timeout=40)
    if r.status_code >= 400:
        raise RuntimeError(f"jupiter swap {r.status_code}: {r.text[:300]}")
    data = r.json()
    b64 = data.get("swapTransaction")
    if not b64:
        raise RuntimeError(f"no swapTransaction: {data}")
    return base64.b64decode(b64)


def sign_and_send(rpc_url: str, keypair: Keypair, tx_bytes: bytes) -> str:
    vtx = VersionedTransaction.from_bytes(tx_bytes)
    signed = VersionedTransaction(vtx.message, [keypair])
    raw_b64 = base64.b64encode(bytes(signed)).decode("ascii")
    sig = rpc_call(
        rpc_url,
        "sendTransaction",
        [
            raw_b64,
            {
                "skipPreflight": False,
                "preflightCommitment": "confirmed",
                "encoding": "base64",
                "maxRetries": 3,
            },
        ],
    )
    if not isinstance(sig, str):
        raise RuntimeError(f"bad sendTransaction result: {sig}")
    return sig


def wait_confirmed(rpc_url: str, signature: str, timeout_sec: float = 60.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        res = rpc_call(
            rpc_url,
            "getSignatureStatuses",
            [[signature], {"searchTransactionHistory": True}],
        )
        value = (res.get("value") or [None])[0]
        if value:
            if value.get("err"):
                raise RuntimeError(f"tx failed: {value['err']}")
            st = value.get("confirmationStatus")
            if st in {"confirmed", "finalized"}:
                return True
        time.sleep(1.2)
    return False


def swap_exact_in(
    wallet: WalletEnv,
    input_mint: str,
    output_mint: str,
    amount_raw: int,
    slippage_bps: int,
) -> dict:
    quote = jupiter_quote(input_mint, output_mint, amount_raw, slippage_bps)
    tx = jupiter_swap_tx(quote, wallet.pubkey)
    sig = sign_and_send(wallet.rpc_url, wallet.keypair, tx)
    ok = wait_confirmed(wallet.rpc_url, sig)
    return {
        "signature": sig,
        "confirmed": ok,
        "in_amount": int(quote["inAmount"]),
        "out_amount": int(quote["outAmount"]),
        "input_mint": input_mint,
        "output_mint": output_mint,
        "quote": {
            "priceImpactPct": quote.get("priceImpactPct"),
            "slippageBps": quote.get("slippageBps"),
        },
    }


def buy_token_with_sol(wallet: WalletEnv, token_mint: str, sol_amount: float | None = None) -> dict:
    sol = float(sol_amount if sol_amount is not None else wallet.buy_sol)
    lamports = int(sol * 1e9)
    if lamports <= 0:
        raise RuntimeError("buy amount too small")
    bal = get_sol_balance(wallet.rpc_url, wallet.pubkey)
    # keep rent buffer
    if bal < sol + 0.01:
        raise RuntimeError(f"insufficient SOL: have {bal:.4f} need ~{sol + 0.01:.4f}")
    before = get_token_balance_raw(wallet.rpc_url, wallet.pubkey, token_mint)
    result = swap_exact_in(wallet, WSOL, token_mint, lamports, wallet.buy_slippage_bps)
    time.sleep(1.0)
    after = get_token_balance_raw(wallet.rpc_url, wallet.pubkey, token_mint)
    received = max(0, after - before)
    if received <= 0:
        received = int(result["out_amount"])
    result["token_raw"] = received
    result["sol_spent"] = sol
    return result


def _sol_delta_from_tx(rpc_url: str, signature: str, owner: str) -> float | None:
    """Native SOL balance change for owner from a confirmed tx (more reliable than poll)."""
    try:
        st = rpc_call(
            rpc_url,
            "getTransaction",
            [
                signature,
                {
                    "encoding": "jsonParsed",
                    "maxSupportedTransactionVersion": 0,
                    "commitment": "confirmed",
                },
            ],
        )
        if not st:
            return None
        meta = st.get("meta") or {}
        if meta.get("err"):
            return None
        msg = (st.get("transaction") or {}).get("message") or {}
        keys = msg.get("accountKeys") or []
        pre = meta.get("preBalances") or []
        post = meta.get("postBalances") or []
        for i, k in enumerate(keys):
            pub = k["pubkey"] if isinstance(k, dict) else str(k)
            if pub == owner and i < len(pre) and i < len(post):
                return (int(post[i]) - int(pre[i])) / 1e9
    except Exception:  # noqa: BLE001
        return None
    return None


def sell_token_all(wallet: WalletEnv, token_mint: str, amount_raw: int | None = None) -> dict:
    raw = amount_raw
    if raw is None:
        raw = get_token_balance_raw(wallet.rpc_url, wallet.pubkey, token_mint)
    if raw <= 0:
        raise RuntimeError("no token balance to sell")
    before_sol = get_sol_balance(wallet.rpc_url, wallet.pubkey)
    result = swap_exact_in(wallet, token_mint, WSOL, raw, wallet.sell_slippage_bps)
    time.sleep(1.5)
    after_sol = get_sol_balance(wallet.rpc_url, wallet.pubkey)
    delta = after_sol - before_sol
    # Prefer on-chain tx balance delta (wrap/unwrap timing often makes poll show 0).
    tx_delta = _sol_delta_from_tx(wallet.rpc_url, result["signature"], wallet.pubkey)
    if tx_delta is not None:
        sol_received = tx_delta
    else:
        sol_received = delta
    # Fallback to quoted outAmount if still non-positive but quote exists
    if sol_received <= 0 and result.get("out_amount"):
        sol_received = int(result["out_amount"]) / 1e9
    result["sol_received"] = float(sol_received)
    result["token_raw_sold"] = raw
    return result
