"""
Tests unitarios para P0:
1. Merge CTF (RedeemExecutor.merge_positions & _close_merged_positions_in_db)
2. Startup Reconciliation (TradingWorker._startup_reconcile)
"""

import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.engine.redeem_executor import RedeemExecutor, check_gas_profitability


class TestCTFMerge(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = MagicMock()
        self.executor = RedeemExecutor(self.db, "worker_6")

    async def test_merge_rejects_invalid_params(self):
        res = await self.executor.merge_positions(condition_id="", shares=1.0, market_slug="btc-15m")
        self.assertFalse(res.success)
        self.assertIn("Invalid merge parameters", res.error)

        res2 = await self.executor.merge_positions(condition_id="0x" + "ab" * 32, shares=0.0, market_slug="btc-15m")
        self.assertFalse(res2.success)
        self.assertIn("Invalid merge parameters", res2.error)

    async def test_merge_requires_private_key(self):
        with patch.dict(os.environ, {"LIMITLESS_PRIVATE_KEY": ""}, clear=False):
            res = await self.executor.merge_positions(
                condition_id="0x" + "ab" * 32,
                shares=2.5,
                market_slug="btc-15m",
            )
            self.assertFalse(res.success)
            self.assertEqual(res.error, "LIMITLESS_PRIVATE_KEY not set")

    def test_close_merged_positions_in_db_requires_both_legs(self):
        self.db.get_open_positions.return_value = [
            {"id": 1, "symbol": "eth-15m_YES"},
        ]
        self.executor._close_merged_positions_in_db("eth-15m")
        self.db.close_position.assert_not_called()

        self.db.get_open_positions.return_value = [
            {"id": 1, "symbol": "eth-15m_YES"},
            {"id": 2, "symbol": "eth-15m_NO"},
        ]
        self.executor._close_merged_positions_in_db("eth-15m")
        self.assertEqual(self.db.close_position.call_count, 2)
        self.db.close_position.assert_any_call(
            1, 0.5, exit_reason="CTF Merge (YES+NO -> $1.00 USDC)", worker_id="worker_6"
        )
        self.db.close_position.assert_any_call(
            2, 0.5, exit_reason="CTF Merge (YES+NO -> $1.00 USDC)", worker_id="worker_6"
        )


class TestStartupReconcile(unittest.IsolatedAsyncioTestCase):
    async def test_startup_reconcile_cancels_orphans_and_detects_untracked_tokens(self):
        from src.engine.supervisor import TradingWorker

        worker = TradingWorker.__new__(TradingWorker)
        worker.worker_id = "worker_6"
        worker.symbol = "CRYPTO"
        worker.db = MagicMock()
        worker.db.get_open_positions.return_value = [
            {"id": 10, "symbol": "btc-15m-test_YES"},
        ]

        mock_order_client = MagicMock()
        mock_order_client.cancel_all = AsyncMock()

        mock_client = MagicMock()
        mock_client.new_order_client.return_value = mock_order_client
        mock_client.portfolio.get_clob_positions = AsyncMock(return_value=[
            {
                "market": {"slug": "btc-15m-test", "status": "ACTIVE"},
                "tokensBalance": {"yes": 0, "no": 5_000_000},  # NO sin registro en DB
            }
        ])

        mock_cm = MagicMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_client)
        mock_cm.__aexit__ = AsyncMock(return_value=None)

        env = {
            "LIMITLESS_API_KEY": "k",
            "LIMITLESS_API_SECRET": "s",
            "LIMITLESS_PRIVATE_KEY": "0x" + "11" * 32,
        }
        with patch.dict(os.environ, env, clear=False), \
             patch("limitless_sdk.Client", return_value=mock_cm):
            await worker._startup_reconcile()

        mock_order_client.cancel_all.assert_awaited_once_with("btc-15m-test")
        # Debe registrar WARNING por DB con 0 tokens en CLOB y CRITICAL por tokens huérfanos en CLOB
        levels = [call.args[0] for call in worker.db.log.call_args_list]
        self.assertIn("WARNING", levels)
        self.assertIn("CRITICAL", levels)
        self.assertIn("INFO", levels)


class TestGasSpikeGuard(unittest.TestCase):
    def test_allows_normal_base_gas_and_blocks_spikes(self):
        # Normal Base gas: 0.02 gwei (~$0.015 for 220k gas) on $1.00 USDC -> OK
        self.assertIsNone(check_gas_profitability(int(0.02e9), 220_000, expected_usdc=1.0))

        # Gas spike: 8.0 gwei > max 5.0 gwei -> blocked
        err_spike = check_gas_profitability(int(8.0e9), 220_000, expected_usdc=100.0)
        self.assertIsNotNone(err_spike)
        self.assertIn("Gas spike guard", err_spike)

        # Profitability guard: 1.0 gwei * 220k gas * $3500 = $0.77 > 10% of $0.50 -> blocked
        err_profit = check_gas_profitability(int(1.0e9), 220_000, expected_usdc=0.50)
        self.assertIsNotNone(err_profit)
        self.assertIn("Gas profitability guard", err_profit)


if __name__ == "__main__":
    unittest.main()
