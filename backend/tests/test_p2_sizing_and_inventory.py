"""
Tests unitarios para P2:
1. Inventario neto en vivo (get_net_inventory) desde posiciones OPEN en DB.
2. Dimensionamiento dinámico (_compute_dynamic_leg_size_usd) por edge, profundidad y equity.
"""

import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.strategy.maker_two_leg_strategy import MakerTwoLegStrategy


class TestMakerP2SizingAndInventory(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.db.get_total_equity_usd.return_value = 50.0
        self.db.get_open_positions.return_value = []
        self.strat = MakerTwoLegStrategy(
            symbol="CRYPTO",
            min_edge_pct=0.015,
            position_size_usd=0.35,
            leg_size_min_usd=0.20,
            leg_size_max_usd=0.60,
            db=self.db,
            worker_id="worker_6",
            observation_only=False,
        )

    def test_live_inventory_skew_from_db(self):
        self.db.get_open_positions.return_value = [
            {"id": 1, "symbol": "limitless_crypto_btc-15m_YES", "amount": 4.0},
            {"id": 2, "symbol": "limitless_crypto_btc-15m_NO", "amount": 1.5},
        ]
        q = self.strat.get_net_inventory("btc-15m")
        self.assertAlmostEqual(q, 2.5, places=4)

    def test_dynamic_sizing_scales_with_edge_and_caps_by_equity_and_depth(self):
        # Edge alto (3% vs 1.5% min = 1.5x -> 0.35 * 1.5 = 0.525) con libro profundo y equity $50
        sz_high = self.strat._compute_dynamic_leg_size_usd(net_edge=0.03, yes_depth=10.0, no_depth=10.0)
        self.assertAlmostEqual(sz_high, 0.525, places=4)

        # Libro delgado ($1.00 * 25% = $0.25) limita el tamaño
        sz_thin = self.strat._compute_dynamic_leg_size_usd(net_edge=0.03, yes_depth=1.0, no_depth=10.0)
        self.assertAlmostEqual(sz_thin, 0.25, places=4)

        # Equity bajo ($2.50 * 10% = $0.25) limita el tamaño
        self.db.get_total_equity_usd.return_value = 2.50
        sz_low_eq = self.strat._compute_dynamic_leg_size_usd(net_edge=0.03, yes_depth=10.0, no_depth=10.0)
        self.assertAlmostEqual(sz_low_eq, 0.25, places=4)

        # Nunca baja de leg_size_min_usd ($0.20)
        self.db.get_total_equity_usd.return_value = 0.50
        sz_floor = self.strat._compute_dynamic_leg_size_usd(net_edge=0.015, yes_depth=0.40, no_depth=0.40)
        self.assertAlmostEqual(sz_floor, 0.20, places=4)


if __name__ == "__main__":
    unittest.main()
