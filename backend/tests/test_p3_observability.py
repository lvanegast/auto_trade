"""
Tests unitarios para P3:
Observabilidad (collect_health_snapshot & format_prometheus_metrics).
"""

import os
import sys
import time
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.engine.observability import collect_health_snapshot, format_prometheus_metrics


class TestObservabilityP3(unittest.TestCase):
    def test_healthy_snapshot_and_prometheus_format(self):
        worker = MagicMock()
        worker.is_running = True
        worker.feeder_type = "maker_two_leg"
        worker.last_equity_sync_ts = time.time() - 5.0

        engine = MagicMock()
        engine.workers = {"worker_6": worker}

        db = MagicMock()
        db.get_total_equity_usd.return_value = 25.5

        sec = MagicMock()
        sec._daily_pnl = {"worker_6": 1.25}

        cb = MagicMock()
        cb.is_tripped = False

        coord = MagicMock()
        coord.get_active_orders.return_value = [MagicMock()]

        snap = collect_health_snapshot(engine, db, sec, cb, coord)
        self.assertEqual(snap["status"], "ok")
        self.assertTrue(snap["db_healthy"])
        self.assertEqual(snap["stale_workers"], [])
        self.assertEqual(snap["workers"]["worker_6"]["resting_orders"], 1)

        prom = format_prometheus_metrics(snap)
        self.assertIn("bot_db_healthy 1", prom)
        self.assertIn('bot_worker_equity_usd{worker_id="worker_6"} 25.5', prom)
        self.assertIn('bot_worker_resting_orders{worker_id="worker_6"} 1', prom)

    def test_stale_worker_marks_degraded(self):
        worker = MagicMock()
        worker.is_running = True
        worker.feeder_type = "maker_two_leg"
        worker.last_equity_sync_ts = time.time() - 120.0  # > 90s

        engine = MagicMock()
        engine.workers = {"worker_6": worker}

        db = MagicMock()
        db.get_total_equity_usd.return_value = 10.0

        snap = collect_health_snapshot(engine, db, MagicMock(), None, None)
        self.assertEqual(snap["status"], "degraded")
        self.assertEqual(snap["stale_workers"], ["worker_6"])

    def test_circuit_breaker_is_tripped_marks_degraded(self):
        engine = MagicMock()
        engine.workers = {}
        db = MagicMock()
        db.get_total_equity_usd.return_value = 10.0
        cb = MagicMock()
        cb.is_tripped = True

        snap = collect_health_snapshot(engine, db, MagicMock(), cb, None)
        self.assertTrue(snap["circuit_breaker_tripped"])
        self.assertEqual(snap["status"], "degraded")


if __name__ == "__main__":
    unittest.main()
