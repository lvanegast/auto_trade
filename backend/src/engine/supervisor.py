import asyncio
import os
import requests
import uuid
import datetime
import time

# Load .env from project root before anything else
from dotenv import load_dotenv as _ld
_load_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_ld(os.path.join(_load_dir, ".env"), override=True)

# Forzar aceleración a 5.0 segundos para evitar Rate Limits de Cloudflare en la API de Limitless
os.environ["SPORTS_POLL_INTERVAL"] = "5.0"
os.environ["ORACLE_POLL_INTERVAL"] = "5.0"
import src.utils.limitless_api_helper  # Parche dinámico para SDK de Limitless
from src.database import DatabaseManager
from src.events import SignalEvent
from src.strategy.lead_lag_arbitrage import LeadLagArbitrageStrategy
from src.strategy.cross_platform_arb import CrossPlatformArbitrageStrategy
from src.feeders.mock_feeder import MockFeeder
from src.feeders.oanda_feeder import OandaFeeder
from src.feeders.ig_feeder import IGFeeder
from src.feeders.alpaca_feeder import AlpacaFeeder
from src.feeders.kalshi_feeder import KalshiFeeder
from src.feeders.binance_feeder import BinanceFeeder
from src.feeders.polymarket_feeder import PolymarketFeeder
from src.feeders.limitless_feeder import LimitlessFeeder
from src.feeders.limitless_sports_feeder import LimitlessSportsFeeder
from src.feeders.limitless_ws_feeder import LimitlessWebSocketFeeder
from src.feeders.binary_arb_feeder import LimitlessOracleFeeder
from src.strategy.sports_arb import SportsArbitrageStrategy
from src.strategy.cross_platform_arb import CrossPlatformArbitrageStrategy
from src.strategy.binary_arb_strategy import OracleMomentumStrategy
from src.strategy.market_making_strategy import MarketMakingStrategy
from src.core.security import security_guard
from src.websocket_server import ws_server, make_event


