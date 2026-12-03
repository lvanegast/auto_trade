"""
Tests unitarios para P1:
1. DatabaseManager ThreadedConnectionPool y limpieza de conexiones cerradas.
2. User WebSocket Channel (_handle_ws_order_event) despertando _maker_fast_sync.
"""

import asyncio
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.database.connection import DatabaseManager
from src.engine.maker_taker_coordinator import maker_taker_coordinator, RestingMakerOrder
from src.engine.redeem_executor import OnChainNonceManager


class TestThreadedPool(unittest.TestCase):
    def test_pool_uses_threaded_pool_and_closes_broken_conn(self):
        with patch("src.database.connection.ThreadedConnectionPool") as mock_pool_cls, \
             patch.object(DatabaseManager, "init_db"):
            mock_pool = MagicMock()
            mock_pool_cls.return_value = mock_pool

            db = DatabaseManager(use_sqlite=False)
            mock_pool_cls.assert_called_once()
            _, kwargs = mock_pool_cls.call_args
            self.assertEqual(kwargs["minconn"], 2)
            self.assertEqual(kwargs["maxconn"], 20)

            broken_conn = MagicMock(closed=1)
            db._return_connection(broken_conn)
            mock_pool.putconn.assert_called_once_with(broken_conn, close=True)

            healthy_conn = MagicMock(closed=0)
            db._return_connection(healthy_conn)
            mock_pool.putconn.assert_called_with(healthy_conn, close=False)


class TestMakerWSOrderEvent(unittest.IsolatedAsyncioTestCase):
    async def test_ws_order_event_wakes_on_matching_order_only(self):
        from src.engine.supervisor import TradingWorker

        worker = TradingWorker.__new__(TradingWorker)
        worker.worker_id = "worker_ws_test"
        worker._maker_fill_wakeup = asyncio.Event()

        maker_taker_coordinator.register_order(
            RestingMakerOrder(
                order_id="ord_match_1",
                worker_id="worker_ws_test",
                market_slug="btc-15m",
                token_id="tok1",
                side="BUY",
                price=0.49,
                spend_amount=1.0,
                shares=2.0,
                leg_name="YES",
                hedge_token_id="tok2",
                hedge_leg_name="NO",
                hedge_max_price=0.49,
            )
        )

        try:
            # Evento de otra orden: NO debe despertar
            worker._handle_ws_order_event({
                "source": "OME",
                "type": "UPDATE",
                "orderId": "ord_other_999",
            })
            self.assertFalse(worker._maker_fill_wakeup.is_set())

            # Evento SETTLEMENT MINED de nuestra orden: SÍ debe despertar
            worker._handle_ws_order_event({
                "source": "SETTLEMENT",
                "type": "MINED",
                "orderId": "ord_match_1",
            })
            self.assertTrue(worker._maker_fill_wakeup.is_set())

            # También despierta si viene en makerMatches
            worker._maker_fill_wakeup.clear()
            worker._handle_ws_order_event({
                "source": "SETTLEMENT",
                "type": "MINED",
                "orderId": "taker_xyz",
                "makerMatches": [{"orderId": "ord_match_1"}],
            })
            self.assertTrue(worker._maker_fill_wakeup.is_set())
        finally:
            maker_taker_coordinator.unregister_order("ord_match_1")


class TestOnChainNonceManager(unittest.TestCase):
    def test_monotonic_nonce_and_rollback(self):
        mgr = OnChainNonceManager()
        w3 = MagicMock()
        w3.eth.get_transaction_count.return_value = 42
        addr = "0x247868fF939D5E9791364cDD4C2Ee11f1Dc5c6Bd"

        n1 = mgr.next_nonce(w3, addr)
        n2 = mgr.next_nonce(w3, addr)
        self.assertEqual(n1, 42)
        self.assertEqual(n2, 43)

        # Rollback de n2 si falló el envío
        mgr.rollback(addr, n2)
        n2_retry = mgr.next_nonce(w3, addr)
        self.assertEqual(n2_retry, 43)


if __name__ == "__main__":
    unittest.main()
