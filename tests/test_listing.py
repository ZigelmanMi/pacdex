"""Offline tests for Pacdex listing logic (no RPC required)."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.listing_live import LiveConfig, _should_exit
from src.listing_paper import (
    ListingConfig,
    evaluate_entry_timing,
    init_listing,
    manage_position,
    passes_early_filter,
)


class PacdexTests(unittest.TestCase):
    def test_stop_loss_closes_with_confirms(self):
        path = ROOT / "data" / "listing_paper_state_test.json"
        path.unlink(missing_ok=True)
        cfg = ListingConfig(
            starting_cash=50.0,
            buy_usd=10.0,
            stop_loss_mult=0.5,
            stop_no_growth=True,
            stop_confirm_steps=2,
            stop_min_hold_min=0.0,
            tp1_mult=1.5,
            tp1_frac=1.0,
        )
        state = init_listing(cfg, path=path, force=True)
        pos = {
            "id": "sl-1",
            "pair": "PAIR",
            "token": "TOK",
            "symbol": "TEST",
            "dex": "pump",
            "entry": 1.0,
            "entry_ts": state.created_at,
            "tokens_total": 9.9,
            "tokens_rem": 9.9,
            "tp1_done": False,
            "tp2_done": False,
            "realized_usd": 0.0,
            "mark": 1.0,
        }
        state.positions = [pos]
        manage_position(state, cfg, pos, 0.40)
        self.assertEqual(len(state.positions), 1)
        manage_position(state, cfg, pos, 0.38)
        self.assertEqual(len(state.positions), 0)
        self.assertEqual(state.closed_trades[-1]["reason"], "stop_loss")
        path.unlink(missing_ok=True)

    def test_entry_timing_rejects_chase_and_peak(self):
        cfg = ListingConfig(max_mark_vs_create=3.0, max_entry_vs_peak=0.85)
        ok, reason, m = evaluate_entry_timing(cfg, mark=4.0, create_open=1.0, early_mult=5.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "chase_high")
        ok, reason, m = evaluate_entry_timing(cfg, mark=2.9, create_open=1.0, early_mult=3.2)
        self.assertFalse(ok)
        self.assertEqual(reason, "near_peak")
        ok, reason, m = evaluate_entry_timing(cfg, mark=2.0, create_open=1.0, early_mult=5.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_early_filter_defers_young(self):
        cfg = ListingConfig(min_confirm_age_min=5.0, min_vol_5m_usd=2000.0, min_early_mult=1.5)
        ok, reason, _ = passes_early_filter(
            {"pair": "X", "age_min": 2.0, "liq_usd": 0, "created_ms": 1},
            cfg,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "too_young")

    def test_time_stop_cuts_flat_bag(self):
        cfg = LiveConfig(
            tp1_mult=1.6,
            stop_loss_mult=0.35,
            stop_min_hold_min=12.0,
            time_stop_min=45.0,
            time_stop_min_mult=1.15,
            max_hold_min=90,
        )
        flat = {
            "entry": 1.0,
            "entry_ts": (datetime.now(timezone.utc) - timedelta(minutes=50)).isoformat(),
            "below_sl_streak": 0,
            "peak_mult": 1.05,
        }
        self.assertEqual(_should_exit(cfg, flat, 1.05), "time_stop")
        alive = {
            "entry": 1.0,
            "entry_ts": (datetime.now(timezone.utc) - timedelta(minutes=50)).isoformat(),
            "below_sl_streak": 0,
            "peak_mult": 1.25,
        }
        self.assertIsNone(_should_exit(cfg, alive, 1.20))


if __name__ == "__main__":
    unittest.main()