class TradingWorker:
    def __init__(
        self,
        worker_id: str,
        name: str,
        symbol: str,
        feeder_type: str,
        db: DatabaseManager,
    ):
        self.worker_id = worker_id
        self.name = name
        self.symbol = symbol.upper()
        self.feeder_type = feeder_type.lower()
        self.db = db
        if db and not getattr(security_guard, "db", None):
            security_guard.db = db
        self.queue = asyncio.Queue()

        self.base_asset, self.quote_asset = self._parse_symbol()

        self.strategy = self._build_strategy()
        self.feeder = self._build_feeder()

        self.is_running = False
        self.engine_task = None
        self.feeder_task = None
        self.sync_task = None
        self.last_bid = 0.0
        self.last_ask = 0.0
        self.trading_mode = os.getenv("ALPACA_TRADING_MODE", "paper").lower()

        # Cliente de ejecución para Alpaca
        self.alpaca_client = None
        self.execution_type = os.getenv("EXECUTION_TYPE", "alpaca").lower()
        if self.feeder_type == "alpaca" and self.execution_type == "alpaca":
            from alpaca.trading.client import TradingClient

            api_key = os.getenv("ALPACA_API_KEY")
            secret_key = os.getenv("ALPACA_SECRET_KEY")
            trading_mode = os.getenv("ALPACA_TRADING_MODE", "paper").lower()
            is_paper = trading_mode == "paper"

            if api_key and secret_key and "your_alpaca" not in api_key:
                self.alpaca_client = TradingClient(api_key, secret_key, paper=is_paper)
                self.db.log(
                    "INFO",
                    f"Cliente de ejecución de Alpaca inicializado (Modo: {trading_mode.upper()}).",
                    self.worker_id,
                )
            else:
                self.db.log(
                    "WARNING",
                    "Cliente de ejecución de Alpaca no configurado debido a credenciales faltantes o por defecto.",
                    self.worker_id,
                )

        # Credenciales de OANDA
        self.oanda_account_id = os.getenv("OANDA_ACCOUNT_ID")
        self.oanda_token = os.getenv("OANDA_API_TOKEN")
        self.oanda_env = os.getenv("OANDA_ENV", "practice").lower()
        if self.oanda_env == "trade":
            self.oanda_rest_url = (
                f"https://api-fxtrade.oanda.com/v3/accounts/{self.oanda_account_id}"
            )
        else:
            self.oanda_rest_url = (
                f"https://api-fxpractice.oanda.com/v3/accounts/{self.oanda_account_id}"
            )

        # Credenciales de Kalshi
        self.kalshi_api_key_id = os.getenv("KALSHI_API_KEY_ID")
        self.kalshi_private_key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH")
        self.kalshi_env = os.getenv("KALSHI_ENV", "demo").lower()
        if self.kalshi_env == "prod":
            self.kalshi_rest_url = "https://external-api.kalshi.com/trade-api/v2"
        else:
            self.kalshi_rest_url = "https://external-api.demo.kalshi.co/trade-api/v2"

        # Saldo virtual inicial
        self._init_portfolio()

        # Watchdog y seguridad fail-closed
        self.last_equity_sync_ts = time.time()
        security_guard.register_cancel_all_hook(self.cancel_all_resting_orders)

    def _build_strategy(self):
        """Instancia la estrategia según feeder_type. Extraído del __init__ para
        no mezclar selección de estrategia, selección de feeder y setup de
        credenciales en un solo bloque de 200+ líneas."""
        if self.feeder_type == "limitless_ws":
            from src.strategy.atomic_crypto_arb import AtomicCryptoArbStrategy
            return AtomicCryptoArbStrategy(
                self.symbol,
                min_profit_target=float(os.getenv("CRYPTO_MAKER_EDGE", "0.01")),
                position_size_usd=float(os.getenv("CRYPTO_MAKER_SIZE", "1.0")),
                leg_size_min_usd=float(os.getenv("CRYPTO_LEG_MIN_USD", "1.0")),
                leg_size_max_usd=float(os.getenv("CRYPTO_LEG_MAX_USD", "3.0")),
                db=self.db,
                worker_id=self.worker_id,
                observation_only=True,
            )
        elif self.feeder_type in ("kalshi", "polymarket", "limitless"):
            min_edge = float(os.getenv("MIN_ARB_EDGE_PCT", "0.03"))
            position_size = float(os.getenv("ARB_POSITION_SIZE_PCT", "0.5"))
            return CrossPlatformArbitrageStrategy(
                self.symbol,
                feeder_type=self.feeder_type,
                min_edge_pct=min_edge,
                position_size_pct=position_size,
                db=self.db,
                worker_id=self.worker_id,
                # Mismo motivo que limitless_sports: sin esto la orden se bloquea
                # en _execute_order sin dejar registro, y nunca llega el resultado.
                observation_only=True,
            )
        elif self.feeder_type == "limitless_sports":
            min_edge = float(os.getenv("SPORTS_ARB_EDGE_PCT", "0.03"))
            position_size_usd = float(os.getenv("SPORTS_POSITION_SIZE_USD", "10.0"))
            return SportsArbitrageStrategy(
                self.symbol,
                feeder_type=self.feeder_type,
                min_edge_pct=min_edge,
                position_size_usd=position_size_usd,
                db=self.db,
                worker_id=self.worker_id,
                # Sin esto, la orden se bloquea silenciosamente en _execute_order
                # (ALLOWED_REAL_WORKERS vacío) sin dejar registro en DB, y el
                # monitor de resoluciones nunca tiene nada que verificar después.
                observation_only=True,
            )
        elif self.feeder_type == "binary_arb":
            return OracleMomentumStrategy(
                self.symbol,
                db=self.db,
                worker_id=self.worker_id,
            )
        elif self.feeder_type == "maker_making":
            return MarketMakingStrategy(
                self.symbol,
                position_size_usd=float(os.getenv("MM_POSITION_SIZE_USD", "25.0")),
                half_spread_pct=float(os.getenv("MM_HALF_SPREAD_PCT", "0.02")),
                min_spread_pct=float(os.getenv("MM_MIN_SPREAD_PCT", "0.01")),
                max_inventory=int(os.getenv("MM_MAX_INVENTORY", "5")),
                cooldown_seconds=float(os.getenv("MM_COOLDOWN_SECONDS", "30.0")),
                min_edge_pct=float(os.getenv("MM_MIN_EDGE_PCT", "0.005")),
                db=self.db,
                worker_id=self.worker_id,
            )
        else:
            return LeadLagArbitrageStrategy(
                self.symbol, db=self.db, worker_id=self.worker_id
            )

    def _build_feeder(self):
        """Instancia el feeder según feeder_type. Extraído del __init__ (ver
        _build_strategy) — mismo motivo: separar responsabilidades del constructor."""
        if self.feeder_type == "oanda":
            return OandaFeeder(self.symbol, self.queue)
        elif self.feeder_type == "ig":
            return IGFeeder(self.symbol, self.queue)
        elif self.feeder_type == "alpaca":
            return AlpacaFeeder(self.symbol, self.queue)
        elif self.feeder_type == "kalshi":
            return KalshiFeeder(self.symbol, self.queue)
        elif self.feeder_type == "binance":
            return BinanceFeeder(self.symbol, self.queue)
        elif self.feeder_type == "polymarket":
            return PolymarketFeeder(self.symbol, self.queue)
        elif self.feeder_type == "limitless":
            return LimitlessFeeder(self.symbol, self.queue)
        elif self.feeder_type == "limitless_ws":
            return LimitlessWebSocketFeeder(self.symbol, self.queue)
        elif self.feeder_type == "limitless_sports":
            return LimitlessSportsFeeder(self.symbol, self.queue)
        elif self.feeder_type == "resolution_sniper":
            from src.feeders.resolution_sniper_feeder import ResolutionSniperFeeder
            # El scope del feeder se deriva del symbol del worker:
            # "CRYPTO" -> escanea solo crypto, "SPORTS" -> escanea solo sports, "FINANCE" -> escanea solo finance.
            # Cada worker tiene su propio feeder; NO mezclar categorías.
            scope = self.symbol.lower() if self.symbol.lower() in ("crypto", "sports", "finance") else "crypto"
            return ResolutionSniperFeeder(self.symbol, self.queue, scope=scope)
        elif self.feeder_type == "maker_two_leg":
            from src.feeders.maker_two_leg_feeder import MakerTwoLegFeeder
            return MakerTwoLegFeeder(self.symbol, self.queue)
        elif self.feeder_type == "multi_platform":
            from src.feeders.multi_platform_feeder import MultiPlatformFeeder
            return MultiPlatformFeeder(self.symbol, self.queue)
        elif self.feeder_type == "binary_arb":
            return LimitlessOracleFeeder(self.symbol, self.queue)
        elif self.feeder_type == "maker_making":
            return LimitlessFeeder(self.symbol, self.queue)
        elif self.feeder_type == "hyperliquid":
            from src.feeders.hyperliquid_feeder import HyperliquidFeeder
            return HyperliquidFeeder(self.symbol, self.queue)
        elif self.feeder_type == "dydx":
            from src.feeders.dydx_feeder import DydxFeeder
            return DydxFeeder(self.symbol, self.queue)
        elif self.feeder_type == "forecastex":
            from src.feeders.forecastex_feeder import ForecastExFeeder
            return ForecastExFeeder(self.symbol, self.queue)
        else:
            return MockFeeder(self.symbol, self.queue, interval=1.0)

    def _get_balances(self) -> dict:
        """Balances actuales por asset para este worker (una sola consulta a DB)."""
        return {
            item["asset"]: float(item["free_balance"])
            for item in self.db.get_portfolio(self.worker_id)
        }

    def _parse_symbol(self) -> tuple:
        symbol = self.symbol
        if symbol.isdigit() or self.feeder_type in (
            "polymarket",
            "limitless",
            "limitless_sports",
            "binary_arb",
            "maker_making",
            "maker_two_leg",
            "resolution_sniper",
            "multi_platform",
        ):
            return symbol, "USD"

        if "EURUSD" in symbol:
            return "EUR", "USD"
        elif "GBPUSD" in symbol:
            return "GBP", "USD"

        if "_" in symbol:
            parts = symbol.split("_")
            return parts[0], parts[1]

        if "/" in symbol:
            parts = symbol.split("/")
            return parts[0], parts[1]

        if symbol.startswith("BTC"):
            return "BTC", "USD" if self.feeder_type == "alpaca" else "USDT"
        elif symbol.startswith("EUR"):
            return "EUR", "USD"
        elif symbol.startswith("GBP"):
            return "GBP", "USD"

        # Para Kalshi (ej. INFLATION-26 o FED-26)
        if "-" in symbol:
            parts = symbol.split("-")
            return parts[0], "USD"

        mid = len(symbol) // 2
        return symbol[:mid], symbol[mid:]

    def _update_db_portfolio(
        self, asset: str, free_balance: float, locked_balance: float = 0.0
    ):
        self.db.update_portfolio(
            asset, free_balance, locked_balance, worker_id=self.worker_id
        )

    def _init_portfolio(self):
        # Si usamos cuentas reales/demo conectadas con APIs, la sincronización se hace al iniciar (start)
        if self.alpaca_client and self.feeder_type == "alpaca":
            return
        if self.feeder_type == "oanda" and self.oanda_account_id and self.oanda_token:
            return
        if (
            self.feeder_type == "kalshi"
            and self.kalshi_api_key_id
            and self.kalshi_private_key_path
        ):
            return
        if self.feeder_type in ("limitless", "limitless_sports"):
            return

        portfolio = self.db.get_portfolio(self.worker_id)
        assets = [item["asset"] for item in portfolio]

        if self.quote_asset not in assets:
            self._update_db_portfolio(self.quote_asset, 10000.0)
            self.db.log(
                "INFO",
                f"Portafolio inicializado con 10,000 {self.quote_asset} para simulación.",
                self.worker_id,
            )
        if self.base_asset not in assets:
            self._update_db_portfolio(self.base_asset, 0.0)

    def _restore_position_from_db(self):
        """Restaura el estado de la posición abierta desde la DB al iniciar el worker."""
        pos = self.db.get_open_position_by_worker(self.worker_id)
        if pos:
            self.strategy.last_position = pos["side"]
            self.strategy.entry_price = float(pos["entry_price"])
            if hasattr(self.strategy, "entry_lead_price"):
                self.strategy.entry_lead_price = float(pos["entry_lead_price"])
            self.strategy._position_id = pos["id"]
            from datetime import timezone

            entry_time = pos["entry_time"]
            if entry_time.tzinfo is None:
                entry_time = entry_time.replace(tzinfo=timezone.utc)
            now = datetime.datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            elapsed = (now - entry_time).total_seconds()
            self.strategy.entry_time = asyncio.get_event_loop().time() - elapsed
            self.db.log(
                "INFO",
                f"Posición restaurada desde DB: {pos['side']} @ {pos['entry_price']} (ID: {pos['id']})",
                self.worker_id,
            )

    async def start(self):
        if self.is_running:
            return

        self.is_running = True
        self._init_portfolio()
        self.db.log(
            "INFO",
            f"Iniciando Worker '{self.name}' ({self.feeder_type.upper()}) para {self.symbol}...",
            self.worker_id,
        )

        # Restaurar posición abierta desde DB si existe
        self._restore_position_from_db()

        # Reconciliación al arranque (P0): cancelar órdenes huérfanas y validar cartera CLOB vs DB
        if self.feeder_type in ("limitless", "limitless_sports", "limitless_ws", "maker_two_leg"):
            await self._startup_reconcile()

        # Sincronizar balances reales según corresponda
        try:
            if self.alpaca_client and self.feeder_type == "alpaca":
                await self._sync_alpaca_portfolio()
            elif (
                self.feeder_type == "oanda"
                and self.oanda_account_id
                and self.oanda_token
            ):
                await self._sync_oanda_portfolio()
            elif (
                self.feeder_type == "kalshi"
                and self.kalshi_api_key_id
                and self.kalshi_private_key_path
            ):
                await self._sync_kalshi_portfolio()
        except Exception as e:
            self.db.log(
                "WARNING",
                f"No se pudo sincronizar el portafolio real ({e}). Continuando en modo de simulación.",
                self.worker_id,
            )

        # Pre-cargar historial para evitar arranque en frío
        await self._warm_up_strategy()

        self.engine_task = asyncio.create_task(self._event_loop())
        try:
            self.feeder_task = asyncio.create_task(self.feeder.start())
            # Add error callback to catch silent feeder crashes
            def _feeder_done(t):
                if t.exception():
                    self.db.log("ERROR", f"Feeder task crashed: {t.exception()}", self.worker_id)
            self.feeder_task.add_done_callback(_feeder_done)
        except Exception as e:
            self.db.log("ERROR", f"Failed to create feeder task: {e}", self.worker_id)
        self.sync_task = asyncio.create_task(self._periodic_sync())
        if self.feeder_type == "maker_two_leg":
            self._maker_fill_wakeup = asyncio.Event()
            self.maker_fast_sync_task = asyncio.create_task(self._maker_fast_sync())
            self.maker_ws_listener_task = asyncio.create_task(self._maker_ws_fill_listener())

        # Notificar a clientes WebSocket del cambio de estado
        await ws_server.broadcast(
            self.worker_id,
            make_event(
                "worker_status",
                {
                    "worker_id": self.worker_id,
                    "is_running": True,
                    "symbol": self.symbol,
                    "feeder_type": self.feeder_type,
                    "name": self.name,
                },
            ),
        )

    async def stop(self):
        if not self.is_running:
            return {"orders_cancelled": 0, "open_positions": 0, "details": []}

        self.is_running = False
        self.db.log("INFO", f"Deteniendo Worker '{self.name}'...", self.worker_id)

        # Notificar a clientes WebSocket del cambio de estado
        await ws_server.broadcast(
            self.worker_id,
            make_event(
                "worker_status",
                {
                    "worker_id": self.worker_id,
                    "is_running": False,
                    "symbol": self.symbol,
                    "feeder_type": self.feeder_type,
                    "name": self.name,
                },
            ),
        )

        await self.feeder.stop()

        if self.feeder_task:
            self.feeder_task.cancel()
        if self.engine_task:
            self.engine_task.cancel()
        if self.sync_task:
            self.sync_task.cancel()
        if hasattr(self, "maker_fast_sync_task") and self.maker_fast_sync_task:
            self.maker_fast_sync_task.cancel()
            self.maker_fast_sync_task = None
        if hasattr(self, "maker_ws_listener_task") and self.maker_ws_listener_task:
            self.maker_ws_listener_task.cancel()
            self.maker_ws_listener_task = None

        self.feeder_task = None
        self.engine_task = None
        self.sync_task = None

        # Cancelar órdenes pendientes en Limitless (incluye maker_two_leg)
        orders_cancelled = 0
        if self.feeder_type in ("limitless", "limitless_sports", "limitless_ws", "maker_two_leg"):
            await self.cancel_all_resting_orders("worker_stop")
            try:
                from limitless_sdk.api import HttpClient
                from limitless_sdk.markets import MarketFetcher
                from limitless_sdk.types.api_tokens import HMACCredentials

                api_key = os.getenv("LIMITLESS_API_KEY")
                api_secret = os.getenv("LIMITLESS_API_SECRET")

                if api_key and api_secret:
                    async with HttpClient() as http:
                        http.set_hmac_credentials(HMACCredentials(token_id=api_key, secret=api_secret))
                        fetcher = MarketFetcher(http)

                        # Cancel all orders for current market
                        # Skip if symbol is not a valid market slug (e.g., "SPORTS", "BTCUSDT")
                        if self.symbol and not self.symbol.isupper():
                            try:
                                market = await fetcher.get_market(self.symbol)
                                if market:
                                    from limitless_sdk.orders import OrderClient
                                    from eth_account import Account
                                    private_key = os.getenv("LIMITLESS_PRIVATE_KEY")
                                    if private_key:
                                        wallet = Account.from_key(private_key)
                                        order_client = OrderClient(http_client=http, wallet=wallet, market_fetcher=fetcher)
                                        await order_client.cancel_all(self.symbol)
                                        orders_cancelled = 1  # cancel_all returns void, assume success
                                        self.db.log("INFO", f"[KillSwitch] Órdenes canceladas en {self.symbol}", self.worker_id)
                            except Exception as e:
                                self.db.log("WARNING", f"[KillSwitch] Error cancelando órdenes: {e}", self.worker_id)
            except Exception as e:
                self.db.log("WARNING", f"[KillSwitch] Error al conectar con Limitless: {e}", self.worker_id)

        # Contar posiciones abiertas
        open_positions = []
        try:
            positions = self.db.get_open_positions(worker_id=self.worker_id)
            open_positions = positions if positions else []
        except:
            pass

        # Log CRITICAL si hay posiciones abiertas después de detener
        if open_positions:
            self.db.log(
                "CRITICAL",
                f"[KillSwitch] Worker '{self.name}' detenido con {len(open_positions)} posiciones abiertas. "
                f"Requiere decisión manual para cerrar.",
                self.worker_id,
            )

        return {
            "orders_cancelled": orders_cancelled,
            "open_positions": len(open_positions),
            "open_positions_details": open_positions,
        }

    async def _maker_fast_sync(self):
        """Loop híbrido WS + polling (500ms fallback) para hedge inmediato y scratch unwind de órdenes Maker."""
        from src.engine.maker_taker_coordinator import maker_taker_coordinator
        wakeup = getattr(self, "_maker_fill_wakeup", None)
        while self.is_running:
            try:
                active_orders = maker_taker_coordinator.get_active_orders(self.worker_id)
                if not active_orders:
                    if wakeup:
                        wakeup.clear()
                    await asyncio.sleep(1.0)
                    continue

                # Hay órdenes activas descansando en el libro: sincronización inmediata
                if wakeup:
                    wakeup.clear()
                await self._sync_maker_resting_orders()
                if wakeup:
                    try:
                        await asyncio.wait_for(wakeup.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"[MakerFastSync] {e}")
                await asyncio.sleep(1.0)

    def _handle_ws_order_event(self, event: dict) -> None:
        """Despierta _maker_fast_sync inmediatamente cuando un orderEvent WS afecta nuestras órdenes."""
        if not isinstance(event, dict):
            return
        from src.engine.maker_taker_coordinator import maker_taker_coordinator
        active = maker_taker_coordinator.get_active_orders(self.worker_id)
        if not active:
            return

        active_ids = {str(o.order_id) for o in active}
        ev_order_id = str(event.get("orderId", "") or "")
        matched_ids = set()
        if ev_order_id in active_ids:
            matched_ids.add(ev_order_id)
        for m in event.get("makerMatches") or []:
            if isinstance(m, dict):
                mid = str(m.get("orderId", "") or m.get("makerOrderId", "") or "")
                if mid in active_ids:
                    matched_ids.add(mid)

        if not matched_ids:
            return

        source = event.get("source", "")
        ev_type = event.get("type", "")
        should_wake = (
            (source == "SETTLEMENT" and ev_type in ("MINED", "FAILED"))
            or (source == "OME" and ev_type in ("UPDATE", "CANCELLATION"))
            or bool(event.get("makerMatches"))
        )
        if should_wake:
            wakeup = getattr(self, "_maker_fill_wakeup", None)
            if wakeup:
                wakeup.set()

    async def _maker_ws_fill_listener(self):
        """User WebSocket Channel (subscribe_order_events) para detectar fills en <50ms."""
        api_key = os.getenv("LIMITLESS_API_KEY")
        api_secret = os.getenv("LIMITLESS_API_SECRET")
        if not api_key or not api_secret:
            return

        while self.is_running:
            ws_client = None
            try:
                from limitless_sdk.websocket import WebSocketClient, WebSocketConfig
                from limitless_sdk.types.api_tokens import HMACCredentials

                ws_client = WebSocketClient(
                    WebSocketConfig(auto_reconnect=True),
                    hmac_credentials=HMACCredentials(token_id=api_key, secret=api_secret),
                )
                ws_client.on("orderEvent", self._handle_ws_order_event)
                await ws_client.connect()
                await ws_client.subscribe("subscribe_order_events")
                self.db.log("INFO", "[MakerWS] User WebSocket Channel (subscribe_order_events) conectado.", self.worker_id)

                while self.is_running and ws_client.is_connected():
                    await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.db.log("WARNING", f"[MakerWS] Reconectando User WebSocket ({e})...", self.worker_id)
                await asyncio.sleep(3.0)
            finally:
                if ws_client:
                    try:
                        await ws_client.disconnect()
                    except Exception:
                        pass

    async def _periodic_sync(self):
        print(f"[Worker {self.worker_id}] Tarea de sincronización periódica iniciada.")
        try:
            while self.is_running:
                await asyncio.sleep(10)
                if not self.is_running:
                    break

                # Bucle de Control Adaptativo (Feedback Loop)
                try:
                    from src.engine.adaptive_controller import adaptive_controller
                    if hasattr(self.strategy, "min_edge_pct") and hasattr(self.strategy, "position_size_usd"):
                        curr_edge = getattr(self.strategy, "min_edge_pct", 0.03)
                        curr_pos = getattr(self.strategy, "position_size_usd", 50.0)
                        adj_edge, adj_pos, reason_feedback = adaptive_controller.evaluate_and_adjust_worker(
                            self.worker_id, curr_edge, curr_pos
                        )
                        setattr(self.strategy, "min_edge_pct", adj_edge)
                        setattr(self.strategy, "position_size_usd", adj_pos)
                except Exception as e_adapt:
                    logger.debug(f"[Feedback Loop Error] {e_adapt}")
                try:
                    if self.alpaca_client:
                        await self._sync_alpaca_portfolio()
                    elif (
                        self.feeder_type == "oanda"
                        and self.oanda_account_id
                        and self.oanda_token
                    ):
                        await self._sync_oanda_portfolio()
                    elif (
                        self.feeder_type == "kalshi"
                        and self.kalshi_api_key_id
                        and self.kalshi_private_key_path
                    ):
                        await self._sync_kalshi_portfolio()
                    elif self.feeder_type in ("resolution_sniper", "limitless_sports", "multi_platform", "maker_making", "binary_arb", "maker_two_leg"):
                        # Cada worker resuelve SUS PROPIAS posiciones y oportunidades.
                        # _check_market_resolutions ahora está scoped por worker_id
                        # así que no hay duplicados de Telegram entre workers.
                        await self._resolve_expired_positions_simulated()
                        await self._check_market_resolutions()

                        # Auto-Redeem directo de CLOB portfolio (cada 60s, solo en worker_6 para evitar llamadas concurrentes redundantes)
                        if self.worker_id == "worker_6":
                            now_sync = time.time()
                            if now_sync - getattr(self, "_last_clob_auto_redeem", 0.0) > 60.0:
                                self._last_clob_auto_redeem = now_sync
                                try:
                                    from src.engine.redeem_executor import get_redeem_executor
                                    redeemer = get_redeem_executor(self.db, self.worker_id)
                                    await redeemer.auto_redeem_clob_portfolio()
                                    await redeemer.auto_merge_clob_portfolio()
                                except Exception as e_ar:
                                    self.db.log("WARNING", f"[AutoRedeem/Merge] Error en auto_redeem/merge_clob_portfolio: {e_ar}", self.worker_id)

                                # Sincronización periódica automática del balance USDC on-chain en Base
                                try:
                                    from web3 import Web3
                                    wallet_addr = os.getenv("LIMITLESS_WALLET_ADDRESS", "0x247868fF939D5E9791364cDD4C2Ee11f1Dc5c6Bd")
                                    usdc_addr = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
                                    erc20_abi = [{"constant": True, "inputs": [{"name": "_owner", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "balance", "type": "uint256"}], "type": "function"}]
                                    for rpc_url in ("https://mainnet.base.org", "https://base-mainnet.public.blastapi.io", "https://rpc.ankr.com/base"):
                                        try:
                                            w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
                                            if w3.is_connected():
                                                usdc_contract = w3.eth.contract(address=usdc_addr, abi=erc20_abi)
                                                usdc_bal = usdc_contract.functions.balanceOf(wallet_addr).call() / 1e6
                                                if usdc_bal > 0:
                                                    self._update_db_portfolio(self.quote_asset, usdc_bal)
                                                break
                                        except Exception:
                                            continue
                                except Exception:
                                    pass
                except Exception as e:
                    print(f"[Sync Error] Error en sincronización periódica: {e}")

                # Update security guard with total equity across ALL workers for drawdown tracking
                try:
                    total = self.db.get_total_equity_usd(worker_id=self.worker_id)
                    self.last_equity_sync_ts = time.time()
                    security_guard.update_equity(total)

                    # Drawdown por worker individual
                    peak = security_guard._worker_peak_equity.get(self.worker_id, total)
                    if not security_guard.check_worker_drawdown(self.worker_id, total, peak):
                        self.db.log(
                            "CRITICAL",
                            f"[SecurityGuard] Worker {self.worker_id} DRAWDOWN EXCEDIDO: capital=${total:.2f}. Deteniendo worker.",
                            self.worker_id,
                        )
                        self.is_running = False
                        await self.cancel_all_resting_orders("drawdown_exceeded")

                    from src.engine.circuit_breaker import circuit_breaker
                    baseline = circuit_breaker.update_daily_baseline(total)
                    safe, reason = circuit_breaker.check_portfolio_safety(
                        baseline, total
                    )
                    if not safe:
                        self.db.log("CRITICAL", f"[CIRCUIT BREAKER] {reason}. Deteniendo trading.", self.worker_id)
                        self.is_running = False
                        await self.cancel_all_resting_orders("circuit_breaker_triggered")
                except Exception as e_sec:
                    logger.error(f"[SecurityGuard Sync Error] Worker {self.worker_id}: {e_sec}")
                    self.db.log("ERROR", f"[SecurityGuard Sync Error] {e_sec}", self.worker_id)
                    # Watchdog: si la sincronización de equity falla por más de 60s, detener worker por fail-closed
                    time_since_sync = time.time() - getattr(self, "last_equity_sync_ts", time.time())
                    if time_since_sync > 60:
                        self.db.log(
                            "CRITICAL",
                            f"[Watchdog] Equity check fallando por {time_since_sync:.1f}s (>60s). Deteniendo worker {self.worker_id} por fail-closed.",
                            self.worker_id,
                        )
                        self.is_running = False
                        await self.cancel_all_resting_orders("watchdog_equity_sync_timeout")

                # Periodic memory cleanup (every 60s)
                try:
                    import gc
                    import time as _time
                    if not hasattr(self, '_last_gc_time'):
                        self._last_gc_time = 0.0
                    if _time.time() - self._last_gc_time > 60:
                        self._last_gc_time = _time.time()
                        # Cleanup BoundedTimeDicts in strategy
                        if hasattr(self.strategy, '_last_exit_time'):
                            self.strategy._last_exit_time.cleanup()
                        if hasattr(self.strategy, '_last_telegram_alert'):
                            self.strategy._last_telegram_alert.cleanup()
                        if hasattr(self.strategy, '_last_observation_time'):
                            self.strategy._last_observation_time.cleanup()
                        # Flush row buffer
                        if hasattr(self.strategy, '_flush_row_buffer'):
                            self.strategy._flush_row_buffer()
                        # Cleanup price cache
                        try:
                            from src.limitless_price_cache import _cache
                            _cache.cleanup()
                        except Exception:
                            pass
                        # Force garbage collection
                        gc.collect()
                        # Prune old DB logs (every 6 hours)
                        if not hasattr(self, '_last_log_prune'):
                            self._last_log_prune = 0.0
                        if _time.time() - self._last_log_prune > 21600:
                            self._last_log_prune = _time.time()
                            try:
                                self.db.prune_old_logs(days=7)
                            except Exception:
                                pass
                except Exception:
                    pass
        except asyncio.CancelledError:
            print(
                f"[Worker {self.worker_id}] Tarea de sincronización periódica cancelada."
            )

    async def _resolve_expired_positions_simulated(self):
        if self.execution_type != "simulation":
            return
        
        open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
        if not open_pos:
            return

        import re
        from limitless_sdk.api import HttpClient
        from limitless_sdk.markets import MarketFetcher

        client = None
        market_fetcher = None

        for p in open_pos:
            if not p or not isinstance(p, dict):
                continue
            symbol = p.get("symbol", "")
            pid = p.get("id")
            entry_price = float(p.get("entry_price", 0.0))
            amount = float(p.get("amount", 0.0))
            side = p.get("side", "BUY")

            # Extract Unix expiration timestamp
            ts_matches = re.findall(r'\d{10,13}', symbol)
            if not ts_matches:
                continue

            ts_val = int(ts_matches[0])
            match_start_s = ts_val / 1000.0 if ts_val > 1000000000000 else float(ts_val)

            # Determine duration
            duration = 900
            if "5-min" in symbol:
                duration = 300
            elif "15-min" in symbol:
                duration = 900
            elif "hourly" in symbol:
                duration = 3600
            elif "daily" in symbol:
                duration = 86400
            elif "sport" in symbol or "esport" in symbol:
                duration = 10800

            # If the contract is in the past in the real world
            if time.time() > match_start_s + duration:
                # Lazy-load http client
                if not client:
                    client = HttpClient()
                    market_fetcher = MarketFetcher(client)

                # Extract market slug
                slug = symbol.replace("limitless_crypto_", "").replace("limitless_sport_", "")
                # Strip outcome suffix (e.g. _YES, _NO or sports details) by truncating at the underscore after the first timestamp
                ts_match = re.search(r'\d{10,13}', slug)
                if ts_match:
                    ts_end = ts_match.end()
                    if ts_end < len(slug) and slug[ts_end] == '_':
                        slug = slug[:ts_end]

                try:
                    market = await market_fetcher.get_market(slug)
                    if getattr(market, "status", None) == "RESOLVED" and getattr(market, "prices", None):
                        yes_val = float(market.prices[0])
                        no_val = float(market.prices[1])

                        # YES won if YES price is 1.0; NO won if NO price is 1.0 (checking if symbol is YES or NO outcome)
                        is_no_outcome = symbol.endswith("_NO") or "no-" in symbol.lower()
                        if is_no_outcome:
                            won = (side == "BUY" and no_val == 1.0) or (side == "SELL" and yes_val == 1.0)
                        else:
                            won = (side == "BUY" and yes_val == 1.0) or (side == "SELL" and no_val == 1.0)
                        exit_price = 1.0 if won else 0.0
                        payout = amount * exit_price

                        # Close the position in DB with actual pnl
                        self.db.close_position(pid, exit_price, exit_reason="Oracle Expiration Settlement", worker_id=self.worker_id)

                        # Credit payout back to portfolio
                        curr_usd = 0.0
                        port = self.db.get_portfolio(worker_id=self.worker_id) or []
                        for row in port:
                            if row.get("asset", "").upper() == self.quote_asset.upper():
                                curr_usd = float(row.get("free_balance", 0.0))
                                break
                        
                        new_usd = curr_usd + payout
                        self._update_db_portfolio(self.quote_asset, new_usd)
                        
                        self.db.log(
                            "INFO",
                            f"[Settlement] 🏁 Contrato {slug} RESUELTO. Payout: ${payout:.2f} USD (Resultado: {'GANADO' if won else 'PERDIDO'}). Nuevo saldo: ${new_usd:.2f} USD",
                            self.worker_id
                        )
                except Exception as ex:
                    print(f"[Settlement Error] Error resolving position {symbol}: {ex}")

        if client:
            await client.close()

    def _close_cancelled_resting_position(self, market_slug: str, reason: str):
        """Cierra de inmediato en la base de datos cualquier posición abierta de una orden maker cancelada antes de llenarse."""
        try:
            open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
            for p in open_pos:
                sym = p.get("symbol", "")
                if market_slug in sym:
                    self.db.close_position(
                        p["id"],
                        float(p.get("entry_price", 0.0)),
                        reason,
                        worker_id=self.worker_id,
                        pnl_override=0.0,
                        pnl_pct_override=0.0,
                    )
        except Exception as e:
            self.db.log("WARNING", f"Error cerrando posición de orden maker cancelada: {e}", self.worker_id)

    async def _startup_reconcile(self):
        """
        Reconciliación al arranque (P0):
        1. Cancela cualquier orden resting huérfana en Limitless de ejecuciones previas.
        2. Compara posiciones abiertas en BD contra balances reales en CLOB (ground-truth).
        """
        api_key = os.getenv("LIMITLESS_API_KEY")
        api_secret = os.getenv("LIMITLESS_API_SECRET")
        private_key = os.getenv("LIMITLESS_PRIVATE_KEY")
        if not api_key or not api_secret or not private_key:
            return

        try:
            from limitless_sdk import Client as LimitlessClient, HMACCredentials
            async with LimitlessClient(
                "https://api.limitless.exchange",
                hmac_credentials=HMACCredentials(token_id=api_key, secret=api_secret),
            ) as client:
                order_client = client.new_order_client(private_key)
                clob_positions = await client.portfolio.get_clob_positions()

                # 1. Reunir slugs candidatos para limpiar órdenes huérfanas
                candidate_slugs = set()
                if self.symbol and not self.symbol.isupper():
                    candidate_slugs.add(self.symbol)

                open_db_positions = self.db.get_open_positions(worker_id=self.worker_id) or []
                for p in open_db_positions:
                    sym = p.get("symbol", "")
                    slug = sym.rsplit("_YES", 1)[0].rsplit("_NO", 1)[0]
                    if slug and not slug.isupper():
                        candidate_slugs.add(slug)

                clob_balances = {}
                if isinstance(clob_positions, list):
                    for cp in clob_positions:
                        if not isinstance(cp, dict):
                            continue
                        mkt = cp.get("market") or {}
                        slug = mkt.get("slug", "")
                        if not slug:
                            continue
                        if mkt.get("status") != "RESOLVED":
                            candidate_slugs.add(slug)
                        tb = cp.get("tokensBalance") or {}
                        raw_y = float(tb.get("yes", 0) or 0)
                        raw_n = float(tb.get("no", 0) or 0)
                        clob_balances[(slug, "YES")] = raw_y / 1e6 if raw_y >= 1000 else raw_y
                        clob_balances[(slug, "NO")] = raw_n / 1e6 if raw_n >= 1000 else raw_n

                cancelled_slugs = 0
                for slug in candidate_slugs:
                    try:
                        await order_client.cancel_all(slug)
                        cancelled_slugs += 1
                    except Exception:
                        pass

                # 2. Detectar discrepancias entre BD y CLOB
                db_tracked = set()
                for p in open_db_positions:
                    sym = p.get("symbol", "")
                    side = "YES" if sym.upper().endswith("_YES") else ("NO" if sym.upper().endswith("_NO") else "")
                    slug = sym.rsplit("_YES", 1)[0].rsplit("_NO", 1)[0]
                    if slug and side:
                        db_tracked.add((slug, side))
                        onchain_qty = clob_balances.get((slug, side), 0.0)
                        if onchain_qty <= 0.0001:
                            self.db.log(
                                "WARNING",
                                f"[StartupReconcile] Posición DB #{p.get('id')} ({sym}) tiene 0.00 tokens en CLOB.",
                                self.worker_id,
                            )

                untracked_alerts = []
                for (slug, side), qty in clob_balances.items():
                    if qty > 0.01 and (slug, side) not in db_tracked:
                        msg = f"[StartupReconcile] ⚠️ Tokens huérfanos en CLOB sin registro en DB: {slug} {side}={qty:.4f}"
                        self.db.log("CRITICAL", msg, self.worker_id)
                        untracked_alerts.append(f"• {slug} {side}={qty:.4f}")

                if untracked_alerts:
                    try:
                        from src.telegram_bot import telegram_bot
                        if getattr(telegram_bot, "enabled", False):
                            telegram_bot.send_alert(
                                "STARTUP_RECONCILE",
                                f"🚨 <b>[StartupReconcile] Tokens huérfanos en CLOB ({self.worker_id})</b>\n"
                                + "\n".join(untracked_alerts[:10]),
                                force=True,
                            )
                    except Exception:
                        pass

                self.db.log(
                    "INFO",
                    f"[StartupReconcile] Completado: {cancelled_slugs} mercados limpiados de órdenes huérfanas, "
                    f"{len(open_db_positions)} posiciones DB verificadas.",
                    self.worker_id,
                )
        except Exception as e:
            self.db.log("WARNING", f"[StartupReconcile] No se pudo completar reconciliación al arranque: {e}", self.worker_id)

    async def cancel_all_resting_orders(self, reason: str = "safety_halt"):
        """Cancela todas las órdenes maker resting de este worker ante un halt, drawdown o emergencia."""
        try:
            from src.engine.maker_taker_coordinator import maker_taker_coordinator
            active_orders = maker_taker_coordinator.get_active_orders(self.worker_id)
            if not active_orders:
                return

            if self.db:
                self.db.log("WARNING", f"[Safety] Cancelando {len(active_orders)} órdenes resting por: {reason}", self.worker_id)

            api_key = os.getenv("LIMITLESS_API_KEY")
            api_secret = os.getenv("LIMITLESS_API_SECRET")
            private_key = os.getenv("LIMITLESS_PRIVATE_KEY")
            if not api_key or not api_secret or not private_key:
                return

            from limitless_sdk import Client as LimitlessClient, HMACCredentials
            async with LimitlessClient("https://api.limitless.exchange", hmac_credentials=HMACCredentials(token_id=api_key, secret=api_secret)) as client:
                order_client = client.new_order_client(private_key)
                for order_id, order_info in list(active_orders.items()):
                    try:
                        await order_client.cancel(order_id)
                        if self.db:
                            self.db.log("INFO", f"[Safety] Orden {order_id[:8]} cancelada exitosamente ({reason})", self.worker_id)
                        maker_taker_coordinator.unregister_order(order_id)
                        market_slug = getattr(order_info, "market_slug", "") if hasattr(order_info, "market_slug") else (order_info.get("market_slug", "") if isinstance(order_info, dict) else "")
                        if market_slug:
                            self._close_cancelled_resting_position(market_slug, f"safety_cancel_{reason}")
                    except Exception as e_c:
                        if self.db:
                            self.db.log("ERROR", f"[Safety] Error cancelando orden resting {order_id[:8]}: {e_c}", self.worker_id)
        except Exception as e:
            if self.db:
                self.db.log("ERROR", f"[Safety] Error en cancel_all_resting_orders: {e}", self.worker_id)

    async def _sync_maker_resting_orders(self):
        """Monitorea órdenes Maker resting de Worker 6: adverse selection, expiración y fills."""
        try:
            from src.engine.maker_taker_coordinator import maker_taker_coordinator
            from src.feeders.resolution_sniper_feeder import ResolutionSniperFeeder
            active_orders = maker_taker_coordinator.get_active_orders(self.worker_id)
            if not active_orders:
                return

            api_key = os.getenv("LIMITLESS_API_KEY")
            api_secret = os.getenv("LIMITLESS_API_SECRET")
            private_key = os.getenv("LIMITLESS_PRIVATE_KEY")
            if not api_key or not api_secret or not private_key:
                return

            from limitless_sdk import Client as LimitlessClient, HMACCredentials

            async with LimitlessClient("https://api.limitless.exchange", hmac_credentials=HMACCredentials(token_id=api_key, secret=api_secret)) as client:
                order_client = client.new_order_client(private_key)
                now_ts = time.time()
                resting_orders = maker_taker_coordinator.get_resting_only_orders(self.worker_id)

                # 1. Chequeo de Adverse Selection (Binance Oráculo)
                for ord_info in list(resting_orders):
                    is_jump, jump_reason = maker_taker_coordinator.check_adverse_selection(ord_info.order_id)
                    if is_jump:
                        self.db.log(
                            "WARNING",
                            f"[AdverseSelection] Cancelando orden Maker {ord_info.order_id[:8]} por salto en Binance: {jump_reason}",
                            self.worker_id,
                        )
                        try:
                            await order_client.cancel(ord_info.order_id)
                        except Exception:
                            pass
                        maker_taker_coordinator.mark_cancelled(ord_info.order_id, jump_reason)
                        self._close_cancelled_resting_position(ord_info.market_slug, f"cancelled_{jump_reason}")

                # 1.5 Chequeo de Viabilidad del Spread (Spread Viability Guard)
                from src.limitless_price_cache import get_limitless_executable_price
                for ord_info in list(maker_taker_coordinator.get_resting_only_orders(self.worker_id)):
                    book = get_limitless_executable_price(ord_info.market_slug)
                    if book:
                        hedge_ask = book.get("no_ask" if ord_info.leg_name == "YES" else "yes_ask", 0.0)
                        if hedge_ask > 0:
                            is_viable, v_reason = maker_taker_coordinator.check_spread_viability(ord_info.order_id, hedge_ask)
                            if not is_viable:
                                self.db.log(
                                    "WARNING",
                                    f"[SpreadViability] Cancelando orden Maker {ord_info.order_id[:8]} en {ord_info.market_slug}: {v_reason}",
                                    self.worker_id,
                                )
                                try:
                                    await order_client.cancel(ord_info.order_id)
                                except Exception:
                                    pass
                                maker_taker_coordinator.mark_cancelled(ord_info.order_id, v_reason)
                                self._close_cancelled_resting_position(ord_info.market_slug, f"cancelled_{v_reason}")

                # 2. Consultar clob positions para detectar fills si hay órdenes resting
                resting_now = maker_taker_coordinator.get_resting_only_orders(self.worker_id)
                market_tokens_map = {}
                if resting_now:
                    try:
                        clob_data = await client.portfolio.get_clob_positions()
                        live_order_ids = set()
                        if isinstance(clob_data, list):
                            for mpos in clob_data:
                                if not isinstance(mpos, dict):
                                    continue
                                m_slug = (mpos.get("market") or {}).get("slug", "")
                                if m_slug:
                                    market_tokens_map[m_slug] = mpos.get("tokensBalance") or {}
                                orders_info = mpos.get("orders", {}) if isinstance(mpos, dict) else {}
                                for lo in orders_info.get("liveOrders", []) if isinstance(orders_info, dict) else []:
                                    if isinstance(lo, dict) and lo.get("id"):
                                        live_order_ids.add(lo.get("id"))

                        for ord_info in resting_now:
                            if ord_info.order_id not in live_order_ids:
                                # Doble verificación on-chain: verificar si realmente hay tokens en la billetera
                                tokens = market_tokens_map.get(ord_info.market_slug, {})
                                leg_token_balance = float(tokens.get(ord_info.leg_name.lower()) or 0.0)

                                if leg_token_balance > 0.0:
                                    # ¡SE LLENÓ! Confirmar fill on-chain independientemente de si el mercado expiró
                                    actual_shares = round(leg_token_balance / 1e6, 6)
                                    maker_taker_coordinator.mark_filled(ord_info.order_id, filled_qty=actual_shares)
                                    try:
                                        if hasattr(self.db, "execute"):
                                            self.db.execute(
                                                "UPDATE trades SET status = 'COMPLETED' WHERE external_order_id = %s;",
                                                (ord_info.order_id,),
                                            )
                                    except Exception:
                                        pass

                                    self.db.log(
                                        "INFO",
                                        f"🎯 [Fill Confirmado] Pata Maker {ord_info.leg_name} llenada on-chain en {ord_info.market_slug} ({actual_shares} shares)",
                                        self.worker_id,
                                    )
                                    continue

                                exp_ts = ResolutionSniperFeeder._parse_expiration(ord_info.market_slug)
                                if exp_ts and now_ts >= exp_ts:
                                    # El mercado cerró y NO hay tokens: purgada por expiración
                                    maker_taker_coordinator.mark_cancelled(ord_info.order_id, "market_expired_purged")
                                    self._close_cancelled_resting_position(ord_info.market_slug, "cancelled_market_expired_purged")
                                    continue

                                # Período de gracia: órdenes recién enviadas (<12s) pueden no estar indexadas aún en liveOrders
                                if (now_ts - ord_info.created_at) < 12.0:
                                    continue

                                # La orden no está viva y no hay tokens: fue rechazada/cancelada por el exchange, NO llenada
                                maker_taker_coordinator.mark_cancelled(ord_info.order_id, "exchange_cancelled_zero_balance")
                                self._close_cancelled_resting_position(ord_info.market_slug, "cancelled_zero_balance")
                                continue
                                try:
                                    if hasattr(self.db, "execute"):
                                        self.db.execute(
                                            "UPDATE trades SET status = 'COMPLETED' WHERE external_order_id = %s;",
                                            (ord_info.order_id,),
                                        )
                                except Exception:
                                    pass

                                self.db.log(
                                    "INFO",
                                    f"🎯 [Fill Confirmado] Pata Maker {ord_info.leg_name} llenada on-chain en {ord_info.market_slug}",
                                    self.worker_id,
                                )

                                try:
                                    from src.telegram_bot import telegram_bot
                                    if telegram_bot.enabled:
                                        telegram_bot.send_fill_confirmed(
                                            worker_id=self.worker_id,
                                            market_slug=ord_info.market_slug,
                                            token=ord_info.leg_name,
                                            side=ord_info.side,
                                            price=float(ord_info.price),
                                            amount=ord_info.shares,
                                            total_usd=float(ord_info.spend_amount),
                                            order_id=ord_info.order_id,
                                            latency_ms=None,
                                            category="crypto",
                                        )
                                except Exception:
                                    pass
                    except Exception as e_clob:
                        self.db.log("WARNING", f"[MakerFastSync] Error consultando CLOB positions: {e_clob or repr(e_clob)}", self.worker_id)

                for ord_info in list(maker_taker_coordinator.get_resting_only_orders(self.worker_id)):
                    exp_ts = ord_info.expires_at or ResolutionSniperFeeder._parse_expiration(ord_info.market_slug)
                    if exp_ts and (exp_ts - now_ts) < 120.0:
                        self.db.log(
                            "WARNING",
                            f"[ExpirationGuard] Cancelando orden Maker {ord_info.order_id[:8]} en {ord_info.market_slug} por proximidad de cierre ({exp_ts - now_ts:.0f}s restantes)",
                            self.worker_id,
                        )
                        try:
                            await order_client.cancel(ord_info.order_id)
                        except Exception:
                            pass
                        maker_taker_coordinator.mark_cancelled(ord_info.order_id, "market_near_expiration")
                        self._close_cancelled_resting_position(ord_info.market_slug, "cancelled_market_near_expiration")
                        continue

                    # Timeout de resting (configurable, default 180s = 3m sin fill)
                    resting_ttl = float(os.getenv("MAKER_RESTING_TTL", "180.0"))
                    if (now_ts - ord_info.created_at) > resting_ttl:
                        self.db.log(
                            "INFO",
                            f"[OrderTTL] Cancelando orden Maker {ord_info.order_id[:8]} en {ord_info.market_slug} por timeout de resting ({now_ts - ord_info.created_at:.0f}s sin fill)",
                            self.worker_id,
                        )
                        try:
                            await order_client.cancel(ord_info.order_id)
                        except Exception:
                            pass
                        maker_taker_coordinator.mark_cancelled(ord_info.order_id, "resting_order_ttl_expired")

                        # Verificación de seguridad: solo cerrar posición en BD si realmente NO tenemos tokens en cartera
                        m_tokens = market_tokens_map.get(ord_info.market_slug, {})
                        raw_bal = float(m_tokens.get(ord_info.leg_name.lower(), 0) or 0)
                        if raw_bal <= 0.001:
                            self._close_cancelled_resting_position(ord_info.market_slug, "cancelled_resting_order_ttl_expired")
                        else:
                            self.db.log(
                                "INFO",
                                f"[OrderTTL] Manteniendo posición abierta en DB para {ord_info.market_slug} ({ord_info.leg_name}) porque wallet posee tokens ({raw_bal})",
                                self.worker_id,
                            )

                # 4. Evaluar pares y órdenes individuales para Hedge Taker Inmediato o Scratch Unwind
                all_active = maker_taker_coordinator.get_active_orders(self.worker_id)
                if not all_active:
                    return

                from src.limitless_price_cache import get_limitless_executable_price, async_get_limitless_executable_price

                slugs = set(o.market_slug for o in all_active)
                for slug in slugs:
                    book = get_limitless_executable_price(slug)
                    if not book:
                        try:
                            book = await async_get_limitless_executable_price(slug, validate_maker_spread=False)
                        except Exception:
                            book = None
                    if book:
                        yes_ask = book.get("yes_ask", 0.0)
                        no_ask = book.get("no_ask", 0.0)
                        yes_bid = book.get("yes_bid", 0.0)
                        no_bid = book.get("no_bid", 0.0)

                        pair = maker_taker_coordinator.get_pair(slug)
                        if pair:
                            if pair.status in ("BOTH_FILLED", "HEDGED_FOK", "SCRATCHED", "CANCELLED"):
                                # Par completamente cubierto o finalizado: NO intentar scratch ni hedge adicional
                                continue
                            status, action_sig, cancel_order_id = maker_taker_coordinator.evaluate_pair(
                                slug,
                                current_yes_ask=yes_ask,
                                current_no_ask=no_ask,
                                current_yes_bid=yes_bid,
                                current_no_bid=no_bid,
                                max_unhedged_wait_s=float(os.getenv("MAKER_UNHEDGED_WAIT_SECONDS", "15.0")),
                            )
                            if cancel_order_id:
                                try:
                                    await order_client.cancel(cancel_order_id)
                                    maker_taker_coordinator.mark_cancelled(cancel_order_id, "cancelled_for_hedge_or_scratch")
                                except Exception:
                                    pass

                            if action_sig is not None:
                                self.db.log(
                                    "WARNING",
                                    f"[{status}] Disparando orden FOK {action_sig.side} para {action_sig.symbol}: {action_sig.reason}",
                                    self.worker_id,
                                    )
                                try:
                                    await self._execute_order(action_sig)
                                except Exception as e_fok:
                                    self.db.log("ERROR", f"[{status} Error] Falló orden FOK: {e_fok}", self.worker_id)
                        else:
                            # Órdenes individuales sin par (Sequential Maker-Taker)
                            unhedged = [o for o in all_active if o.market_slug == slug and o.status == "FILLED"]
                            for f_ord in unhedged:
                                hedge_ask = no_ask if f_ord.leg_name == "YES" else yes_ask
                                own_bid = yes_bid if f_ord.leg_name == "YES" else no_bid
                                status, action_sig = maker_taker_coordinator.evaluate_order(
                                    f_ord.order_id,
                                    current_hedge_ask=hedge_ask,
                                    current_own_bid=own_bid,
                                    max_total_cost=0.985,
                                )
                                if action_sig is not None:
                                    self.db.log(
                                        "WARNING",
                                        f"[{status}] Disparando orden FOK {action_sig.side} para {action_sig.symbol}: {action_sig.reason}",
                                        self.worker_id,
                                    )
                                    try:
                                        await self._execute_order(action_sig)
                                    except Exception as e_fok:
                                        self.db.log("ERROR", f"[{status} Error] Falló orden FOK: {e_fok}", self.worker_id)
                                        if status == "TRIGGER_FOK_HEDGE":
                                            self.db.log("CRITICAL", f"[EmergencyScratch] Cobertura falló. Vendiendo Pata 1 al bid ({own_bid}) para evitar exposición descalzada.", self.worker_id)
                                            scratch_sig = maker_taker_coordinator.build_scratch_signal(f_ord, own_bid)
                                            f_ord.status = "SCRATCHED"
                                            try:
                                                await self._execute_order(scratch_sig)
                                            except Exception as e_sc:
                                                self.db.log("WARNING", f"[EmergencyScratch] Intento 1 falló ({e_sc}). Reintentando en 2.0s por balance indexing...", self.worker_id)
                                                await asyncio.sleep(2.0)
                                                try:
                                                    await self._execute_order(scratch_sig)
                                                except Exception as e_sc2:
                                                    self.db.log("CRITICAL", f"[EmergencyScratch Error] Falló reintento de venta de emergencia: {e_sc2}", self.worker_id)
        except Exception as e_sync:
            self.db.log("WARNING", f"[MakerFastSync] Error en _sync_maker_resting_orders: {e_sync or repr(e_sync)}", self.worker_id)

    async def _check_market_resolutions(self):
        """
        Verifica mercados abiertos contra la API de Limitless para detectar resoluciones reales.
        Usa ResolutionMonitor + PnLCalculator para calcular P&L por canasta.
        """

        open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
        unresolved_opps = []
        try:
            if hasattr(self.db, "get_pending_opportunities"):
                unresolved_opps = self.db.get_pending_opportunities(worker_id=self.worker_id) or []
        except Exception:
            pass
        if not open_pos and not unresolved_opps:
            return

        # Limpiar oportunidades viejas (solo se verifica el resultado de mercados recientes)
        try:
            stale_marked = 0
            if hasattr(self.db, "mark_stale_pending_opportunities"):
                stale_hours = int(os.getenv("OPPORTUNITY_STALE_HOURS", "6"))
                stale_marked = self.db.mark_stale_pending_opportunities(stale_hours)
            if stale_marked:
                self.db.log(
                    "INFO",
                    f"[ResolutionMonitor] {stale_marked} oportunidades pendientes antiguas marcadas como stale",
                    self.worker_id,
                )
                unresolved_opps = self.db.get_pending_opportunities() or []
                if not open_pos and not unresolved_opps:
                    return
        except Exception:
            pass

        # Marcar eventos deportivos que llevan demasiado tiempo sin resolver
        try:
            if hasattr(self.db, "mark_timeout_sports_opportunities"):
                timeout_hours = int(os.getenv("SPORTS_TIMEOUT_HOURS", "48"))
                locked_marked = self.db.mark_timeout_sports_opportunities(timeout_hours)
                if locked_marked:
                    self.db.log(
                        "WARNING",
                        f"[ResolutionMonitor] {locked_marked} eventos deportivos con capital bloqueado (>{timeout_hours}h sin resolver de Limitless)",
                        self.worker_id,
                    )
                    unresolved_opps = self.db.get_pending_opportunities() or []
                    if not open_pos and not unresolved_opps:
                        return
        except Exception:
            pass

        from src.engine.resolution_monitor import ResolutionMonitor
        from src.engine.pnl_calculator import PnLCalculator

        monitor = ResolutionMonitor(self.db, self.worker_id)
        calculator = PnLCalculator(self.db)

        try:
            resolved_markets = await monitor.check_open_positions_and_opportunities()

            for resolved in resolved_markets:
                # Agrupar posiciones por este market
                market_positions = [
                    p for p in open_pos
                    if resolved.market_slug in (p.get("symbol", "") or "")
                ]

                if market_positions:
                    # Determinar si ganamos o perdimos
                    winning_outcome = resolved.winning_outcome

                for pos in market_positions:
                    symbol = pos.get("symbol", "")
                    pid = pos.get("id")
                    side = pos.get("side", "BUY")
                    amount = float(pos.get("amount", 0) or 0)

                    # Extraer token del symbol
                    is_no = symbol.upper().endswith("_NO")
                    pos_outcome = "NO" if is_no else "YES"

                    # Determinar si esta pata ganó
                    won = (pos_outcome == winning_outcome)

                    if won:
                        # Redeem: shares × $1.00
                        exit_price = 1.0
                        payout = amount * exit_price

                        self.db.log(
                            "INFO",
                            f"[Resolution] 🏁 {symbol} RESUELTO → GANAMOS. "
                            f"Payout: ${payout:.4f} ({amount:.4f} shares × $1.00)",
                            self.worker_id,
                        )
                    else:
                        # Perdimos: shares valen $0
                        exit_price = 0.0
                        payout = 0.0

                        self.db.log(
                            "INFO",
                            f"[Resolution] ❌ {symbol} RESUELTO → PERDIMOS. "
                            f"Shares valen $0.00",
                            self.worker_id,
                        )

                    # Calcular P&L de la canasta completa
                    if pid:
                        basket_pnl = calculator.calculate_basket_pnl(
                            position_id=pid,
                            winning_outcome=winning_outcome,
                            winning_shares=amount if won else 0,
                        )

                        # Registrar resolución
                        calculator.record_resolution(
                            basket_pnl=basket_pnl,
                            exit_reason="market_resolved",
                        )

                        # Actualizar balance
                        if payout > 0:
                            curr_usd = 0.0
                            port = self.db.get_portfolio(worker_id=self.worker_id) or []
                            for row in port:
                                if row.get("asset", "").upper() == self.quote_asset.upper():
                                    curr_usd = float(row.get("free_balance", 0.0))
                                    break
                            new_usd = curr_usd + payout
                            self._update_db_portfolio(self.quote_asset, new_usd)

        except Exception as e:
            self.db.log(
                "WARNING",
                f"[Resolution] Error verificando resoluciones: {e}",
                self.worker_id,
            )

    async def _event_loop(self):
        print(f"[Worker {self.worker_id}] Loop de eventos iniciado para {self.symbol}.")
        try:
            while self.is_running:
                event = await self.queue.get()
                _t_dequeue = time.time()
                try:
                    if event.event_type == "PRICE_UPDATE":
                        if event.symbol and event.symbol != self.symbol:
                            self.symbol = event.symbol
                        self.last_bid = event.bid
                        self.last_ask = event.ask
                        _t_strategy_start = time.time()
                        signal = self.strategy.on_price_update(event)
                        _strategy_latency_ms = (time.time() - _t_strategy_start) * 1000
                        # Broadcast del precio a clientes WebSocket (no bloqueante)
                        if ws_server.has_clients(self.worker_id):
                            await ws_server.broadcast(
                                self.worker_id,
                                make_event(
                                    "price_update",
                                    {
                                        "symbol": event.symbol,
                                        "worker_id": self.worker_id,
                                        # Hora del tick de mercado en UTC. El
                                        # frontend debe usarla para la vela,
                                        # nunca su propio Date.now().
                                        "timestamp": event.timestamp.isoformat(),
                                        "price": event.price,
                                        "chart_price": event.chart_price,
                                        "bid": event.bid,
                                        "ask": event.ask,
                                        "kalshi_price": self.strategy._tracker.get_book(self.strategy.event_id, "kalshi").get("yes_ask") if hasattr(self.strategy, "_tracker") and getattr(self.strategy, "event_id", None) and self.strategy._tracker.get_book(self.strategy.event_id, "kalshi") else None,
                                        "polymarket_price": self.strategy._tracker.get_book(self.strategy.event_id, "polymarket").get("yes_ask") if hasattr(self.strategy, "_tracker") and getattr(self.strategy, "event_id", None) and self.strategy._tracker.get_book(self.strategy.event_id, "polymarket") else None,
                                        "limitless_price": self.strategy._tracker.get_book(self.strategy.event_id, "limitless").get("yes_ask") if hasattr(self.strategy, "_tracker") and getattr(self.strategy, "event_id", None) and self.strategy._tracker.get_book(self.strategy.event_id, "limitless") else None,
                                        "teorical_probability": getattr(
                                            self.strategy, "teorical_probability", 0.0
                                        ),
                                        "edge": getattr(self.strategy, "edge", 0.0),
                                        "last_position": getattr(
                                            self.strategy, "last_position", None
                                        ),
                                        "entry_price": getattr(
                                            self.strategy, "entry_price", 0.0
                                        ),
                                        "position_id": getattr(
                                            self.strategy, "_position_id", None
                                        ),
                                        "arbitrage_opportunity": getattr(
                                            self.strategy,
                                            "last_arbitrage_opportunity",
                                            None,
                                        ),
                                    },
                                ),
                            )
                        if signal:
                            # Verificar Fusible de Seguridad Financiera (CircuitBreaker)
                            from src.engine.circuit_breaker import circuit_breaker
                            if circuit_breaker.is_tripped:
                                self.db.log("WARNING", f"[CIRCUIT BREAKER DETENIDO] Orden cancelada: {circuit_breaker.tripped_reason}", self.worker_id)
                                continue

                            # Attach latency metadata to signal for _execute_order
                            _event_ts = event.timestamp.timestamp() if hasattr(event.timestamp, 'timestamp') else time.time()
                            signal._queue_latency_ms = (_t_dequeue - _event_ts) * 1000
                            signal._strategy_latency_ms = _strategy_latency_ms

                            # Pre-validación de canasta: Si la estrategia tiene patas pendientes (1xN o 2-leg),
                            # validar el balance para la canasta COMPLETA ANTES de disparar la Pata 1.
                            pending = getattr(self.strategy, "_pending_signals", [])
                            if pending:
                                from src.engine.fill_guard import FillGuard
                                all_signals = [signal] + list(pending)
                                total_spend = sum(
                                    getattr(s, 'position_size_usd', 0) or 0 
                                    for s in all_signals
                                )
                                balances = self._get_balances()
                                quote_balance = balances.get(self.quote_asset, 0.0)
                                fill_guard = FillGuard(self.db, self.worker_id)
                                can_proceed, reason = fill_guard.validate_balance_for_arb(
                                    quote_balance, total_spend, 
                                    gas_per_leg=0.005, num_legs=len(all_signals)
                                )
                                if not can_proceed:
                                    self.db.log(
                                        "WARNING",
                                        f"[FillGuard] Canasta de arbitraje RECHAZADA antes de ejecutar Leg 1: {reason}",
                                        self.worker_id,
                                    )
                                    while pending:
                                        pending.pop(0)
                                    continue

                            # Execute this signal (Leg 1)
                            await self._execute_order(signal)
                            if ws_server.has_clients(self.worker_id):
                                await ws_server.broadcast(
                                    self.worker_id,
                                    make_event(
                                        "trade_update",
                                        {
                                            "symbol": signal.symbol,
                                            "side": signal.side,
                                            "price": signal.price,
                                            "reason": signal.reason,
                                        },
                                    ),
                                )

                            # Batch: execute all pending 1×N signals with fill protection
                            if pending:
                                from src.engine.fill_guard import FillGuard
                                fill_guard = FillGuard(self.db, self.worker_id)
                                # Execute remaining legs with recovery
                                async def execute_fn(sig):
                                    try:
                                        await self._execute_order(sig)
                                        return True, None, None
                                    except Exception as e:
                                        return False, e, None

                                # Patas ya llenadas (leg 1 se ejecutó arriba, antes del batch).
                                # Si una pata posterior falla, TODAS estas deben cerrarse — no
                                # solo la primera — o quedan expuestas sin cobertura direccional.
                                filled_legs = [signal]

                                async def emergency_sell_filled(reason: str):
                                    self.db.log(
                                        "CRITICAL",
                                        f"[FillGuard] RECOVERY INICIADO para {len(filled_legs)} "
                                        f"pata(s). Razón: {reason}",
                                        self.worker_id,
                                    )
                                    for leg in filled_legs:
                                        leg_order_id = getattr(leg, 'external_order_id', None)
                                        is_resting = getattr(leg, 'is_resting', False) or (getattr(leg, 'order_type', '') == "GTC" and self.feeder_type == "maker_two_leg")

                                        # Si la pata era una orden Maker en descanso (GTC / RESTING):
                                        # NO vendemos tokens (¡no tenemos tokens todavía, la orden está en el libro!).
                                        # Debemos CANCELAR la orden en Limitless inmediatamente para evitar que alguien la llene sin cobertura.
                                        if is_resting and leg_order_id and str(leg_order_id) not in ("N/A", "None", ""):
                                            self.db.log(
                                                "WARNING",
                                                f"[FillGuard] Pata {leg.symbol} es orden Maker descansando en el libro (order_id={leg_order_id}). "
                                                f"Cancelando en Limitless inmediatamente para prevenir fill sin cobertura ({reason}).",
                                                self.worker_id,
                                            )
                                            try:
                                                api_key = os.getenv("LIMITLESS_API_KEY")
                                                api_secret = os.getenv("LIMITLESS_API_SECRET")
                                                private_key = os.getenv("LIMITLESS_PRIVATE_KEY")
                                                if api_key and api_secret and private_key:
                                                    from limitless_sdk import Client as LimitlessClient, HMACCredentials
                                                    async with LimitlessClient("https://api.limitless.exchange", hmac_credentials=HMACCredentials(token_id=api_key, secret=api_secret)) as limitless_c:
                                                        order_client = limitless_c.new_order_client(private_key)
                                                        await order_client.cancel(str(leg_order_id))
                                                        self.db.log("INFO", f"[FillGuard] Orden Maker descansando {leg_order_id} cancelada en Limitless OK.", self.worker_id)
                                                
                                                from src.engine.maker_taker_coordinator import maker_taker_coordinator
                                                maker_taker_coordinator.mark_cancelled(str(leg_order_id), f"fill_guard_{reason}")
                                                
                                                # Actualizar en BD a CANCELLED
                                                try:
                                                    conn = self.db._get_connection()
                                                    with conn.cursor() as cur:
                                                        cur.execute(
                                                            "UPDATE trades SET status = 'CANCELLED' WHERE external_order_id = %s",
                                                            (str(leg_order_id),)
                                                        )
                                                        conn.commit()
                                                    self.db._return_connection(conn)
                                                except Exception:
                                                    pass
                                                self._close_cancelled_resting_position(getattr(leg, "symbol", ""), f"fill_guard_{reason}")
                                            except Exception as e_cancel:
                                                is_not_found_400 = any(term in str(e_cancel).lower() for term in ["not found", "already canceled", "already cancelled", "400"])
                                                if not is_not_found_400:
                                                    # Error de red o 5xx: la orden podría seguir viva en el libro. Reintentar cancelación hasta 2 veces más
                                                    self.db.log(
                                                        "WARNING",
                                                        f"[FillGuard] Cancelación de {leg_order_id} falló por error de red/servidor ({e_cancel}). Reintentando...",
                                                        self.worker_id,
                                                    )
                                                    cancel_retry_ok = False
                                                    for c_att in range(1, 3):
                                                        try:
                                                            await asyncio.sleep(0.5 * c_att)
                                                            await order_client.cancel(str(leg_order_id))
                                                            cancel_retry_ok = True
                                                            self.db.log("INFO", f"[FillGuard] Cancelación de {leg_order_id} exitosa en reintento {c_att}.", self.worker_id)
                                                            break
                                                        except Exception as e_c_retry:
                                                            if any(t in str(e_c_retry).lower() for t in ["not found", "already cancel", "400"]):
                                                                is_not_found_400 = True
                                                                break

                                                    if cancel_retry_ok:
                                                        from src.engine.maker_taker_coordinator import maker_taker_coordinator
                                                        maker_taker_coordinator.mark_cancelled(str(leg_order_id), f"fill_guard_{reason}")
                                                        self._close_cancelled_resting_position(getattr(leg, "symbol", ""), f"fill_guard_{reason}")
                                                        continue

                                                self.db.log(
                                                    "WARNING",
                                                    f"[FillGuard] Orden {leg_order_id} no pudo ser cancelada ({e_cancel}). "
                                                    f"Verificando balance real en exchange con detección de indexación...",
                                                    self.worker_id,
                                                )
                                                # 1. Consultar balance real on-chain / CLOB con 3 estados: HAS_TOKENS, NO_TOKENS, UNKNOWN
                                                balance_state = "UNKNOWN"
                                                leg_balance = 0.0
                                                leg_token_side = "no" if getattr(leg, "symbol", "").upper().endswith("_NO") else "yes"

                                                for poll_att in range(1, 4):
                                                    try:
                                                        api_key = os.getenv("LIMITLESS_API_KEY")
                                                        api_secret = os.getenv("LIMITLESS_API_SECRET")
                                                        if api_key and api_secret:
                                                            from limitless_sdk import Client as LimitlessClient, HMACCredentials
                                                            async with LimitlessClient("https://api.limitless.exchange", hmac_credentials=HMACCredentials(token_id=api_key, secret=api_secret)) as chk_client:
                                                                clob_data = await chk_client.portfolio.get_clob_positions()
                                                                if isinstance(clob_data, list):
                                                                    market_found = False
                                                                    for mpos in clob_data:
                                                                        if isinstance(mpos, dict):
                                                                            m_slug = (mpos.get("market") or {}).get("slug", "")
                                                                            if m_slug and (m_slug in getattr(leg, "symbol", "") or getattr(leg, "symbol", "") in m_slug):
                                                                                market_found = True
                                                                                tokens_map = mpos.get("tokensBalance") or {}
                                                                                raw_bal = float(tokens_map.get(leg_token_side) or 0.0)
                                                                                # Escala documentada en Limitless SDK: 1 share = 1e6 unidades
                                                                                shares = raw_bal / 1e6 if raw_bal >= 1000 else raw_bal
                                                                                if shares > 0.0001:
                                                                                    balance_state = "HAS_TOKENS"
                                                                                    order_size = float(getattr(leg, "amount", 0.0) or getattr(leg, "shares", 0.0) or shares)
                                                                                    leg_balance = min(shares, order_size) if order_size > 0 else shares
                                                                                else:
                                                                                    balance_state = "NO_TOKENS"
                                                                                break
                                                                    if market_found:
                                                                        break
                                                    except Exception as e_bal_chk:
                                                        self.db.log("WARNING", f"[FillGuard] Intento {poll_att}/3 consultando balance falló: {e_bal_chk}", self.worker_id)

                                                    if balance_state != "UNKNOWN":
                                                        break
                                                    await asyncio.sleep(1.0 * poll_att)

                                                # Evaluar según el estado estricto de balance
                                                if balance_state == "UNKNOWN":
                                                    # FAIL-CLOSED: No asumir balance 0 ante error de red o timeout
                                                    err_msg = (
                                                        f"🚨 [FAIL-CLOSED] No se pudo determinar el balance de {leg.symbol} tras fallo de cancelación de {leg_order_id}. "
                                                        f"Deteniendo worker para evitar exposición desatendida."
                                                    )
                                                    self.db.log("CRITICAL", err_msg, self.worker_id)
                                                    try:
                                                        from src.telegram_bot import telegram_bot
                                                        if telegram_bot.enabled:
                                                            telegram_bot.send_message(
                                                                f"🚨 <b>FAIL-CLOSED CRÍTICO:</b> Worker <code>{self.worker_id}</code>\n"
                                                                f"Mercado: <code>{leg.symbol}</code>\n"
                                                                f"Estado de balance desconocido. Deteniendo trading por seguridad."
                                                            )
                                                    except Exception:
                                                        pass
                                                    await self.cancel_all_resting_orders("unknown_balance_fail_closed")
                                                    self.is_running = False
                                                    return

                                                elif balance_state == "NO_TOKENS":
                                                    self.db.log(
                                                        "INFO",
                                                        f"[FillGuard] Orden {leg_order_id} no pudo ser cancelada pero balance confirmado es 0 (no se ejecutó). Limpiando orden.",
                                                        self.worker_id,
                                                    )
                                                    from src.engine.maker_taker_coordinator import maker_taker_coordinator
                                                    maker_taker_coordinator.mark_cancelled(str(leg_order_id), f"cancel_failed_zero_balance_{reason}")
                                                    self._close_cancelled_resting_position(getattr(leg, "symbol", ""), f"cancelled_zero_balance_{reason}")
                                                    continue

                                                else:
                                                    # balance_state == "HAS_TOKENS"
                                                    self.db.log(
                                                        "WARNING",
                                                        f"[FillGuard] Confirmado fill on-chain de {leg_balance:.4f} shares en {leg.symbol}. "
                                                        f"Evaluando cobertura de arbitraje vs liquidación a bid de mercado...",
                                                        self.worker_id,
                                                    )
                                                    # a) Evaluar si podemos completar el hedge como taker si es rentable
                                                    hedge_success = False
                                                    try:
                                                        from src.limitless_price_cache import get_limitless_executable_price
                                                        opp_token_side = "no" if getattr(leg, "symbol", "").upper().endswith("_YES") else "yes"
                                                        clean_slug = getattr(leg, "symbol", "").replace("limitless_crypto_", "").replace("_YES", "").replace("_NO", "")
                                                        book = get_limitless_executable_price(clean_slug)
                                                        if book:
                                                            opp_ask = float(book.get(f"{opp_token_side}_ask", 0.0) or 0.0)
                                                            if 0.0 < opp_ask and (leg.price + opp_ask) <= 0.985:
                                                                self.db.log(
                                                                    "INFO",
                                                                    f"[FillGuard] Hedge viable encontrado: ask opuesto={opp_ask:.4f}, "
                                                                    f"costo total={leg.price + opp_ask:.4f} <= 0.985. Ejecutando BUY FOK de cobertura...",
                                                                    self.worker_id,
                                                                )
                                                                opp_symbol = getattr(leg, "symbol", "").replace(f"_{'YES' if opp_token_side == 'no' else 'NO'}", f"_{opp_token_side.upper()}")
                                                                hedge_signal = SignalEvent(
                                                                    symbol=opp_symbol,
                                                                    side="BUY",
                                                                    price=opp_ask,
                                                                    order_type="FOK",
                                                                    reason=f"FillGuard Hedge (taker completion): {reason}",
                                                                    amount=leg_balance,
                                                                )
                                                                hedge_order_id = await self._execute_order(hedge_signal)
                                                                if hedge_order_id:
                                                                    hedge_success = True
                                                                    self.db.log("INFO", f"[FillGuard] Cobertura Hedge BUY completada con éxito (id={hedge_order_id}).", self.worker_id)
                                                    except Exception as e_hdg:
                                                        self.db.log("WARNING", f"[FillGuard] Intento de hedge taker no completó fill: {e_hdg}", self.worker_id)

                                                    if not hedge_success:
                                                        # b) Si hedge no fue viable o no llenó, ejecutar Emergency Sell al BID actual del mercado
                                                        self.db.log(
                                                            "WARNING",
                                                            f"[FillGuard] Ejecutando Emergency Sell para liquidar {leg_balance:.4f} tokens en {leg.symbol} al BID de mercado...",
                                                            self.worker_id,
                                                        )
                                                        sell_ok = False
                                                        for attempt in range(1, 4):
                                                            try:
                                                                # Refrescar el mejor BID en cada reintento para no quedar fuera de mercado
                                                                from src.limitless_price_cache import get_limitless_executable_price
                                                                clean_slug = getattr(leg, "symbol", "").replace("limitless_crypto_", "").replace("_YES", "").replace("_NO", "")
                                                                book = get_limitless_executable_price(clean_slug)
                                                                current_bid = 0.0
                                                                if book:
                                                                    current_bid = float(book.get(f"{leg_token_side}_bid", 0.0) or 0.0)

                                                                # Si hay bid, vender con buffer de slippage (2%) para garantizar FOK inmediato; sino 0.001
                                                                sell_price = max(0.001, round(current_bid * 0.98, 4)) if current_bid > 0.0 else max(0.001, round(leg.price * 0.85, 4))
                                                                sell_signal = SignalEvent(
                                                                    symbol=leg.symbol,
                                                                    side="SELL",
                                                                    price=sell_price,
                                                                    reason=f"Emergency sell at bid (attempt {attempt}/3, bid={current_bid:.4f}): {reason}",
                                                                    amount=leg_balance,
                                                                )
                                                                sell_order_id = await self._execute_order(sell_signal)
                                                                if sell_order_id:
                                                                    sell_ok = True
                                                                    self.db.log(
                                                                        "INFO",
                                                                        f"[FillGuard] Emergency sell ejecutado exitosamente en intento {attempt} para {leg.symbol} a {sell_price:.4f}.",
                                                                        self.worker_id,
                                                                    )
                                                                    break
                                                            except Exception as e_sell_att:
                                                                self.db.log(
                                                                    "WARNING",
                                                                    f"[FillGuard] Intento {attempt}/3 de Emergency Sell falló: {e_sell_att}",
                                                                    self.worker_id,
                                                                )
                                                                await asyncio.sleep(0.5 * attempt)

                                                        if not sell_ok:
                                                            msg_err = f"🚨 [CRITICAL ALERT] Emergency sell FALLÓ tras 3 reintentos para {leg.symbol}. {leg_balance:.4f} tokens expuestos sin cobertura."
                                                            self.db.log("CRITICAL", msg_err, self.worker_id)
                                                            try:
                                                                from src.telegram_bot import telegram_bot
                                                                if telegram_bot.enabled:
                                                                    telegram_bot.send_message(
                                                                        f"🚨 <b>FAIL-CLOSED ALERT</b>\n"
                                                                        f"Worker: <code>{self.worker_id}</code>\n"
                                                                        f"Mercado: <code>{leg.symbol}</code>\n"
                                                                        f"Fallo de Emergency Sell tras 3 reintentos.\n"
                                                                        f"Tokens expuestos: {leg_balance:.4f}\n"
                                                                        f"<b>Deteniendo worker inmediatamente para proteger capital.</b>"
                                                                    )
                                                            except Exception:
                                                                pass
                                                            # Fail-closed: cancelar todas las órdenes y detener worker inmediatamente
                                                            await self.cancel_all_resting_orders("emergency_sell_exhausted")
                                                            self.is_running = False
                                        else:
                                            # Si la pata realmente fue un FILL confirmado o Taker FOK, vendemos para cortar exposición
                                            try:
                                                sell_signal = SignalEvent(
                                                    symbol=leg.symbol,
                                                    side="SELL",
                                                    price=leg.price,
                                                    reason=f"Emergency sell: {reason}",
                                                    position_size_usd=getattr(leg, 'position_size_usd', None),
                                                )
                                                await self._execute_order(sell_signal)
                                            except Exception as e_sell:
                                                self.db.log(
                                                    "CRITICAL",
                                                    f"[FillGuard] Emergency sell FALLÓ para {leg.symbol}: {e_sell}. "
                                                    f"Posición expuesta sin cobertura.",
                                                    self.worker_id,
                                                )

                                # Execute pending signals (first already done)
                                remaining = list(pending)
                                while pending:
                                    pending.pop(0)

                                for next_signal in remaining:
                                    next_signal._queue_latency_ms = signal._queue_latency_ms
                                    next_signal._strategy_latency_ms = 0.0

                                    success, error, _ = await execute_fn(next_signal)

                                    if success:
                                        filled_legs.append(next_signal)
                                        if ws_server.has_clients(self.worker_id):
                                            await ws_server.broadcast(
                                                self.worker_id,
                                                make_event(
                                                    "trade_update",
                                                    {
                                                        "symbol": next_signal.symbol,
                                                        "side": next_signal.side,
                                                        "price": next_signal.price,
                                                        "reason": next_signal.reason,
                                                    },
                                                ),
                                            )
                                    else:
                                        # Classify error and handle recovery
                                        category = fill_guard.classify_error(error)

                                        if category.value in ("balance", "market"):
                                            # No retry - sell immediately
                                            self.db.log(
                                                "ERROR",
                                                f"[FillGuard] Pata falló ({category.value}): {error}. "
                                                f"Vendiendo {len(filled_legs)} pata(s) llenada(s).",
                                                self.worker_id,
                                            )
                                            await emergency_sell_filled(f"fill_partial_{category.value}")
                                            break

                                        elif category.value == "network":
                                            # Retry with backoff
                                            retry_success = False
                                            for attempt, delay in enumerate([1.0, 2.0, 4.0]):
                                                self.db.log(
                                                    "WARNING",
                                                    f"[FillGuard] Reintento {attempt+1}/3 para pata (esperando {delay}s)...",
                                                    self.worker_id,
                                                )
                                                await asyncio.sleep(delay)

                                                success2, error2, _ = await execute_fn(next_signal)
                                                if success2:
                                                    retry_success = True
                                                    filled_legs.append(next_signal)
                                                    if ws_server.has_clients(self.worker_id):
                                                        await ws_server.broadcast(
                                                            self.worker_id,
                                                            make_event(
                                                                "trade_update",
                                                                {
                                                                    "symbol": next_signal.symbol,
                                                                    "side": next_signal.side,
                                                                    "price": next_signal.price,
                                                                    "reason": next_signal.reason,
                                                                },
                                                            ),
                                                        )
                                                    break

                                                # If error changed to balance/market, stop retrying
                                                cat2 = fill_guard.classify_error(error2)
                                                if cat2.value in ("balance", "market"):
                                                    break

                                            if not retry_success:
                                                self.db.log(
                                                    "ERROR",
                                                    f"[FillGuard] Reintentos agotados. Vendiendo {len(filled_legs)} pata(s) llenada(s).",
                                                    self.worker_id,
                                                )
                                                await emergency_sell_filled("retries_exhausted")
                                                break

                                        else:
                                            # Unknown error - sell for safety
                                            self.db.log(
                                                "ERROR",
                                                f"[FillGuard] Error desconocido: {error}. Vendiendo {len(filled_legs)} pata(s) llenada(s).",
                                                self.worker_id,
                                            )
                                            await emergency_sell_filled("unknown_error")
                                            break
                except Exception as e:
                    self.db.log("ERROR", f"Error en event_loop: {e or repr(e)}", self.worker_id)
                finally:
                    self.queue.task_done()
        except asyncio.CancelledError:
            print(f"[Worker {self.worker_id}] Loop de eventos cancelado.")

    async def _execute_order(self, signal: SignalEvent):
        # GUARDRAIL ABSOLUTO: Capital Protection Whitelist & Emergency Freeze
        # Bloqueo total preventivo por código para proteger los fondos de la billetera
        if os.getenv("EMERGENCY_REAL_FREEZE", "true").lower() in ("true", "1", "yes"):
            self.db.log(
                "WARNING",
                f"[CapitalProtection] EMERGENCY REAL FREEZE ACTIVO (Modo Congelación Total). Ejecución on-chain BLOQUEADA para worker '{self.worker_id}'.",
                self.worker_id,
            )
            return

        # Any worker NOT explicitly listed in ALLOWED_REAL_WORKERS (env var or bot_state DB) is blocked from real execution.
        allowed_env = os.getenv("ALLOWED_REAL_WORKERS", "").strip()
        allowed_db = self.db.get_state("ALLOWED_REAL_WORKERS", "") if (self.db and hasattr(self.db, "get_state")) else ""
        allowed_real_workers = [
            w.strip() for w in f"{allowed_env},{allowed_db}".split(",") if w.strip()
        ]
        if self.worker_id not in allowed_real_workers:
            self.db.log(
                "WARNING",
                f"[CapitalProtection] Worker '{self.worker_id}' no está en ALLOWED_REAL_WORKERS. Ejecución on-chain BLOQUEADA (Modo Recolección de Datos).",
                self.worker_id,
            )
            return
        _t_exec_start = time.time()
        self.db.log("INFO", f"Procesando señal: {signal}", self.worker_id)

        # SecurityGuard: pre-trade check (skip for SELL — closing positions should never be blocked)
        if signal.side != "SELL":
            is_hedge = (
                getattr(signal, "is_hedge", False)
                or (
                    signal.order_type == "FOK"
                    and (
                        "Hedge" in getattr(signal, "reason", "")
                        or "Taker Hedge" in getattr(signal, "reason", "")
                    )
                )
            )
            sig_sym = getattr(signal, "symbol", "") or ""
            parsed_slug = sig_sym.replace("limitless_crypto_", "").replace("oracle_", "")
            for sfx in ("_YES", "_NO", "-YES", "-NO"):
                if parsed_slug.endswith(sfx):
                    parsed_slug = parsed_slug[:-len(sfx)]
                    break

            from src.engine.circuit_breaker import circuit_breaker
            if circuit_breaker.is_tripped:
                self.db.log(
                    "WARNING",
                    f"[CircuitBreaker] Orden RECHAZADA: {circuit_breaker.tripped_reason}",
                    self.worker_id,
                )
                return

            can_trade, reason = security_guard.can_trade(
                self.worker_id, is_hedge=is_hedge, market_slug=parsed_slug
            )
            if not can_trade:
                self.db.log(
                    "WARNING",
                    f"[SecurityGuard] Orden RECHAZADA: {reason}",
                    self.worker_id,
                )
                return

            security_guard.record_trade()

        # Cargar balances actuales de la base de datos para este worker
        balances = self._get_balances()
        quote_balance = balances.get(self.quote_asset, 0.0)
        base_balance = balances.get(self.base_asset, 0.0)

        price = max(signal.price, 0.001)

        # Determinar cantidad a operar:
        # 1. position_size_usd → monto fijo en USD a invertir (calcula contratos automáticamente)
        # 2. amount >= 1 → cantidad absoluta de contratos
        # 3. 0 < amount < 1 → porcentaje del balance
        # 4. Sin amount → 50% del balance (fallback)
        requested_position_usd = getattr(signal, "position_size_usd", None)
        requested_amount = None
        requested_pct = None

        if requested_position_usd is not None and requested_position_usd > 0:
            pass  # ya tenemos requested_position_usd
        elif getattr(signal, "amount", None) is not None:
            if 0 < signal.amount < 1:
                requested_pct = signal.amount
            else:
                requested_amount = signal.amount

        # 1. EJECUCIÓN CON ALPACA (Acciones / Criptomonedas)
        if self.alpaca_client and self.feeder_type == "alpaca":
            from alpaca.trading.requests import MarketOrderRequest
            from alpaca.trading.enums import OrderSide, TimeInForce

            try:
                if signal.side == "BUY":
                    if requested_position_usd is not None:
                        spend_amount = min(requested_position_usd, quote_balance)
                        amount_to_buy = spend_amount / price
                    elif requested_pct is not None:
                        spend_amount = quote_balance * requested_pct
                        amount_to_buy = spend_amount / price
                    elif requested_amount is not None:
                        spend_amount = requested_amount * price
                        amount_to_buy = requested_amount
                    else:
                        spend_amount = quote_balance * 0.5
                        amount_to_buy = spend_amount / price

                    is_crypto_symbol = "/" in self.feeder.symbol
                    qty = (
                        round(amount_to_buy, 6)
                        if is_crypto_symbol
                        else round(amount_to_buy, 4)
                    )

                    if qty <= 0:
                        self.db.log(
                            "WARNING",
                            "Cantidad a comprar es 0 o insuficiente. Abortando orden.",
                            self.worker_id,
                        )
                        return

                    order_data = MarketOrderRequest(
                        symbol=self.feeder.symbol.replace("/", ""),
                        qty=qty,
                        side=OrderSide.BUY,
                        time_in_force=TimeInForce.GTC,
                    )
                else:
                    if requested_position_usd is not None:
                        amount_to_sell = min(requested_position_usd / price, base_balance)
                    elif requested_pct is not None:
                        amount_to_sell = base_balance * requested_pct
                    elif requested_amount is not None:
                        amount_to_sell = requested_amount
                    else:
                        amount_to_sell = base_balance

                    is_crypto_symbol = "/" in self.feeder.symbol
                    qty = (
                        round(amount_to_sell, 6)
                        if is_crypto_symbol
                        else round(amount_to_sell, 4)
                    )

                    if qty <= 0:
                        self.db.log(
                            "WARNING",
                            "Cantidad a vender es 0 o insuficiente. Abortando orden.",
                            self.worker_id,
                        )
                        return

                    order_data = MarketOrderRequest(
                        symbol=self.feeder.symbol.replace("/", ""),
                        qty=qty,
                        side=OrderSide.SELL,
                        time_in_force=TimeInForce.GTC,
                    )

                self.db.log(
                    "INFO",
                    f"Enviando orden a Alpaca: {order_data.side} {order_data.qty} {order_data.symbol}",
                    self.worker_id,
                )
                order = await asyncio.to_thread(
                    self.alpaca_client.submit_order, order_data=order_data
                )

                order_status = (
                    str(order.status.value).upper()
                    if hasattr(order.status, "value")
                    else str(order.status).upper()
                )
                _exec_ms = (time.time() - _t_exec_start) * 1000
                _q_ms = getattr(signal, '_queue_latency_ms', None)
                _s_ms = getattr(signal, '_strategy_latency_ms', None)
                _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
                self.db.save_trade(
                    symbol=self.symbol,
                    side=signal.side,
                    price=price,
                    amount=float(order.qty),
                    external_order_id=str(order.id),
                    status=order_status,
                    worker_id=self.worker_id,
                    position_id=getattr(signal, "position_id", None),
                    latency_ms=_total_ms,
                    queue_latency_ms=_q_ms,
                    strategy_latency_ms=_s_ms,
                    execution_latency_ms=_exec_ms,
                )
                await self._sync_alpaca_portfolio()
            except Exception as e:
                self.db.log(
                    "ERROR", f"Fallo al enviar orden a Alpaca: {e}", self.worker_id
                )
            return

        # 2. EJECUCIÓN CON OANDA (Forex)
        if self.feeder_type == "oanda" and self.oanda_account_id and self.oanda_token:
            try:
                if requested_pct is not None:
                    units = int(quote_balance * requested_pct)
                elif requested_amount is not None:
                    units = int(requested_amount)
                else:
                    units = int(quote_balance * 0.5)
                if units <= 0:
                    units = 1000
                if signal.side == "SELL":
                    units = -units

                url = f"{self.oanda_rest_url}/orders"
                headers = {
                    "Authorization": f"Bearer {self.oanda_token}",
                    "Content-Type": "application/json",
                }
                data = {
                    "order": {
                        "instrument": self.feeder.symbol,
                        "units": str(units),
                        "type": "MARKET",
                        "timeInForce": "FOK",
                        "positionFill": "DEFAULT",
                    }
                }

                self.db.log(
                    "INFO",
                    f"Enviando orden a OANDA: {signal.side} {abs(units)} unidades",
                    self.worker_id,
                )
                response = await asyncio.to_thread(
                    requests.post, url, headers=headers, json=data
                )

                if response.status_code in [200, 201]:
                    res_data = response.json()
                    order_fill = res_data.get("orderFillTransaction", {})
                    trade_id = order_fill.get("id", "N/A")

                    _exec_ms = (time.time() - _t_exec_start) * 1000
                    _q_ms = getattr(signal, '_queue_latency_ms', None)
                    _s_ms = getattr(signal, '_strategy_latency_ms', None)
                    _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
                    self.db.save_trade(
                        symbol=self.symbol,
                        side=signal.side,
                        price=price,
                        amount=float(abs(units)),
                        total=float(abs(units)) * price,
                        external_order_id=str(trade_id),
                        status="COMPLETED",
                        worker_id=self.worker_id,
                        position_id=getattr(signal, "position_id", None),
                        latency_ms=_total_ms,
                        queue_latency_ms=_q_ms,
                        strategy_latency_ms=_s_ms,
                        execution_latency_ms=_exec_ms,
                    )
                    await self._sync_oanda_portfolio()
                else:
                    self.db.log(
                        "ERROR",
                        f"Fallo en orden OANDA. Status: {response.status_code}",
                        self.worker_id,
                    )
            except Exception as e:
                self.db.log("ERROR", f"Error en ejecución OANDA: {e}", self.worker_id)
            return

        # 3. EJECUCIÓN CON KALSHI (Eventos)
        if self.feeder_type == "kalshi":
            # Si hay llaves reales, ejecutamos orden firmada
            if self.kalshi_api_key_id and self.kalshi_private_key_path:
                try:
                    if requested_position_usd is not None:
                        spend_amount = min(requested_position_usd, quote_balance)
                        contracts_count = int(spend_amount / price)
                    elif requested_pct is not None:
                        spend_amount = quote_balance * requested_pct
                        contracts_count = int(spend_amount / price)
                    elif requested_amount is not None:
                        contracts_count = int(requested_amount)
                        spend_amount = contracts_count * price
                    else:
                        spend_amount = quote_balance * 0.5
                        contracts_count = int(spend_amount / price)

                    if contracts_count <= 0:
                        contracts_count = 10

                    price_cents = int(price * 100)

                    from cryptography.hazmat.primitives import hashes, serialization
                    from cryptography.hazmat.primitives.asymmetric import padding
                    import base64

                    with open(self.kalshi_private_key_path, "rb") as key_file:
                        private_key = serialization.load_pem_private_key(
                            key_file.read(), password=None
                        )

                    path = "/portfolio/orders"
                    timestamp = str(int(datetime.datetime.now().timestamp() * 1000))
                    method = "POST"

                    message = f"{timestamp}{method}{path}".encode("utf-8")
                    signature = private_key.sign(
                        message,
                        padding.PSS(
                            mgf=padding.MGF1(hashes.SHA256()),
                            salt_length=padding.PSS.MAX_LENGTH,
                        ),
                        hashes.SHA256(),
                    )
                    b64_sig = base64.b64encode(signature).decode("utf-8")

                    url = f"{self.kalshi_rest_url}{path}"
                    headers = {
                        "KALSHI-ACCESS-KEY": self.kalshi_api_key_id,
                        "KALSHI-ACCESS-SIGNATURE": b64_sig,
                        "KALSHI-ACCESS-TIMESTAMP": timestamp,
                        "Content-Type": "application/json",
                    }

                    side_to_place = "yes" if signal.side == "BUY" else "no"
                    order_data = {
                        "ticker": self.symbol,
                        "side": side_to_place,
                        "count": contracts_count,
                        "price": price_cents,
                        "type": "limit",
                        "action": "buy" if signal.side == "BUY" else "sell",
                        "client_order_id": str(uuid.uuid4()),
                    }

                    self.db.log(
                        "INFO",
                        f"Enviando orden a Kalshi: {signal.side} {contracts_count} contratos de {self.symbol}",
                        self.worker_id,
                    )
                    response = await asyncio.to_thread(
                        requests.post, url, headers=headers, json=order_data
                    )

                    if response.status_code in [200, 201]:
                        res_json = response.json()
                        order_id = res_json.get("order", {}).get("order_id", "N/A")

                        # CONFIRMACIÓN DE FILL: una orden "limit" aceptada por Kalshi
                        # puede quedar "resting" en el libro sin llenarse. No asumir
                        # COMPLETED solo porque el POST fue aceptado — confirmar contra
                        # GET /portfolio/orders/{id} y cancelar si no llena a tiempo.
                        from src.engine.fill_confirmation import confirm_kalshi_fill, cancel_kalshi_order
                        timeout_s = float(os.getenv("KALSHI_FILL_CONFIRM_TIMEOUT_SECONDS", "15"))
                        confirm = await confirm_kalshi_fill(
                            self.kalshi_rest_url, str(order_id), self.kalshi_api_key_id,
                            private_key, timeout_seconds=timeout_s,
                        )
                        if not confirm.filled:
                            await cancel_kalshi_order(
                                self.kalshi_rest_url, str(order_id), self.kalshi_api_key_id, private_key
                            )
                            raise RuntimeError(
                                f"rejected: orden Kalshi {order_id} no confirmó fill "
                                f"({confirm.reason}), orden cancelada"
                            )

                        _exec_ms = (time.time() - _t_exec_start) * 1000
                        _q_ms = getattr(signal, '_queue_latency_ms', None)
                        _s_ms = getattr(signal, '_strategy_latency_ms', None)
                        _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
                        self.db.save_trade(
                            symbol=self.symbol,
                            side=signal.side,
                            price=price,
                            amount=float(contracts_count),
                            total=float(contracts_count) * price,
                            external_order_id=str(order_id),
                            status="COMPLETED",
                            worker_id=self.worker_id,
                            position_id=getattr(signal, "position_id", None),
                            latency_ms=_total_ms,
                            queue_latency_ms=_q_ms,
                            strategy_latency_ms=_s_ms,
                            execution_latency_ms=_exec_ms,
                        )
                        await self._sync_kalshi_portfolio()
                    else:
                        raise RuntimeError(
                            f"Fallo al enviar orden a Kalshi: {response.status_code} - {response.text}"
                        )
                except Exception as e:
                    self.db.log(
                        "ERROR", f"Error en ejecución Kalshi: {e}", self.worker_id
                    )
                    # Re-lanzar para que el llamador (FillGuard/execute_fn) sepa que
                    # esta pata falló — antes se registraba como si nada, sin
                    # disparar el mecanismo de recuperación de patas ya llenadas.
                    raise
                return
            else:
                # Simulación local para Kalshi si no hay keys
                if signal.side == "BUY":
                    if requested_position_usd is not None:
                        spend_amount = min(requested_position_usd, quote_balance)
                        contracts_count = spend_amount / price
                    elif requested_pct is not None:
                        spend_amount = quote_balance * requested_pct
                        contracts_count = spend_amount / price
                    elif requested_amount is not None:
                        spend_amount = requested_amount * price
                        contracts_count = requested_amount
                    else:
                        spend_amount = quote_balance * 0.5
                        contracts_count = spend_amount / price
                    new_quote = quote_balance - spend_amount
                    new_base = base_balance + contracts_count

                    _exec_ms = (time.time() - _t_exec_start) * 1000
                    _q_ms = getattr(signal, '_queue_latency_ms', None)
                    _s_ms = getattr(signal, '_strategy_latency_ms', None)
                    _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
                    self.db.save_trade(
                        symbol=self.symbol,
                        side="BUY",
                        price=price,
                        amount=contracts_count,
                        total=spend_amount,
                        status="COMPLETED",
                        worker_id=self.worker_id,
                        position_id=getattr(signal, "position_id", None),
                        latency_ms=_total_ms,
                        queue_latency_ms=_q_ms,
                        strategy_latency_ms=_s_ms,
                        execution_latency_ms=_exec_ms,
                    )
                    self._update_db_portfolio(self.quote_asset, new_quote)
                    self._update_db_portfolio(self.base_asset, new_base)
                    self.db.log(
                        "INFO",
                        f"Compra de eventos simulada (Kalshi). Nuevo saldo: {new_quote:.2f} {self.quote_asset}, {new_base:.2f} contratos YES.",
                        self.worker_id,
                    )
                else:
                    if base_balance <= 0:
                        self.db.log(
                            "WARNING",
                            "Sin contratos en portafolio para vender.",
                            self.worker_id,
                        )
                        return
                    if requested_pct is not None:
                        amount_to_sell = min(base_balance * requested_pct, base_balance)
                    elif requested_amount is not None:
                        amount_to_sell = min(requested_amount, base_balance)
                    elif requested_position_usd is not None:
                        amount_to_sell = min(requested_position_usd / price, base_balance)
                    else:
                        amount_to_sell = base_balance
                    revenue = amount_to_sell * price
                    new_quote = quote_balance + revenue
                    new_base = base_balance - amount_to_sell

                    _exec_ms = (time.time() - _t_exec_start) * 1000
                    _q_ms = getattr(signal, '_queue_latency_ms', None)
                    _s_ms = getattr(signal, '_strategy_latency_ms', None)
                    _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
                    self.db.save_trade(
                        symbol=self.symbol,
                        side="SELL",
                        price=price,
                        amount=amount_to_sell,
                        total=revenue,
                        status="COMPLETED",
                        worker_id=self.worker_id,
                        position_id=getattr(signal, "position_id", None),
                        latency_ms=_total_ms,
                        queue_latency_ms=_q_ms,
                        strategy_latency_ms=_s_ms,
                        execution_latency_ms=_exec_ms,
                    )
                    self._update_db_portfolio(self.quote_asset, new_quote)
                    self._update_db_portfolio(self.base_asset, new_base)
                    self.db.log(
                        "INFO",
                        f"Venta de contratos simulada (Kalshi). Nuevo saldo: {new_quote:.2f} {self.quote_asset}, {new_base:.2f} contratos.",
                        self.worker_id,
                    )
                return

        # 4. EJECUCIÓN CON LIMITLESS (Deportes / Cripto Blockchain)
        if self.feeder_type in ("limitless", "limitless_sports", "maker_making", "binary_arb", "maker_two_leg"):
            api_key = os.getenv("LIMITLESS_API_KEY")
            api_secret = os.getenv("LIMITLESS_API_SECRET")
            private_key = os.getenv("LIMITLESS_PRIVATE_KEY")
            
            if api_key and api_secret and private_key and self.execution_type != "simulation":
                try:
                    from limitless_sdk import Client as LimitlessClient, HMACCredentials
                    from limitless_sdk.types import Side as LimitlessSide, OrderType as LimitlessOrderType
                    
                    # scale collateral to 6 decimals, default size determination
                    if requested_position_usd is not None:
                        spend_amount = min(requested_position_usd, quote_balance)
                    elif requested_pct is not None:
                        spend_amount = quote_balance * requested_pct
                    else:
                        spend_amount = quote_balance * 0.5
                    
                    # Limitless SDK new_order_client using EOA private key
                    async with LimitlessClient(
                        base_url="https://api.limitless.exchange",
                        hmac_credentials=HMACCredentials(token_id=api_key, secret=api_secret)
                    ) as limitless_c:
                        
                        order_client = limitless_c.new_order_client(private_key)
                        try:
                            # Pre-warm cached user profile to prevent profile mismatch in SDK
                            profile = await limitless_c.portfolio.get_current_profile()
                            if profile and isinstance(profile, dict) and "id" in profile:
                                from limitless_sdk.orders.client import UserData, OrderBuilder
                                order_client._cached_user_data = UserData(
                                    user_id=profile["id"],
                                    fee_rate_bps=profile.get("rank", {}).get("feeRateBps", 300)
                                )
                                order_client._builder = OrderBuilder(
                                    maker_address=order_client._wallet.address,
                                    fee_rate_bps=order_client._cached_user_data.fee_rate_bps,
                                    price_tick=0.001
                                )
                        except Exception:
                            pass

                        # Extract real Limitless market slug + token side (YES/NO) from pos_symbol.
                        # Strategies encode the outcome differently:
                        #   binary_arb:           "oracle_{slug}_{YES|NO}"
                        #   atomic_crypto:        "limitless_crypto_{slug}_{YES|NO}"
                        #   sports_arb:           "{platform}_{event_id}_{slug}"
                        #   cross_platform 1xN:   "limitless_macro_{parent}_{outcome_slug}"
                        #   cross_platform 2-leg: "{limitless_slug}" (side in signal.reason)
                        #   negrisk/plain:        "{slug}"
                        import re
                        pos_symbol = getattr(signal, "symbol", self.symbol)
                        raw = pos_symbol
                        token = None
                        upper = raw.upper()
                        for suffix in ("_YES", "_NO"):
                            if upper.endswith(suffix):
                                token = suffix[1:]
                                raw = raw[: -len(suffix)]
                                break

                        market_slug = raw
                        if market_slug.startswith("oracle_"):
                            market_slug = market_slug[len("oracle_"):]
                        elif market_slug.startswith("limitless_crypto_"):
                            market_slug = market_slug[len("limitless_crypto_"):]
                        else:
                            parts = market_slug.split("_")
                            if len(parts) >= 3 and parts[0] in ("limitless", "kalshi", "polymarket"):
                                market_slug = parts[-1]

                        if token is None:
                            reason = getattr(signal, "reason", "") or ""
                            m = re.search(r"\b(YES|NO)\b", reason)
                            if m:
                                token = m.group(0).upper()
                        token = token or "YES"

                        # Resolve numeric token_id from the real market (the slug is NOT the token_id).
                        market = await limitless_c.markets.get_market(market_slug)
                        # condition_id de ESTA pata específica (cada sub-mercado de un
                        # grupo NegRisk/sports tiene el suyo) — se guarda con la posición
                        # para poder redimir la pata ganadora al resolver.
                        leg_condition_id = getattr(market, "condition_id", None)
                        if token == "NO" and getattr(market, "tokens", None):
                            token_id = market.tokens.no
                        elif token == "YES" and getattr(market, "tokens", None):
                            token_id = market.tokens.yes
                        else:
                            orderbook = await limitless_c.markets.get_orderbook(market_slug)
                            token_id = orderbook.token_id
                        
                        # Truncate to 6 decimal places (Limitless API max precision)
                        spend_amount = float(f"{spend_amount:.6f}")
                        
                        # OrderBookWalker: Validate liquidity before sending order.
                        # Solo aplica a órdenes taker (FOK). Las GTC maker post-only descansan
                        # en el book al precio límite — no hay slippage ni fill parcial.
                        is_gtc = getattr(signal, "order_type", None) == "GTC"
                        if not is_gtc:
                            try:
                                from src.engine.orderbook_walker import orderbook_walker
                                
                                # Fetch orderbook for this market
                                orderbook = await limitless_c.markets.get_orderbook(market_slug)
                                
                                if orderbook and hasattr(orderbook, 'bids') and hasattr(orderbook, 'asks'):
                                    if token == "NO":
                                        # Invert orderbook for NO outcome (binary complement: bid_NO = 1 - ask_YES, ask_NO = 1 - bid_YES)
                                        ob_dict = {
                                            'bids': [{'price': str(round(1.0 - float(a.price), 4)), 'size': str(a.size)} for a in (orderbook.asks or []) if float(a.price) < 1.0],
                                            'asks': [{'price': str(round(1.0 - float(b.price), 4)), 'size': str(b.size)} for b in (orderbook.bids or []) if float(b.price) > 0.0],
                                        }
                                    else:
                                        # Convert to dict format expected by OrderBookWalker
                                        ob_dict = {
                                            'bids': [{'price': str(b.price), 'size': str(b.size)} for b in (orderbook.bids or [])],
                                            'asks': [{'price': str(a.price), 'size': str(a.size)} for a in (orderbook.asks or [])],
                                        }
                                    
                                    # Simulate fill to check liquidity and slippage
                                    fill_result = orderbook_walker.simulate_fill(
                                        orderbook=ob_dict,
                                        side=signal.side,
                                        size_usd=spend_amount,
                                    )
                                    
                                    # Log the liquidity analysis
                                    self.db.log(
                                        "INFO",
                                        f"[OrderBookWalker] Liquidity check ({token} {signal.side}): "
                                        f"best_price={fill_result.best_price:.4f}, "
                                        f"avg_price={fill_result.avg_price:.4f}, "
                                        f"slippage={fill_result.slippage_pct:.2f}%, "
                                        f"levels_consumed={fill_result.levels_consumed}, "
                                        f"partial_fill={fill_result.partial_fill}",
                                        self.worker_id,
                                    )
                                    
                                    # Para ventas de emergencia (Scratch Unwind / Exit), permitir hasta 15% slippage para no atrapar capital
                                    max_allowed_slippage = 15.0 if signal.side == "SELL" else 2.0
                                    if fill_result.slippage_pct > max_allowed_slippage:
                                        self.db.log(
                                            "WARNING",
                                            f"[OrderBookWalker] REJECTED: Slippage too high ({fill_result.slippage_pct:.2f}% > {max_allowed_slippage}%). "
                                            f"Insufficient liquidity for ${spend_amount:.2f} order.",
                                            self.worker_id,
                                        )
                                        raise RuntimeError(f"rejected: slippage too high ({fill_result.slippage_pct:.2f}%) in OrderBookWalker for {market_slug}")
                                    
                                    # Reject if partial fill (not enough liquidity)
                                    if fill_result.partial_fill:
                                        self.db.log(
                                            "WARNING",
                                            f"[OrderBookWalker] REJECTED: Partial fill detected. "
                                            f"Only ${fill_result.total_cost:.2f} of ${spend_amount:.2f} would fill.",
                                            self.worker_id,
                                        )
                                        raise RuntimeError(f"rejected: partial fill in OrderBookWalker for {market_slug}")
                            except Exception as obw_error:
                                # FAIL-SAFE: If liquidity check fails, reject the order
                                self.db.log(
                                    "WARNING",
                                    f"[OrderBookWalker] REJECTED: Liquidity check failed: {obw_error}. "
                                    f"Cannot verify liquidity for ${spend_amount:.2f} order.",
                                    self.worker_id,
                                )
                                raise RuntimeError(f"rejected: liquidity check failed: {obw_error}")
                        
                        self.db.log(
                            "INFO",
                            f"Enviando orden a Limitless Mainnet: {signal.side} {token} {spend_amount:.2f} USDC en {market_slug} (token_id={token_id})",
                            self.worker_id,
                        )
                        
                        # GTC = limit maker post-only (0% fees). FOK = taker (fill or kill).
                        num_contracts = float(spend_amount)
                        actual_spend_usd = round(num_contracts * float(price), 4)

                        if is_gtc:
                            # Para GTC en Limitless SDK, 'size' es el número de contratos/shares.
                            # post_only=True rechaza la orden si cruzaria (asegura rol maker).
                            # Dead-Man's Switch: TTL corto en la firma EIP-712 para que la orden expire sola si el bot cae.
                            ttl_seconds = int(os.getenv("MAKER_ORDER_TTL_SECONDS", "120"))
                            ttl_exp = int(time.time()) + ttl_seconds
                            sig_exp = getattr(signal, "expiration_timestamp", None)
                            order_exp = int(min(ttl_exp, sig_exp)) if sig_exp else ttl_exp
                            response = await order_client.create_order(
                                token_id=str(token_id),
                                side=LimitlessSide.BUY if signal.side == "BUY" else LimitlessSide.SELL,
                                order_type=LimitlessOrderType.GTC,
                                market_slug=market_slug,
                                price=float(price),
                                size=num_contracts,
                                expiration=order_exp,
                                post_only=True,
                            )
                        else:
                            # We use FOK (Fill Or Kill) style execution for taker orders
                            # Limitless SDK espera USDC para BUY (maker_amount = spend_amount),
                            # pero cantidad de shares exactas para SELL (maker_amount = shares)
                            if signal.side == "SELL":
                                if getattr(signal, "amount", None) and signal.amount > 0:
                                    fok_amount = float(signal.amount)
                                elif getattr(signal, "position_size_usd", None) and signal.position_size_usd > 0:
                                    fok_amount = float(signal.position_size_usd)
                                else:
                                    fok_amount = (spend_amount / price) if price > 0 else 1.0

                                # PROTECCIÓN ANTI-OVERSELL: Limitar al saldo real disponible en CLOB
                                try:
                                    clob_pos = await limitless_c.portfolio.get_clob_positions()
                                    if isinstance(clob_pos, list):
                                        for cp in clob_pos:
                                            if isinstance(cp, dict) and cp.get("market", {}).get("slug") == market_slug:
                                                tb = cp.get("tokensBalance", {})
                                                avail = float(tb.get(token.lower(), 0) or 0) / 1e6
                                                if avail > 0:
                                                    fok_amount = min(fok_amount, avail)
                                                else:
                                                    self.db.log("WARNING", f"[SELL Abortado] Saldo disponible en CLOB para {token} en {market_slug} es 0.", self.worker_id)
                                                    raise RuntimeError(f"rejected: zero token balance in CLOB for {token} in {market_slug}")
                                                break
                                except Exception as clob_err:
                                    if "rejected:" in str(clob_err):
                                        raise
                                    self.db.log("WARNING", f"[SELL] Error consultando CLOB positions: {clob_err}", self.worker_id)

                                fok_amount = round(fok_amount, 4)
                                if fok_amount <= 0.0001:
                                    self.db.log("WARNING", f"[SELL Abortado] Saldo insuficiente de tokens ({fok_amount}) para {market_slug}", self.worker_id)
                                    raise RuntimeError(f"rejected: insufficient tokens ({fok_amount}) for {market_slug}")
                            else:
                                fok_amount = spend_amount

                            response = await order_client.create_order(
                                token_id=str(token_id),
                                side=LimitlessSide.BUY if signal.side == "BUY" else LimitlessSide.SELL,
                                order_type=LimitlessOrderType.FOK,
                                market_slug=market_slug,
                                maker_amount=fok_amount,
                            )
                        
                        order_id = response.order.id if hasattr(response, "order") and response.order else "N/A"
                        signal.external_order_id = str(order_id)
                        signal.is_resting = (is_gtc and self.feeder_type == "maker_two_leg")

                        # GTC = limit maker post-only (0% fees). FOK = taker (fill or kill).
                        if is_gtc:
                            if self.feeder_type == "maker_two_leg":
                                # Enfoque Maker Two-Leg Asíncrono (Simultáneo):
                                # La orden Maker ya fue aceptada en el CLOB (order_id).
                                # NO bloqueamos el hilo esperando 30 segundos; la registramos como RESTING
                                # para que la Pata 2 se envíe de inmediato y ambas queden vivas en el libro.
                                from src.engine.maker_taker_coordinator import maker_taker_coordinator, RestingMakerOrder
                                
                                target_asset = None
                                for sym in ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE"]:
                                    if sym.lower() in market_slug.lower():
                                        target_asset = sym
                                        break

                                resting_ord = RestingMakerOrder(
                                    order_id=str(order_id),
                                    worker_id=self.worker_id,
                                    market_slug=market_slug,
                                    token_id=str(token_id),
                                    side=signal.side,
                                    price=float(price),
                                    spend_amount=actual_spend_usd,
                                    shares=num_contracts,
                                    leg_name="YES" if "_YES" in signal.symbol else "NO",
                                    hedge_token_id="",
                                    hedge_leg_name="NO" if "_YES" in signal.symbol else "YES",
                                    hedge_max_price=float(1.0 - price),
                                    max_total_cost=float(os.getenv("MAKER_MAX_TOTAL_COST", "0.985")),
                                    target_asset=target_asset,
                                    expires_at=getattr(signal, "expiration_timestamp", None),
                                )
                                maker_taker_coordinator.register_order(resting_ord)

                                # CANCEL-ON-REPLACE: Cancelar cualquier orden previa de la misma pata en este mercado
                                current_leg = resting_ord.leg_name
                                for old_ord in list(maker_taker_coordinator.get_active_orders(self.worker_id)):
                                    if old_ord.market_slug == market_slug and old_ord.leg_name == current_leg and old_ord.status == "RESTING" and old_ord.order_id != str(order_id):
                                        try:
                                            await order_client.cancel(old_ord.order_id)
                                            maker_taker_coordinator.mark_cancelled(old_ord.order_id, "replaced_by_new_quote")
                                            self._close_cancelled_resting_position(market_slug, "replaced_by_new_quote")
                                        except Exception:
                                            pass

                                # SINGLE-MARKET EXCLUSIVITY: Cancelar órdenes descansando en otros mercados
                                for old_ord in list(maker_taker_coordinator.get_active_orders(self.worker_id)):
                                    if old_ord.market_slug != market_slug and old_ord.status == "RESTING":
                                        try:
                                            await order_client.cancel(old_ord.order_id)
                                            maker_taker_coordinator.mark_cancelled(old_ord.order_id, "cancelled_market_switch")
                                            self._close_cancelled_resting_position(old_ord.market_slug, "cancelled_market_switch")
                                        except Exception:
                                            pass

                                # Registrar en par si ya existe la otra pata
                                existing_active = [o for o in maker_taker_coordinator.get_active_orders(self.worker_id) if o.market_slug == market_slug and o.order_id != str(order_id)]
                                if existing_active:
                                    other = existing_active[0]
                                    yes_id = str(order_id) if "_YES" in signal.symbol else other.order_id
                                    no_id = other.order_id if "_YES" in signal.symbol else str(order_id)
                                    maker_taker_coordinator.register_pair(
                                        market_slug=market_slug,
                                        yes_order_id=yes_id,
                                        no_order_id=no_id,
                                        target_total_cost=round(float(price) + other.price, 4),
                                        worker_id=self.worker_id,
                                    )
                                    self.db.log("INFO", f"💎 [Maker Two-Leg] Par registrado en el libro: YES={yes_id[:8]} + NO={no_id[:8]}", self.worker_id)
                            else:
                                timeout_s = float(os.getenv("LIMITLESS_FILL_CONFIRM_TIMEOUT_SECONDS", "30"))
                                from src.engine.fill_confirmation import confirm_limitless_fill
                                confirm = await confirm_limitless_fill(
                                    order_id, api_key, api_secret, timeout_seconds=timeout_s
                                )
                                if not confirm.filled:
                                    try:
                                        await order_client.cancel(order_id)
                                    except Exception:
                                        pass
                                    raise RuntimeError(
                                        f"rejected: orden Limitless {order_id} no confirmó fill "
                                        f"({confirm.reason}), orden cancelada"
                                    )
                        else:
                            # FOK: fill-or-kill. Sin maker_matches, se mató sin llenar nada.
                            if not getattr(response, "maker_matches", None):
                                raise RuntimeError(
                                    f"rejected: orden FOK Limitless {order_id} no tuvo matches (killed)"
                                )

                        _exec_ms = (time.time() - _t_exec_start) * 1000
                        _q_ms = getattr(signal, '_queue_latency_ms', None)
                        _s_ms = getattr(signal, '_strategy_latency_ms', None)
                        _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
                        
                        trade_status = "RESTING" if (is_gtc and self.feeder_type == "maker_two_leg") else "COMPLETED"
                        trade_amount = num_contracts if is_gtc else (spend_amount / price if signal.side == "BUY" else spend_amount)
                        trade_total = actual_spend_usd if is_gtc else spend_amount
                        self.db.save_trade(
                            symbol=pos_symbol,
                            side=signal.side,
                            price=price,
                            amount=trade_amount,
                            total=trade_total,
                            external_order_id=str(order_id),
                            status=trade_status,
                            worker_id=self.worker_id,
                            position_id=getattr(signal, "position_id", None),
                            latency_ms=_total_ms,
                            queue_latency_ms=_q_ms,
                            strategy_latency_ms=_s_ms,
                            execution_latency_ms=_exec_ms,
                        )

                        # Solo enviar notificación a Telegram si se llenó de inmediato (no si queda resting)
                        if trade_status == "COMPLETED":
                            try:
                                from src.telegram_bot import telegram_bot
                                if telegram_bot.enabled:
                                    telegram_bot.send_fill_confirmed(
                                        worker_id=self.worker_id,
                                        market_slug=market_slug,
                                        token=token,
                                        side=signal.side,
                                        price=float(price),
                                        amount=trade_amount,
                                        total_usd=float(trade_total),
                                        order_id=str(order_id),
                                        latency_ms=_exec_ms,
                                        category="crypto" if ("crypto" in self.symbol.lower() or "up-or-down" in market_slug) else "sports"
                                    )
                            except Exception as _tg_err:
                                print(f"[Supervisor TG Fill Error] {_tg_err}")
                        
                        # Sync portfolio values (USDC lives on Base MAINNET, not Sepolia)
                        wallet_address = order_client.wallet_address
                        try:
                            from web3 import Web3
                            abi = [ { 'constant': True, 'inputs': [{'name': '_owner', 'type': 'address'}], 'name': 'balanceOf', 'outputs': [{'name': 'balance', 'type': 'uint256'}], 'payable': False, 'stateMutability': 'view', 'type': 'function' } ]
                            # USDC contract on Base mainnet
                            usdc_address = '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'
                            usdc_balance = 0.0
                            for rpc_url in ('https://mainnet.base.org', 'https://base-mainnet.public.blastapi.io', 'https://rpc.ankr.com/base'):
                                try:
                                    w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={'timeout': 5}))
                                    if w3.is_connected():
                                        usdc_contract = w3.eth.contract(address=usdc_address, abi=abi)
                                        usdc_balance = usdc_contract.functions.balanceOf(wallet_address).call() / 10**6
                                        break
                                except Exception:
                                    continue
                            self._update_db_portfolio(self.quote_asset, usdc_balance)
                        except Exception as be:
                            self.db.log(
                                "WARNING",
                                f"No se pudo sincronizar balance USDC on-chain: {be}",
                                self.worker_id,
                            )
                        
                        if signal.side == "BUY":
                            if not getattr(signal, "position_id", None):
                                pos_amount = num_contracts if is_gtc else ((spend_amount / price) if (price > 0 and spend_amount > 0) else (requested_position_usd if requested_position_usd else 1.0))
                                position_id = self.db.save_position(
                                    self.worker_id,
                                    pos_symbol,
                                    "BUY",
                                    price,
                                    pos_amount,
                                    condition_id=leg_condition_id,
                                )
                                if position_id and hasattr(self.strategy, "_arb_groups"):
                                    for gid, grp in self.strategy._arb_groups.items():
                                        if pos_symbol.startswith(gid):
                                            grp.setdefault("position_ids", []).append(position_id)
                                            break
                                if position_id and hasattr(self.strategy, "_position_id") and not self.strategy._position_id:
                                    self.strategy._position_id = position_id
                        else:
                            open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
                            matched = [p for p in open_pos if p and isinstance(p, dict) and p.get("symbol") == pos_symbol]
                            if matched:
                                self.db.close_position(
                                    matched[0]["id"], price, signal.reason, worker_id=self.worker_id
                                )
                        from src.engine.circuit_breaker import circuit_breaker
                        circuit_breaker.record_execution_success()
                        return str(order_id)
                except Exception as e:
                    err_str = str(e or repr(e))
                    if "rejected:" not in err_str.lower():
                        from src.engine.circuit_breaker import circuit_breaker
                        if circuit_breaker.record_execution_error(err_str):
                            self.is_running = False
                            await self.cancel_all_resting_orders("consecutive_execution_errors")
                    self.db.log(
                        "ERROR",
                        f"RECHAZADO: fallo en ejecución on-chain Limitless: {err_str}. No se crea posición simulada (Modo Estricto Real).",
                        self.worker_id,
                    )
                    # Si falla una pata y la estrategia tiene señales pendientes (como la pata 2 de un par),
                    # abortar y limpiar el buffer para evitar que la segunda pata se envíe sin cobertura
                    if hasattr(self.strategy, "_pending_signals") and self.strategy._pending_signals:
                        cleared_cnt = len(self.strategy._pending_signals)
                        self.strategy._pending_signals.clear()
                        self.db.log(
                            "WARNING",
                            f"[FillGuard] Canceladas {cleared_cnt} señal(es) pendiente(s) de segunda pata para evitar posición desbalanceada.",
                            self.worker_id,
                        )
                    # Re-lanzar para que el llamador (FillGuard/execute_fn) sepa que
                    # esta pata falló — antes se registraba como si nada, sin
                    # disparar el mecanismo de recuperación de patas ya llenadas.
                    raise
            
        # 5. SIMULACIÓN LOCAL MOCK / FALLBACK GENERAL
        if signal.side == "BUY":
            if requested_position_usd is not None:
                spend_amount = min(requested_position_usd, quote_balance)
                amount_to_buy = spend_amount / price
            elif requested_pct is not None:
                spend_amount = quote_balance * requested_pct
                amount_to_buy = spend_amount / price
            elif requested_amount is not None:
                amount_to_buy = requested_amount
                spend_amount = amount_to_buy * price
            else:
                spend_amount = quote_balance * 0.5
                amount_to_buy = spend_amount / price

            if self.execution_type == "simulation":
                # Simulation: allow virtual fills even with $0 balance
                # Seed initial capital if portfolio is empty
                if quote_balance < spend_amount and quote_balance <= 0.0:
                    initial_capital = float(os.getenv("INITIAL_VIRTUAL_CAPITAL", "1000.0"))
                    self.db.log(
                        "INFO",
                        f"Simulation: seeding ${initial_capital:.2f} virtual capital for {self.worker_id}",
                        self.worker_id,
                    )
                    self._update_db_portfolio(self.quote_asset, initial_capital)
                    quote_balance = initial_capital
                elif quote_balance < spend_amount:
                    self.db.log(
                        "WARNING",
                        f"Saldo insuficiente. Requerido: {spend_amount:.2f} {self.quote_asset}, Disponible: {quote_balance:.2f} {self.quote_asset}.",
                        self.worker_id,
                    )
                    return
            else:
                if quote_balance < spend_amount:
                    self.db.log(
                        "WARNING",
                        f"Saldo insuficiente. Requerido: {spend_amount:.2f} {self.quote_asset}, Disponible: {quote_balance:.2f} {self.quote_asset}.",
                        self.worker_id,
                    )
                    return

            new_quote = quote_balance - spend_amount
            new_base = base_balance + amount_to_buy

            _exec_ms = (time.time() - _t_exec_start) * 1000
            _q_ms = getattr(signal, '_queue_latency_ms', None)
            _s_ms = getattr(signal, '_strategy_latency_ms', None)
            _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
            self.db.save_trade(
                symbol=self.symbol,
                side="BUY",
                price=price,
                amount=amount_to_buy,
                total=spend_amount,
                status="COMPLETED",
                worker_id=self.worker_id,
                position_id=getattr(signal, "position_id", None),
                latency_ms=_total_ms,
                queue_latency_ms=_q_ms,
                strategy_latency_ms=_s_ms,
                execution_latency_ms=_exec_ms,
            )
            self._update_db_portfolio(self.quote_asset, new_quote)
            self._update_db_portfolio(self.base_asset, new_base)

            pos_symbol = getattr(signal, "symbol", self.symbol)
            if not getattr(signal, "position_id", None):
                sim_pos_amount = amount_to_buy if amount_to_buy > 0 else (requested_position_usd if requested_position_usd else 1.0)
                position_id = self.db.save_position(
                    self.worker_id,
                    pos_symbol,
                    "BUY",
                    price,
                    sim_pos_amount,
                )
                if position_id and hasattr(self.strategy, "_arb_groups"):
                    for gid, grp in self.strategy._arb_groups.items():
                        if pos_symbol.startswith(gid):
                            grp.setdefault("position_ids", []).append(position_id)
                            break
                if (
                    position_id
                    and hasattr(self.strategy, "_position_id")
                    and not self.strategy._position_id
                ):
                    self.strategy._position_id = position_id

            self.db.log(
                "INFO",
                f"Compra simulada completada. Nuevo saldo: {new_quote:.2f} {self.quote_asset}, {new_base:.6f} {self.base_asset}",
                self.worker_id,
            )
        elif signal.side == "SELL":
            if requested_position_usd is not None:
                amount_to_sell = min(requested_position_usd / price, base_balance)
            elif requested_pct is not None:
                amount_to_sell = min(base_balance * requested_pct, base_balance)
            elif requested_amount is not None:
                amount_to_sell = min(requested_amount, base_balance)
            else:
                amount_to_sell = base_balance

            if base_balance < amount_to_sell:
                self.db.log(
                    "WARNING",
                    f"Sin {self.base_asset} suficiente en cartera. Requerido: {amount_to_sell:.6f}, Disponible: {base_balance:.6f}.",
                    self.worker_id,
                )
                return

            revenue = amount_to_sell * price
            new_quote = quote_balance + revenue
            new_base = base_balance - amount_to_sell

            _exec_ms = (time.time() - _t_exec_start) * 1000
            _q_ms = getattr(signal, '_queue_latency_ms', None)
            _s_ms = getattr(signal, '_strategy_latency_ms', None)
            _total_ms = ((_q_ms or 0) + (_s_ms or 0) + _exec_ms) if (_q_ms is not None) else None
            self.db.save_trade(
                symbol=self.symbol,
                side="SELL",
                price=price,
                amount=amount_to_sell,
                total=revenue,
                status="COMPLETED",
                worker_id=self.worker_id,
                position_id=getattr(signal, "position_id", None),
                latency_ms=_total_ms,
                queue_latency_ms=_q_ms,
                strategy_latency_ms=_s_ms,
                execution_latency_ms=_exec_ms,
            )
            self._update_db_portfolio(self.quote_asset, new_quote)
            self._update_db_portfolio(self.base_asset, new_base)

            pos_symbol = getattr(signal, "symbol", self.symbol)
            open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
            matched = [p for p in open_pos if p and isinstance(p, dict) and p.get("symbol") == pos_symbol]
            if matched:
                self.db.close_position(
                    matched[0]["id"], price, signal.reason, worker_id=self.worker_id
                )

            self.db.log(
                "INFO",
                f"Venta simulada completada. Nuevo saldo: {new_quote:.2f} {self.quote_asset}, {new_base:.6f} {self.base_asset}",
                self.worker_id,
            )

    async def _sync_alpaca_portfolio(self):
        if self.execution_type == "simulation":
            return
        if not self.alpaca_client or self.feeder_type != "alpaca":
            return

        try:
            self.db.log(
                "INFO", "Sincronizando portafolio con Alpaca...", self.worker_id
            )
            account = await asyncio.to_thread(self.alpaca_client.get_account)
            cash = float(account.cash)
            self._update_db_portfolio(self.quote_asset, cash)

            positions = await asyncio.to_thread(self.alpaca_client.get_all_positions)
            base_qty = 0.0
            alpaca_target_symbol = self.feeder.symbol.replace("/", "").upper()

            for position in positions:
                if position.symbol.upper() == alpaca_target_symbol:
                    base_qty = float(position.qty)
                    break
            self._update_db_portfolio(self.base_asset, base_qty)
            self.db.log(
                "INFO",
                f"Sincronización de Alpaca exitosa. {self.quote_asset}: {cash:.2f}, {self.base_asset}: {base_qty:.6f}",
                self.worker_id,
            )

            # Sincronizar estado de órdenes pendientes con Alpaca
            pending_trades = self.db.get_pending_trades(self.worker_id)
            for trade in pending_trades:
                ext_id = trade.get("external_order_id")
                if ext_id:
                    try:
                        order_detail = await asyncio.to_thread(
                            self.alpaca_client.get_order_by_id, ext_id
                        )
                        current_status = (
                            str(order_detail.status.value).upper()
                            if hasattr(order_detail.status, "value")
                            else str(order_detail.status).upper()
                        )
                        if current_status == "FILLED":
                            self.db.update_trade_status(ext_id, "COMPLETED")
                            self.db.log(
                                "INFO",
                                f"Orden {ext_id} completada y marcada como COMPLETED en la base de datos.",
                                self.worker_id,
                            )
                        elif current_status in ["CANCELED", "EXPIRED", "REJECTED"]:
                            self.db.update_trade_status(ext_id, current_status)
                            self.db.log(
                                "INFO",
                                f"Orden {ext_id} cancelada/expirada en Alpaca. Estado DB: {current_status}.",
                                self.worker_id,
                            )
                    except Exception:
                        pass
        except Exception as e:
            self.db.log(
                "ERROR", f"Error al sincronizar con Alpaca: {e}", self.worker_id
            )

    async def _sync_oanda_portfolio(self):
        if not self.oanda_account_id or not self.oanda_token:
            return
        try:
            self.db.log("INFO", "Sincronizando portafolio con OANDA...", self.worker_id)
            response = await asyncio.to_thread(
                requests.get,
                self.oanda_rest_url,
                headers={
                    "Authorization": f"Bearer {self.oanda_token}",
                    "Content-Type": "application/json",
                },
            )
            if response.status_code == 200:
                data = response.json()
                account = data.get("account", {})
                balance = float(account.get("balance", 0.0))
                self._update_db_portfolio(self.quote_asset, balance)

                positions = account.get("positions", [])
                base_qty = 0.0
                for pos in positions:
                    if pos.get("instrument") == self.feeder.symbol:
                        long_units = float(pos.get("long", {}).get("units", 0.0))
                        short_units = float(pos.get("short", {}).get("units", 0.0))
                        base_qty = long_units - short_units
                        break
                self._update_db_portfolio(self.base_asset, base_qty)
                self.db.log(
                    "INFO",
                    f"Sincronización de OANDA exitosa. {self.quote_asset}: {balance:.2f}, {self.base_asset}: {base_qty:.2f}",
                    self.worker_id,
                )
            else:
                self.db.log(
                    "ERROR",
                    f"Fallo al sincronizar portafolio con OANDA. Status: {response.status_code}",
                    self.worker_id,
                )
        except Exception as e:
            self.db.log("ERROR", f"Error al sincronizar con OANDA: {e}", self.worker_id)

    async def _sync_kalshi_portfolio(self):
        if self.execution_type == "simulation":
            return
        if not self.kalshi_api_key_id or not self.kalshi_private_key_path:
            return
        try:
            # Sincronización real de balance de la cuenta de Kalshi v2
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding
            import base64

            with open(self.kalshi_private_key_path, "rb") as key_file:
                private_key = serialization.load_pem_private_key(
                    key_file.read(), password=None
                )

            path = "/portfolio/balance"
            timestamp = str(int(datetime.datetime.now().timestamp() * 1000))
            message = f"{timestamp}GET{path}".encode("utf-8")
            signature = private_key.sign(
                message,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.MAX_LENGTH,
                ),
                hashes.SHA256(),
            )
            b64_sig = base64.b64encode(signature).decode("utf-8")

            response = await asyncio.to_thread(
                requests.get,
                f"{self.kalshi_rest_url}{path}",
                headers={
                    "KALSHI-ACCESS-KEY": self.kalshi_api_key_id,
                    "KALSHI-ACCESS-SIGNATURE": b64_sig,
                    "KALSHI-ACCESS-TIMESTAMP": timestamp,
                    "Content-Type": "application/json",
                },
            )
            if response.status_code == 200:
                data = response.json()
                balance_cents = float(data.get("balance", 0.0))
                balance = balance_cents / 100.0
                self._update_db_portfolio(self.quote_asset, balance)
                self.db.log(
                    "INFO",
                    f"Sincronización de Kalshi exitosa. USD: {balance:.2f}",
                    self.worker_id,
                )
            else:
                self.db.log(
                    "ERROR",
                    f"Fallo al sincronizar con Kalshi. Status: {response.status_code}",
                    self.worker_id,
                )
        except Exception as e:
            self.db.log(
                "ERROR", f"Error al sincronizar con Kalshi: {e}", self.worker_id
            )

    async def _warm_up_strategy(self):
        try:
            if self.feeder_type == "alpaca":
                self.db.log(
                    "INFO",
                    f"Pre-cargando historial de {self.symbol} desde Alpaca...",
                    self.worker_id,
                )
                api_key = os.getenv("ALPACA_API_KEY")
                secret_key = os.getenv("ALPACA_SECRET_KEY")
                is_crypto = (
                    self.feeder.is_crypto if hasattr(self.feeder, "is_crypto") else True
                )
                bar_interval = (
                    self.strategy.bar_interval
                    if hasattr(self.strategy, "bar_interval")
                    else 60
                )

                from alpaca.data.timeframe import TimeFrame

                if bar_interval <= 60:
                    tf = TimeFrame.Minute
                    minutes_back = 2000  # Incrementar para evitar el vacío por retraso del feed gratuito de Alpaca (gap de ~5 horas)
                elif bar_interval <= 300:
                    tf = TimeFrame.Minute
                    minutes_back = 5000
                else:
                    tf = TimeFrame.Hour
                    minutes_back = 10000

                from datetime import timedelta, timezone

                start_time = datetime.datetime.now(timezone.utc) - timedelta(
                    minutes=minutes_back
                )

                import pandas as pd

                if is_crypto:
                    from alpaca.data.historical import CryptoHistoricalDataClient
                    from alpaca.data.requests import CryptoBarsRequest

                    client = CryptoHistoricalDataClient(api_key, secret_key)
                    request_params = CryptoBarsRequest(
                        symbol_or_symbols=self.feeder.symbol,
                        timeframe=tf,
                        start=start_time,
                        end=datetime.datetime.now(timezone.utc),
                    )
                    bars = await asyncio.to_thread(
                        client.get_crypto_bars, request_params
                    )
                else:
                    from alpaca.data.historical import StockHistoricalDataClient
                    from alpaca.data.requests import StockBarsRequest

                    client = StockHistoricalDataClient(api_key, secret_key)
                    request_params = StockBarsRequest(
                        symbol_or_symbols=self.feeder.symbol,
                        timeframe=tf,
                        start=start_time,
                        end=datetime.datetime.now(timezone.utc),
                    )
                    bars = await asyncio.to_thread(
                        client.get_stock_bars, request_params
                    )

                if bars and self.feeder.symbol in bars.data:
                    symbol_bars = bars.data[self.feeder.symbol]
                    rows = []
                    for b in symbol_bars:
                        dt = b.timestamp.astimezone()
                        dt_naive = dt.replace(tzinfo=None)
                        rows.append(
                            {
                                "timestamp": dt_naive,
                                "open": float(b.open),
                                "high": float(b.high),
                                "low": float(b.low),
                                "close": float(b.close),
                                "price": float(b.close),
                            }
                        )
                    hist_df = pd.DataFrame(rows)
                    self.strategy.prices_df = hist_df.sort_values(
                        "timestamp"
                    ).reset_index(drop=True)
                    self.db.log(
                        "INFO",
                        f"Pre-carga completada. {len(self.strategy.prices_df)} velas cargadas.",
                        self.worker_id,
                    )
                else:
                    self.db.log(
                        "WARNING",
                        "No se recibieron barras históricas de Alpaca. Generando fallback sintético...",
                        self.worker_id,
                    )
                    await self._generate_synthetic_history()
            elif self.feeder_type == "binance":
                # El gráfico no debe mezclar ticks reales con un random-walk
                # local. Cargar velas reales antes de abrir el stream mantiene
                # la escala y la continuidad correctas desde el primer punto.
                self.db.log(
                    "INFO",
                    f"Pre-cargando historial real de {self.symbol} desde Binance...",
                    self.worker_id,
                )
                symbol = self.symbol.replace("/", "").upper()
                response = await asyncio.to_thread(
                    requests.get,
                    "https://api.binance.com/api/v3/klines",
                    params={"symbol": symbol, "interval": "1m", "limit": 120},
                    timeout=10,
                )
                response.raise_for_status()
                candles = response.json()
                if not candles:
                    raise ValueError("Binance no devolvió velas")

                import pandas as pd

                rows = [
                    {
                        "timestamp": datetime.datetime.utcfromtimestamp(
                            int(candle[0]) / 1000
                        ),
                        "open": float(candle[1]),
                        "high": float(candle[2]),
                        "low": float(candle[3]),
                        "close": float(candle[4]),
                        "price": float(candle[4]),
                    }
                    for candle in candles
                ]
                self.strategy.prices_df = pd.DataFrame(rows)
                if rows:
                    self.last_price = float(rows[-1]["price"])
                self.db.log(
                    "INFO",
                    f"Pre-carga Binance completada. {len(rows)} velas reales cargadas.",
                    self.worker_id,
                )
            elif self.feeder_type in ("limitless", "limitless_sports", "kalshi", "polymarket", "binary_arb", "multi_signal", "maker_making", "multi_platform", "resolution_sniper", "maker_two_leg"):
                self.db.log(
                    "INFO",
                    f"{self.feeder_type}: omitiendo historial sintético (esperando datos reales del feeder)...",
                    self.worker_id,
                )
            else:
                # Otros feeders (simulación / paper): Generar historial sintético para evitar arrancar con pantalla en blanco
                await self._generate_synthetic_history()

        except Exception as e:
            self.db.log(
                "ERROR",
                f"Error al pre-cargar datos históricos: {e}.",
                self.worker_id,
            )
            try:
                await self._generate_synthetic_history()
            except Exception:
                pass

    async def _generate_synthetic_history(self):
        try:
            self.db.log(
                "INFO",
                f"Generando historial sintético para {self.symbol} ({self.feeder_type})...",
                self.worker_id,
            )
            import pandas as pd
            import random

            # Determinar precio inicial realista
            if "BTC" in self.symbol:
                start_price = 65000.0
            elif "ETH" in self.symbol:
                start_price = 3500.0
            elif "SOL" in self.symbol:
                start_price = 140.0
            elif self.feeder_type in ["kalshi", "polymarket", "limitless", "limitless_sports"]:
                start_price = 0.50
            else:
                start_price = 100.0

            # Generar 120 velas de 1 minuto hacia atrás
            now = datetime.datetime.now(datetime.timezone.utc)
            rows = []
            current_price = start_price
            for i in range(120, 0, -1):
                dt = now - datetime.timedelta(minutes=i)
                # Camino aleatorio (Random Walk)
                if "BTC" in self.symbol or "ETH" in self.symbol or "SOL" in self.symbol:
                    change = random.uniform(-0.003, 0.003)
                    current_price = max(1.0, current_price * (1 + change))
                elif self.feeder_type in [
                    "kalshi",
                    "polymarket",
                    "limitless",
                    "limitless_sports",
                ]:
                    change = random.uniform(-0.015, 0.015)
                    current_price = max(0.05, min(0.95, current_price + change))
                else:
                    change = random.uniform(-0.003, 0.003)
                    current_price = max(1.0, current_price * (1 + change))

                # Crear valores OHLC realistas
                open_p = current_price
                close_p = current_price * (1 + random.uniform(-0.001, 0.001))
                high_p = max(open_p, close_p) * (1 + random.uniform(0, 0.002))
                low_p = min(open_p, close_p) * (1 - random.uniform(0, 0.002))

                rows.append(
                    {
                        "timestamp": dt,
                        "open": open_p,
                        "high": high_p,
                        "low": low_p,
                        "close": close_p,
                        "price": close_p,
                    }
                )

            self.strategy.prices_df = pd.DataFrame(rows)
            self.db.log(
                "INFO",
                f"Historial sintético generado. {len(self.strategy.prices_df)} velas cargadas.",
                self.worker_id,
            )
        except Exception as e:
            self.db.log(
                "ERROR", f"Error al generar historial sintético: {e}", self.worker_id
            )


