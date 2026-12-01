import os
import sys

# Asegurar backend en path
test_dir = os.path.dirname(os.path.abspath(__file__))
backend_dir = os.path.abspath(os.path.join(test_dir, ".."))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)
if os.path.abspath("backend") not in sys.path:
    sys.path.insert(0, os.path.abspath("backend"))

import unittest
from unittest.mock import MagicMock, patch

from src.core.security import SecurityGuard
from src.database.connection import DatabaseManager


class TestAuditFixesComprehensive(unittest.TestCase):
    def setUp(self):
        # Usar BD SQLite en memoria para test aislado
        self.db = DatabaseManager(use_sqlite=True, db_path=":memory:")
        self.guard = SecurityGuard(db=self.db)

    def test_no_double_counting_pnl(self):
        """Verifica que el reporte de PnL ocurre únicamente en close_position y no duplicado."""
        worker_id = "worker_test_nodouble"
        self.guard._daily_pnl[worker_id] = 0.0

        with patch("src.core.security.security_guard.record_pnl") as mock_record_pnl:
            # 1. Abrir posición
            pos_id = self.db.save_open_position(
                worker_id=worker_id,
                symbol="BTC-USDC",
                side="BUY",
                entry_price=0.50,
                amount=10.0,
            )

            # 2. Cerrar posición con ganancia (+1.00 USD)
            res = self.db.close_position(
                pos_id=pos_id,
                exit_price=0.60,
                exit_reason="TP",
                worker_id=worker_id,
            )

            # Verificar que close_position llamó a record_pnl exactamente 1 vez con 1.00
            self.assertEqual(mock_record_pnl.call_count, 1)
            self.assertEqual(mock_record_pnl.call_args[0][0], worker_id)
            self.assertAlmostEqual(mock_record_pnl.call_args[0][1], 1.0, places=4)
            self.assertAlmostEqual(res["pnl"], 1.0, places=4)

    def test_equity_mark_to_market(self):
        """Verifica que get_total_equity_usd incluye efectivo + valor mark-to-market de posiciones abiertas."""
        worker_id = "worker_test_equity"

        # 1. Registrar saldo inicial: 3.00 USDC libre
        self.db.update_portfolio("USDC", free_balance=3.00, locked_balance=0.0, worker_id=worker_id)
        equity_before = self.db.get_total_equity_usd(worker_id=worker_id)
        self.assertAlmostEqual(equity_before, 3.00, places=4)

        # 2. El bot compra tokens: el USDC baja a 1.00, y tiene 4 tokens a 0.50 c/u (2.00 USD en tokens)
        self.db.update_portfolio("USDC", free_balance=1.00, locked_balance=0.0, worker_id=worker_id)
        self.db.save_open_position(
            worker_id=worker_id,
            symbol="limitless_crypto_btc_YES",
            side="BUY",
            entry_price=0.50,
            amount=4.0,
        )

        # 3. El equity total debe ser 1.00 (cash) + 2.00 (inventario) = 3.00 (sin falso drawdown del 66%)
        equity_after = self.db.get_total_equity_usd(worker_id=worker_id)
        self.assertAlmostEqual(equity_after, 3.00, places=4)

    def test_settled_zero_lost_position_records_loss_and_triggers_stop(self):
        """Verifica que una posición perdedora resuelta a 0.00 reporta su pérdida total a SecurityGuard y frena el trading."""
        worker_id = "worker_test_lost"
        guard = SecurityGuard(db=self.db)
        guard.max_daily_loss_usd = 2.00  # Límite de pérdida diaria: $2.00

        # Abrir posición con costo de $2.50 (5 contracts a $0.50)
        pos_id = self.db.save_open_position(
            worker_id=worker_id,
            symbol="limitless_crypto_eth_NO",
            side="BUY",
            entry_price=0.50,
            amount=5.0,
        )

        with patch("src.core.security.security_guard", guard):
            # Cerrar la posición perdedora en settlement a 0.00
            res = self.db.close_position(
                pos_id=pos_id,
                exit_price=0.00,
                exit_reason="Settled LOST (YES)",
                worker_id=worker_id,
            )

            # La pérdida calculada debe ser exacto -2.50 USD
            self.assertAlmostEqual(res["pnl"], -2.50, places=4)

            # El guardián debe haber registrado -2.50 USD
            self.assertAlmostEqual(guard._daily_pnl.get(worker_id, 0.0), -2.50, places=4)

            # can_trade DEBE bloquear al worker por superar el límite diario de $2.00
            can_trade, reason = guard.can_trade(worker_id=worker_id)
            self.assertFalse(can_trade)
            self.assertIn("alcanzó límite diario de pérdidas", reason)

    def test_drawdown_check_halts_worker(self):
        """Verifica que check_worker_drawdown detecta caída > 20% y detiene al worker."""
        worker_id = "worker_test_dd"
        guard = SecurityGuard(db=self.db)
        guard.max_drawdown_pct = 0.20  # 20%

        # Peak equity: $10.00
        guard._worker_peak_equity[worker_id] = 10.00

        # Equity actual: $7.50 (caída del 25% > 20%)
        can_continue = guard.check_worker_drawdown(worker_id, current_equity=7.50, peak_equity=10.00)
        self.assertFalse(can_continue)

        # can_trade debe rechazar
        can_trade, reason = guard.can_trade(worker_id=worker_id)
        self.assertFalse(can_trade)
        self.assertIn("Trading detenido", reason)

    def test_state_persistence_across_restarts(self):
        """Verifica que el P&L acumulado y los picos de equity se persisten en DB y sobreviven reinicios."""
        worker_id = "worker_test_persist"
        guard1 = SecurityGuard(db=self.db)
        guard1.record_pnl(worker_id, -1.25)
        guard1._worker_peak_equity[worker_id] = 5.50
        guard1._persist_state(worker_id)

        # Simular reinicio del bot creando una nueva instancia de SecurityGuard con la misma DB
        guard2 = SecurityGuard(db=self.db)
        self.assertAlmostEqual(guard2._daily_pnl.get(worker_id, 0.0), -1.25, places=4)
        self.assertAlmostEqual(guard2._worker_peak_equity.get(worker_id, 0.0), 5.50, places=4)

    def test_close_position_fail_closed_if_record_pnl_fails(self):
        """Verifica que close_position lanza RuntimeError en vez de continuar silenciosamente si record_pnl falla."""
        worker_id = "worker_test_failclosed"
        pos_id = self.db.save_open_position(
            worker_id=worker_id,
            symbol="BTC-USDC",
            side="BUY",
            entry_price=0.50,
            amount=2.0,
        )

        with patch("src.core.security.security_guard.record_pnl", side_effect=Exception("DB connection dropped")):
            with self.assertRaises(RuntimeError):
                self.db.close_position(
                    pos_id=pos_id,
                    exit_price=0.40,
                    exit_reason="STOP",
                    worker_id=worker_id,
                )

    def test_cancel_all_hooks_invoked_on_halt(self):
        """Verifica que los hooks de cancelación masiva registrados se ejecutan al detener trading."""
        guard = SecurityGuard(db=self.db)
        hook_called = []

        def my_cancel_hook(reason):
            hook_called.append(reason)

        guard.register_cancel_all_hook(my_cancel_hook)
        guard._halt_all("Límite diario alcanzado")

        self.assertEqual(len(hook_called), 1)
        self.assertIn("Límite diario alcanzado", hook_called[0])

    def test_exposure_limit_blocks_new_quotes_when_resting_orders_exist(self):
        """Verifica que MakerTwoLegStrategy no emite nuevas órdenes si ya hay órdenes resting activas."""
        from src.strategy.maker_two_leg_strategy import MakerTwoLegStrategy
        from src.engine.maker_taker_coordinator import maker_taker_coordinator, RestingMakerOrder
        from src.events import PriceUpdateEvent

        worker_id = "worker_6"
        strategy = MakerTwoLegStrategy(
            symbol="BTC",
            db=self.db,
            worker_id=worker_id,
            observation_only=False,
        )

        # Simular que hay una orden resting activa
        maker_taker_coordinator.register_order(
            RestingMakerOrder(
                order_id="order_resting_123",
                worker_id=worker_id,
                market_slug="crypto-btc-15m",
                token_id="tok1",
                side="BUY",
                price=0.48,
                spend_amount=0.50,
                shares=1.0,
                leg_name="YES",
                hedge_token_id="tok2",
                hedge_leg_name="NO",
                hedge_max_price=0.51,
            )
        )

        event = PriceUpdateEvent(
            symbol="crypto-btc-15m",
            price=0.50,
            bid=0.48,
            ask=0.51,
        )
        event.bid_size = 100.0
        event.ask_size = 100.0
        event.market_volume = 1000.0

        sig = strategy.on_price_update(event)
        # Debe bloquear la emisión por haber una orden resting activa
        self.assertIsNone(sig)

        # Limpiar coordinador
        maker_taker_coordinator.unregister_order("order_resting_123")


if __name__ == "__main__":
    unittest.main()