class TradingEngine:
    def __init__(self, db: DatabaseManager):
        self.db = db
        self.workers = {}
        self._load_workers()
        self._setup_log_broadcast()

    def _setup_log_broadcast(self):
        """Registra un hook en DatabaseManager para transmitir logs vía WebSocket."""

        def broadcast_log(level, message, worker_id, timestamp):
            try:
                asyncio.get_event_loop().create_task(
                    ws_server.broadcast(
                        worker_id,
                        make_event(
                            "log",
                            {
                                "level": level,
                                "message": message,
                                "timestamp": timestamp.isoformat() if hasattr(timestamp, "isoformat") else str(timestamp),
                                "worker_id": worker_id,
                            },
                        ),
                    )
                )
            except Exception:
                pass  # El broadcast de logs nunca debe romper el flujo principal

        self.db.add_log_hook(broadcast_log)

    def _load_workers(self):
        # Perfil de Configuración Global de Workers: 'pure_arbitrage', 'balanced' o 'crypto_hft_volatile'
        profile_mode = os.getenv("WORKER_PROFILE_MODE", "pure_arbitrage").lower()

        # CRITICAL VALIDATION: Block cross-platform arb if mixing real + demo execution
        execution_type = os.getenv("EXECUTION_TYPE", "limitless").lower()
        kalshi_env = os.getenv("KALSHI_ENV", "demo").lower()
        
        if execution_type != "simulation" and kalshi_env == "demo":
            # Check if any worker uses cross-platform arbitrage
            # This would mix real Limitless execution with demo Kalshi execution
            # which is NOT real arbitrage — it's a directional position disguised as arb
            print("[ENGINE WARNING] ⚠️  EXECUTION_TYPE=limitless pero KALSHI_ENV=demo")
            print("[ENGINE WARNING] Cualquier worker cross-platform (Limitless+Kalshi) estaría")
            print("[ENGINE WARNING] mezclando dinero REAL con dinero FICTICIO.")
            print("[ENGINE WARNING] Esto NO es arbitraje real — es una posición direccional.")
            print("[ENGINE WARNING] Cambia KALSHI_ENV=prod para cross-platform real,")
            print("[ENGINE WARNING] o deshabilita workers cross-platform.")
            # Log to DB for audit trail
            if self.db:
                self.db.log(
                    "ERROR",
                    "CONFIGURACIÓN INVÁLIDA: EXECUTION_TYPE=limitless + KALSHI_ENV=demo. "
                    "Workers cross-platform mezclarían real con demo. "
                    "Cambia KALSHI_ENV=prod o deshabilita workers cross-platform.",
                    "engine",
                )

        if profile_mode == "pure_arbitrage":
            # Cargar parámetros desde el entorno (.env)
            sports_edge = float(os.getenv("SPORTS_ARB_EDGE_PCT", "0.03"))
            sports_size = float(os.getenv("SPORTS_POSITION_SIZE_USD", "2.0"))
            crypto_edge = float(os.getenv("CRYPTO_ARB_EDGE_PCT", "0.03"))
            crypto_size_pct = float(os.getenv("CRYPTO_POSITION_SIZE_PCT", "0.015"))
            crypto_maker_edge = float(os.getenv("CRYPTO_MAKER_EDGE_PCT", "0.05"))
            crypto_maker_size = float(os.getenv("CRYPTO_MAKER_POSITION_SIZE_USD", "10.0"))
            
            # Determinar si usar WebSocket o polling
            use_ws = os.getenv("LIMITLESS_USE_WEBSOCKET", "false").lower() == "true"
            limitless_feeder_type = "limitless_ws" if use_ws else "limitless"

            # Worker 1: Maker Rewards (spread como gap) — estrategia del repo, edge = spread
            w1_enabled = os.getenv("WORKER1_ENABLED", "true").lower() == "true"
            if w1_enabled:
                from src.strategy.maker_rewards_strategy import MakerLiquidityRewardsStrategy
                worker1 = TradingWorker("worker_1", "Limitless Maker Rewards", "ANY-INTRADAY", "maker_two_leg", self.db)
                worker1.strategy = MakerLiquidityRewardsStrategy(
                    "ANY-INTRADAY",
                    position_size_usd=crypto_maker_size,
                    min_rebate_edge_pct=crypto_maker_edge,
                    leg_size_min_usd=float(os.getenv("CRYPTO_LEG_MIN_USD", "1.0")),
                    leg_size_max_usd=float(os.getenv("CRYPTO_LEG_MAX_USD", "3.0")),
                    db=self.db,
                    worker_id="worker_1",
                    observation_only=True,
                )
                self.workers["worker_1"] = worker1

            # Worker 2: Arbitraje Cross-Platform Deportes (Limitless vs Polymarket vs Kalshi)
            w2_enabled = os.getenv("WORKER2_ENABLED", "false").lower() == "true"
            if w2_enabled:
                worker2_type = os.getenv("WORKER2_FEEDER_TYPE", "multi_platform")
                worker2 = TradingWorker("worker_2", "Cross-Platform Sports", "SPORTS", worker2_type, self.db)
                worker2.strategy = CrossPlatformArbitrageStrategy(
                    "SPORTS",
                    feeder_type=worker2_type,
                    min_edge_pct=sports_edge,
                    position_size_usd=sports_size,
                    db=self.db,
                    worker_id="worker_2",
                    observation_only=True,
                )
                self.workers["worker_2"] = worker2

            # Worker 3: Arbitraje Deportivo 1xN (Partidos de 3 opciones en Limitless)
            w3_enabled = os.getenv("WORKER3_ENABLED", "true").lower() == "true"
            if w3_enabled:
                worker3 = TradingWorker("worker_3", "Limitless Sports (3 Opciones)", "SPORTS", "limitless_sports", self.db)
                worker3.strategy = SportsArbitrageStrategy("SPORTS", min_edge_pct=sports_edge, position_size_usd=sports_size, db=self.db, worker_id="worker_3", outcomes_count=3, observation_only=True)
                self.workers["worker_3"] = worker3

            # Worker 4: Arbitraje Deportivo 1xN (todos los grupos con edge ≥ 2%)
            w4_enabled = os.getenv("WORKER4_ENABLED", "true").lower() == "true"
            if w4_enabled:
                worker4 = TradingWorker("worker_4", "Limitless Sports (2 Opciones)", "SPORTS", "limitless_sports", self.db)
                worker4.strategy = SportsArbitrageStrategy("SPORTS", min_edge_pct=sports_edge, position_size_usd=sports_size, db=self.db, worker_id="worker_4", outcomes_count=None, observation_only=True)
                self.workers["worker_4"] = worker4

            # Worker 5: Oráculo HFT de Referencia Binance Spot (0 Latency Feed)
            w5_enabled = os.getenv("WORKER5_ENABLED", "true").lower() == "true"
            if w5_enabled:
                from src.strategy.base import BaseStrategy
                class OracleOnlyStrategy(BaseStrategy):
                    def evaluate_signal(self, event):
                        return None
                worker5 = TradingWorker("worker_5", "Binance HFT Oracle", "BTCUSDT", "binance", self.db)
                worker5.strategy = OracleOnlyStrategy("BTCUSDT")
                self.workers["worker_5"] = worker5

            # Worker 6: Maker Two-Leg (compra las 2 patas YES+NO con límite maker post-only; edge = spread)
            w6_enabled = os.getenv("WORKER6_ENABLED", "true").lower() == "true"
            if w6_enabled:
                from src.strategy.maker_two_leg_strategy import MakerTwoLegStrategy
                worker6 = TradingWorker("worker_6", "Crypto Maker 2-Leg", "ANY-INTRADAY", "maker_two_leg", self.db)
                worker6.strategy = MakerTwoLegStrategy(
                    "ANY-INTRADAY",
                    min_edge_pct=crypto_maker_edge,
                    position_size_usd=crypto_maker_size,
                    leg_size_min_usd=float(os.getenv("CRYPTO_LEG_MIN_USD", "1.0")),
                    leg_size_max_usd=float(os.getenv("CRYPTO_LEG_MAX_USD", "3.0")),
                    db=self.db,
                    worker_id="worker_6",
                    observation_only=("worker_6" not in [
                        w.strip() for w in f"{os.getenv('ALLOWED_REAL_WORKERS', '')},{self.db.get_state('ALLOWED_REAL_WORKERS', '') if (self.db and hasattr(self.db, 'get_state')) else ''}".split(",") if w.strip()
                    ]),
                )
                self.workers["worker_6"] = worker6

            # Worker 7: Resolution Sniper CRYPTO (buy near-certain crypto up/down, hold to resolution)
            w7_enabled = os.getenv("WORKER7_ENABLED", "false").lower() == "true"
            if w7_enabled:
                from src.strategy.resolution_sniper import ResolutionSniperStrategy
                worker7 = TradingWorker("worker_7", "Resolution Sniper Crypto", "CRYPTO", "resolution_sniper", self.db)
                worker7.strategy = ResolutionSniperStrategy("CRYPTO", db=self.db, worker_id="worker_7")
                self.workers["worker_7"] = worker7

            # Worker 8: Resolution Sniper SPORTS (buy near-certain sports, hold to resolution)
            w8_enabled = os.getenv("WORKER8_ENABLED", "false").lower() == "true"
            if w8_enabled:
                from src.strategy.resolution_sniper import ResolutionSniperStrategy
                worker8 = TradingWorker("worker_8", "Resolution Sniper Sports", "SPORTS", "resolution_sniper", self.db)
                worker8.strategy = ResolutionSniperStrategy("SPORTS", db=self.db, worker_id="worker_8")
                self.workers["worker_8"] = worker8

            # Worker 9: Resolution Sniper FINANCE (Wall Street Equities / Commodities with Equities Oracle Guard)
            w9_enabled = os.getenv("WORKER9_ENABLED", "true").lower() == "true"
            if w9_enabled:
                from src.strategy.resolution_sniper import ResolutionSniperStrategy
                worker9 = TradingWorker("worker_9", "Resolution Sniper Finance", "FINANCE", "resolution_sniper", self.db)
                worker9.strategy = ResolutionSniperStrategy("FINANCE", db=self.db, worker_id="worker_9")
                self.workers["worker_9"] = worker9

        elif profile_mode == "crypto_hft_volatile":
            self.workers["worker_1"] = TradingWorker(
                "worker_1", "Hyperliquid BTC Perp", "BTC-PERP", "hyperliquid", self.db
            )
            self.workers["worker_2"] = TradingWorker(
                "worker_2", "dYdX v4 BTC AppChain", "BTC-USD", "dydx", self.db
            )
            self.workers["worker_3"] = TradingWorker(
                "worker_3", "Binance Lead-Lag", "BTCUSDT", "binance", self.db
            )
            self.workers["worker_4"] = TradingWorker(
                "worker_4", "Hyperliquid ETH Perp", "ETH-PERP", "hyperliquid", self.db
            )
        else:
            # Perfil Balanceado por Defecto: Predicción + Deportes + Crypto
            w1_enabled = os.getenv("WORKER1_ENABLED", "true").lower() == "true"
            w2_enabled = os.getenv("WORKER2_ENABLED", "true").lower() == "true"
            w3_enabled = os.getenv("WORKER3_ENABLED", "true").lower() == "true"

            if w1_enabled:
                w1_type = os.getenv("WORKER1_FEEDER_TYPE", "alpaca")
                w1_sym = os.getenv("WORKER1_SYMBOL", "BTC/USD")
                self.workers["worker_1"] = TradingWorker(
                    "worker_1", "Alpaca Ventana", w1_sym, w1_type, self.db
                )

            if w2_enabled:
                w2_type = os.getenv("WORKER2_FEEDER_TYPE", "limitless")
                w2_sym = os.getenv("WORKER2_SYMBOL", "fed-rate-july-2026")
                self.workers["worker_2"] = TradingWorker(
                    "worker_2", "Limitless Macro", w2_sym, w2_type, self.db
                )

            if w3_enabled:
                w3_type = os.getenv("WORKER3_FEEDER_TYPE", "limitless_sports")
                w3_sym = os.getenv("WORKER3_SYMBOL", "SPORTS")
                self.workers["worker_3"] = TradingWorker(
                    "worker_3", "Limitless Sports", w3_sym, w3_type, self.db
                )

            w4_enabled = os.getenv("WORKER4_ENABLED", "true").lower() == "true"
            if w4_enabled:
                w4_strategy = os.getenv("WORKER4_STRATEGY", "binary_arb")
                if w4_strategy == "maker_making":
                    w4_type = "maker_making"
                    w4_sym = os.getenv("WORKER4_SYMBOL", "SPORTS")
                    w4_name = "Market Making"
                else:
                    w4_type = os.getenv("WORKER4_FEEDER_TYPE", "binary_arb")
                    w4_sym = os.getenv("WORKER4_SYMBOL", "BINARY_ARB")
                    w4_name = "Binary Arb"
                self.workers["worker_4"] = TradingWorker(
                    "worker_4", w4_name, w4_sym, w4_type, self.db
                )

    @property
    def is_running(self):
        return any(w.is_running for w in self.workers.values())

    @property
    def symbol(self):
        return (
            self.workers.get("worker_1").symbol if "worker_1" in self.workers else "-"
        )

    @property
    def feeder_type(self):
        return (
            self.workers.get("worker_1").feeder_type
            if "worker_1" in self.workers
            else "mock"
        )

    @property
    def base_asset(self):
        return (
            self.workers.get("worker_1").base_asset
            if "worker_1" in self.workers
            else "-"
        )

    @property
    def quote_asset(self):
        return (
            self.workers.get("worker_1").quote_asset
            if "worker_1" in self.workers
            else "-"
        )

    @property
    def strategy(self):
        return (
            self.workers.get("worker_1").strategy
            if "worker_1" in self.workers
            else None
        )

    async def start(self, worker_id: str = None):
        if worker_id:
            if worker_id in self.workers:
                await self.workers[worker_id].start()
        else:
            for w in self.workers.values():
                await w.start()

    async def stop(self, worker_id: str = None):
        total_orders_cancelled = 0
        total_open_positions = 0
        all_open_positions = []

        if worker_id:
            if worker_id in self.workers:
                result = await self.workers[worker_id].stop()
                total_orders_cancelled += result.get("orders_cancelled", 0)
                total_open_positions += result.get("open_positions", 0)
                all_open_positions.extend(result.get("open_positions_details", []))
        else:
            for w in self.workers.values():
                result = await w.stop()
                total_orders_cancelled += result.get("orders_cancelled", 0)
                total_open_positions += result.get("open_positions", 0)
                all_open_positions.extend(result.get("open_positions_details", []))

        return {
            "orders_cancelled": total_orders_cancelled,
            "open_positions": total_open_positions,
            "open_positions_details": all_open_positions,
        }
