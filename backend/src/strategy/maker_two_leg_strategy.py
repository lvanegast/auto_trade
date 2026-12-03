"""
Maker Two-Leg Strategy (Worker 6) — Arbitraje maker de 2 patas sobre mercados binarios up-or-down.

Patrón kacho.io / 1xN puro: comprar SIEMPRE las 2 patas (YES + NO) de un mercado binario.
Como maker (órdenes límite post-only, 0% fees), el costo de las 2 patas es:

    cost_yes = yes_bid                      # comprar YES al mejor bid (maker)
    cost_no  = no_bid = 1.0 - yes_ask       # comprar NO al mejor bid de NO (maker)

    total_maker_cost = yes_bid + no_bid = 1.0 - spread
    maker_edge       = 1.0 - total_maker_cost = spread

El spread ES el edge. Si ambas patas se llenan, se paga 1 - spread y se cobra 1.00
al settlement = beneficio garantizado. Si solo se llena una pata, se persigue el
hedge de la segunda (regla kacho: NUNCA dejar pata direccional suelta).

EJECUCIÓN REAL: emite 2 SignalEvent con order_type="GTC" (limit post-only, maker 0%).
OBSERVACIÓN: registra la oportunidad en edge_snapshots para paper-PnL sin tocar capital.
"""

import time
import os
from src.strategy.base import BaseStrategy
from src.events import PriceUpdateEvent, SignalEvent
from src.utils.bounded_dict import BoundedTimeDict


class MakerTwoLegStrategy(BaseStrategy):
    def __init__(
        self,
        symbol: str,
        min_edge_pct: float = None,      # edge maker mínimo = spread mínimo (2%)
        position_size_usd: float = None, # monto USD por leg (fijo, min 0.20 / max 0.50)
        leg_size_min_usd: float = None,  # mínimo por leg
        leg_size_max_usd: float = None,  # máximo por leg
        db=None,
        worker_id: str = "worker_6",
        observation_only: bool = True,
        min_market_volume_usd: float = 5.0,  # volumen real transado mínimo para considerar el mercado "vivo"
        sequential_mode: bool = None,
        inventory_gamma: float = 0.015,
        inventory_soft_cap: float = 3.0,
        inventory_hard_cap: float = 5.0,
    ):
        super().__init__(symbol)
        if min_edge_pct is not None:
            self.min_edge_pct = float(min_edge_pct)
        else:
            self.min_edge_pct = float(os.getenv("MAKER_MIN_EDGE_PCT") or os.getenv("CRYPTO_MAKER_EDGE_PCT") or "0.015")
        self.max_edge_pct = float(os.getenv("MAKER_MAX_EDGE_PCT", "0.075"))

        if leg_size_min_usd is not None:
            self.leg_size_min_usd = float(leg_size_min_usd)
        else:
            self.leg_size_min_usd = float(os.getenv("MAKER_LEG_MIN_USD") or os.getenv("CRYPTO_LEG_MIN_USD") or "0.20")

        if leg_size_max_usd is not None:
            self.leg_size_max_usd = float(leg_size_max_usd)
        else:
            self.leg_size_max_usd = float(os.getenv("MAKER_LEG_MAX_USD") or os.getenv("CRYPTO_LEG_MAX_USD") or "0.50")

        if position_size_usd is not None:
            default_size = float(position_size_usd)
            if leg_size_max_usd is None and default_size > self.leg_size_max_usd:
                self.leg_size_max_usd = default_size
        else:
            default_size = float(os.getenv("MAKER_POSITION_SIZE_USD") or os.getenv("CRYPTO_MAKER_POSITION_SIZE_USD") or "0.35")

        # Presupuesto por leg micro-dimensionado, limitado a [min, max]
        self.position_size_usd = max(
            self.leg_size_min_usd,
            min(default_size, self.leg_size_max_usd),
        )
        self.db = db
        self.worker_id = worker_id
        self.observation_only = observation_only
        self.min_market_volume_usd = float(os.getenv("CRYPTO_MAKER_MIN_VOLUME_USD", "0.0"))
        if sequential_mode is not None:
            self.sequential_mode = sequential_mode
        else:
            self.sequential_mode = os.getenv("MAKER_SEQUENTIAL_MODE", "false").lower() in ("true", "1", "yes")

        # Parametros Avellaneda-Stoikov (poly-maker)
        self.inventory_gamma = float(os.getenv("MAKER_INVENTORY_GAMMA", str(inventory_gamma)))
        self.inventory_soft_cap = float(os.getenv("MAKER_INVENTORY_SOFT_CAP", str(inventory_soft_cap)))
        self.inventory_hard_cap = float(os.getenv("MAKER_INVENTORY_HARD_CAP", str(inventory_hard_cap)))
        # Inventario neto local por mercado: {slug: {"yes": float, "no": float}}
        self._inventory: dict = {}

        # Estado de pares en curso: {slug: {"leg1": str, "leg2": str, "filled": [..]}}
        self._active_pairs: dict = {}
        self._position_id = None
        self._pending_signals: list = []
        self._last_signal_time: dict = {}
        self.cooldown_seconds = float(os.getenv("MAKER_COOLDOWN_SECONDS", "8.0"))

        # Contadores de diagnóstico por scan
        self._diag = {
            "markets_seen": 0, "no_book": 0, "edge_filtered": 0,
            "liquidity_filtered": 0, "cooldown": 0, "opportunities": 0,
        }

        # Telegram alert cooldowns — auto-expire after 1h
        self._last_telegram_alert = BoundedTimeDict(max_size=200, ttl_seconds=3600)

        # Stats
        self.total_pairs_sent = 0
        self.successful_pairs = 0

    def evaluate_signal(self, event: PriceUpdateEvent):
        return None

    def _reset_diag(self):
        self._diag = {
            "markets_seen": 0, "no_book": 0, "edge_filtered": 0,
            "liquidity_filtered": 0, "cooldown": 0, "opportunities": 0,
        }

    def get_net_inventory(self, slug: str) -> float:
        """Retorna el inventario neto q = YES - NO desde BD en vivo (o cache local)."""
        if self.db and hasattr(self.db, "get_open_positions"):
            try:
                open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
                yes_qty = 0.0
                no_qty = 0.0
                for p in open_pos:
                    sym = (p.get("symbol") or "").upper()
                    if slug.upper() not in sym:
                        continue
                    qty = float(p.get("amount", 0.0) or 0.0)
                    if sym.endswith("_YES"):
                        yes_qty += qty
                    elif sym.endswith("_NO"):
                        no_qty += qty
                if yes_qty > 0 or no_qty > 0:
                    return yes_qty - no_qty
            except Exception:
                pass
        pos = self._inventory.get(slug, {"yes": 0.0, "no": 0.0})
        return pos.get("yes", 0.0) - pos.get("no", 0.0)

    def _compute_dynamic_leg_size_usd(self, net_edge: float, yes_depth: float, no_depth: float) -> float:
        """Dimensiona el tamaño por pata según edge neto, liquidez del book y equity del worker."""
        min_sz = self.leg_size_min_usd
        max_sz = self.leg_size_max_usd

        # 1. Escalar por calidad de edge respecto al mínimo viable [0.75x .. 1.5x]
        edge_ratio = (net_edge / self.min_edge_pct) if self.min_edge_pct > 0 else 1.0
        edge_mult = max(0.75, min(1.5, edge_ratio))
        sized = self.position_size_usd * edge_mult

        # 2. Limitar a porcentaje de profundidad real en el lado más delgado
        max_book_pct = float(os.getenv("MAKER_MAX_BOOK_PCT", "0.25"))
        min_depth = min(yes_depth, no_depth)
        if min_depth > 0:
            sized = min(sized, min_depth * max_book_pct)

        # 3. Limitar a fracción de equity del worker (Fractional Kelly / risk cap)
        if self.db and hasattr(self.db, "get_total_equity_usd"):
            try:
                equity = float(self.db.get_total_equity_usd(worker_id=self.worker_id) or 0.0)
                if equity > 0:
                    max_eq_pct = float(os.getenv("MAKER_MAX_EQUITY_PCT_PER_LEG", "0.10"))
                    sized = min(sized, equity * max_eq_pct)
            except Exception:
                pass

        return round(max(min_sz, min(sized, max_sz)), 4)

    def update_inventory(self, slug: str, leg: str, qty: float):
        """Actualiza el inventario local tras confirmacion de fill."""
        if slug not in self._inventory:
            self._inventory[slug] = {"yes": 0.0, "no": 0.0}
        leg_key = leg.lower()
        if leg_key in self._inventory[slug]:
            self._inventory[slug][leg_key] += qty

    def on_price_update(self, event: PriceUpdateEvent) -> SignalEvent | None:
        super().on_price_update(event)

        # Check pending queue first (leg 2 of previous pair)
        if self._pending_signals:
            return self._pending_signals.pop(0)

        symbol = getattr(event, "symbol", "") or ""
        if not symbol or symbol.startswith("limitless_sniper_"):
            return None
        if symbol.startswith("limitless_crypto_"):
            slug = symbol[len("limitless_crypto_"):]
        elif symbol.startswith("oracle_"):
            slug = symbol[len("oracle_"):]
        else:
            slug = symbol

        # STRICT FILTER: Permitir EXCLUSIVAMENTE contratos intradía de 15 minutos y 1 hora.
        # Prohibir mercados ultra-rápidos (5m), diarios (daily/24h) y semanales (weekly).
        slug_lower = slug.lower()
        if (
            "-5-min-" in slug_lower or "-5min-" in slug_lower or
            "-weekly-" in slug_lower or "-weekly" in slug_lower or
            "-daily-" in slug_lower or "-daily" in slug_lower
        ):
            self._diag["non_intraday_filtered"] = self._diag.get("non_intraday_filtered", 0) + 1
            return None

        is_intraday = any(x in slug_lower for x in ["-15-min-", "-15min-", "-hourly-", "-hourly", "-1-hour-", "-1h-"])
        if not is_intraday:
            self._diag["non_intraday_filtered"] = self._diag.get("non_intraday_filtered", 0) + 1
            return None

        # FILTRO DE ACTIVOS: Por defecto permite TODOS los criptoactivos ("ALL").
        # Si el usuario configura MAKER_ALLOWED_ASSETS en .env, restringe a esa lista.
        allowed_assets_raw = os.getenv("MAKER_ALLOWED_ASSETS", "ALL").strip()
        if allowed_assets_raw.upper() != "ALL":
            allowed_assets = [
                a.strip().lower() for a in allowed_assets_raw.split(",") if a.strip()
            ]
            is_allowed = any(
                slug.lower().startswith(f"{asset}-") or f"-{asset}-" in slug.lower()
                for asset in allowed_assets
            )
            if not is_allowed:
                self._diag["asset_filtered"] = self._diag.get("asset_filtered", 0) + 1
                return None

        # FILTRO DE EXPIRACION MINIMA POR TEMPORALIDAD:
        # En 15m: minimo 120s
        # En otros (1h, daily, etc.): minimo 180s
        from src.feeders.resolution_sniper_feeder import ResolutionSniperFeeder
        exp_ts = getattr(event, "expiration_timestamp", None)
        if not exp_ts:
            exp_ts = ResolutionSniperFeeder._parse_expiration(slug)
        now_ts = time.time()
        if exp_ts:
            seconds_left = exp_ts - now_ts
            if "-15-min-" in slug.lower() or "-15min-" in slug.lower():
                min_sec = float(os.getenv("MAKER_MIN_SECONDS_TO_EXPIRATION_15M", "120.0"))
            else:
                min_sec = float(os.getenv("MAKER_MIN_SECONDS_TO_EXPIRATION", "180.0"))
            if seconds_left < min_sec:
                self._diag["near_expiration_filtered"] = self._diag.get("near_expiration_filtered", 0) + 1
                return None

        # BLOQUEO DE EXCLUSIÓN MUTUA DE MERCADO Y CONTROL DE POSTURA ÚNICA:
        # 1. Si ya hay órdenes en otro mercado, NUNCA abrir un mercado nuevo.
        # 2. Si ya hay un par (YES y NO) descansando en este mercado, NUNCA enviar órdenes adicionales (anti-spamming).
        from src.engine.maker_taker_coordinator import maker_taker_coordinator
        active_orders = maker_taker_coordinator.get_active_orders(self.worker_id)
        if active_orders:
            active_slugs = {o.market_slug for o in active_orders}
            if slug not in active_slugs:
                self._diag["other_market_active"] = self._diag.get("other_market_active", 0) + 1
                return None

            resting_in_market = [o for o in active_orders if o.market_slug == slug and o.status == "RESTING"]
            if len(resting_in_market) >= 2:
                self._diag["pair_already_resting"] = self._diag.get("pair_already_resting", 0) + 1
                return None

        # Si hay posiciones abiertas en base de datos sin resolver en otro mercado, tampoco entrar a un mercado nuevo
        if self.db and hasattr(self.db, "get_open_positions"):
            open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
            if open_pos:
                open_slugs = {
                    p.get("symbol", "").rsplit("_", 1)[0].replace("limitless_crypto_", "").replace("oracle_", "")
                    for p in open_pos if p.get("symbol")
                }
                if open_slugs and not any(slug in s or s in slug for s in open_slugs):
                    self._diag["db_market_active"] = self._diag.get("db_market_active", 0) + 1
                    return None

        self._diag["markets_seen"] += 1
        now_diag = time.time()
        if not hasattr(self, "_last_diag_print") or (now_diag - self._last_diag_print > 60):
            self._last_diag_print = now_diag
            print(f"[{self.worker_id} Maker Diag] {self._diag}")

        # Extraer book real (el feeder ya trae bid/ask del orderbook ejecutable)
        yes_bid = float(getattr(event, "bid", 0.0) or 0.0)
        yes_ask = float(getattr(event, "ask", 0.0) or 0.0)
        if yes_bid <= 0 or yes_ask <= 0 or yes_ask <= yes_bid:
            self._diag["no_book"] += 1
            return None

        # MODELO AVELLANEDA-STOIKOV ADAPTADO A CONTRATOS BINARIOS (poly-maker):
        bid_size = float(getattr(event, "bid_size", 0.0) or 0.0)
        ask_size = float(getattr(event, "ask_size", 0.0) or 0.0)

        # 1. Fair Value (Microprice ponderado por profundidad del libro, con fallback a midpoint)
        if (bid_size + ask_size) > 0:
            fair_value = (yes_bid * ask_size + yes_ask * bid_size) / (bid_size + ask_size)
        else:
            fair_value = (yes_bid + yes_ask) / 2.0

        # SKEW FILTER: Solo mercados con probabilidad disputada (flujo bidireccional saludable)
        # Excluir mercados donde un resultado ya esta prácticamente decidido (< 0.20 o > 0.80)
        # para evitar asimetría tóxica (riesgo extremo a cambio de centavos sin contraparte en la otra pata).
        if fair_value < 0.20 or fair_value > 0.80:
            self._diag["skew_filtered"] = self._diag.get("skew_filtered", 0) + 1
            return None

        # 2. Inventario neto q = YES - NO
        q = self.get_net_inventory(slug)

        # 3. Precio de reserva r(q) = FV - gamma * q
        # Si q > 0 (exceso de YES), r baja -> bajamos bid YES y subimos bid NO (atrae vendedores de NO)
        # Si q < 0 (exceso de NO), r sube -> subimos bid YES y bajamos bid NO (atrae vendedores de YES)
        r = fair_value - (self.inventory_gamma * q)
        r = max(0.01, min(0.99, r))

        # 4. Half-spread delta: objetivo competitivo según min_edge_pct (1.5% - 2.0% total edge)
        half_spread = max(self.min_edge_pct / 2.0, 0.0075)

        # 5. Cotizaciones de compra pasiva (Bids Post-Only estrictamente < Ask contrario):
        # Cotizamos usando precio de reserva r (Avellaneda-Stoikov) para posicionarnos
        # como Mejor Postor (Top Bid) dentro del spread, asegurando prioridad en la cola.
        # Buffer de seguridad de 2 ticks (0.002) por debajo del ask para garantizar que post_only=True
        # NUNCA cruce el book ni sea rechazado con HTTP 400 por movimiento del mercado entre patas.
        cost_yes = round(max(0.001, min(r - half_spread, yes_ask - 0.002)), 3)
        no_ask_ref = round(1.0 - yes_bid, 4)
        cost_no = round(max(0.001, min((1.0 - r) - half_spread, no_ask_ref - 0.002)), 3)

        # Si el bid natural existente está por encima y el par sigue siendo viable, unirse al mejor bid
        if cost_yes < yes_bid and (yes_bid + (1.0 - yes_ask)) <= (1.0 - self.min_edge_pct):
            cost_yes = round(min(yes_bid, yes_ask - 0.002), 3)
        if cost_no < (1.0 - yes_ask) and (yes_bid + (1.0 - yes_ask)) <= (1.0 - self.min_edge_pct):
            cost_no = round(min(1.0 - yes_ask, no_ask_ref - 0.002), 3)

        # Garantizar que el costo total de las 2 patas respete estrictamente el margen minimo (evitar desborde por redondeo)
        max_allowed_cost = round(1.0 - self.min_edge_pct, 3)
        if round(cost_yes + cost_no, 3) > max_allowed_cost:
            cost_no = round(max(0.001, max_allowed_cost - cost_yes), 3)

        if cost_no <= 0 or cost_yes <= 0:
            self._diag["no_book"] += 1
            return None

        # BOUNDS: Excluir posturas con precios extremos en cualquiera de las patas (ej. YES@0.97 / NO@0.01)
        if cost_yes < 0.15 or cost_yes > 0.85 or cost_no < 0.15 or cost_no > 0.85:
            self._diag["skew_filtered"] = self._diag.get("skew_filtered", 0) + 1
            return None

        total_maker_cost = round(cost_yes + cost_no, 4)
        maker_edge = round(1.0 - total_maker_cost, 4)
        if maker_edge < 0:
            return None

        # Regime Machine: Capping de Inventario (REDUCE_ONLY)
        quote_yes = True
        quote_no = True
        if q >= self.inventory_soft_cap:
            quote_yes = False  # Exceso de YES: no cotizar YES, solo completar con NO
        elif q <= -self.inventory_soft_cap:
            quote_no = False   # Exceso de NO: no cotizar NO, solo completar con YES

        # Filtro de mercado "vivo": el volumen real transado es la única prueba
        # de que las 2 patas se pueden llenar. Un book con millones de shares
        # pero volumen ~0 es postura lejana que jamás se cruza.
        market_volume = float(getattr(event, "market_volume", 0.0) or 0.0)
        if market_volume < self.min_market_volume_usd:
            self._diag["liquidity_filtered"] += 1
            return None

        # Liquidez: las 2 patas deben tener tamaño real en el book
        # bid_size/ask_size vienen en shares; convertir a USD para comparar con el presupuesto
        bid_size = float(getattr(event, "bid_size", 0.0) or 0.0)
        ask_size = float(getattr(event, "ask_size", 0.0) or 0.0)
        min_usd_liquidity = self.position_size_usd * 2.0

        now = time.time()
        last = self._last_signal_time.get(slug, 0.0)
        if now - last < self.cooldown_seconds:
            self._diag["cooldown"] += 1
            return None

        # Validar edge maker (spread) contra umbral mínimo Y MÁXIMO viable (ej. 1.5% a 7.5%)
        # Spreads > 7.5% corresponden a libros desiertos/fantasmas donde nadie toma la contraparte.
        if maker_edge < (self.min_edge_pct - 0.0005) or maker_edge > self.max_edge_pct:
            self._diag["edge_filtered"] += 1
            return None

        # ADVERSE SELECTION PROTECTION: Si el spot líder (BTC/ETH/SOL/BNB/XRP/DOGE en Binance)
        # se movió > 10 bps en los últimos 500ms, NO cotizar pasivamente para
        # evitar toxic fills (ser tomado por arbitrajistas más rápidos).
        if now < getattr(self, "_pause_until", 0.0):
            return None

        target_asset = None
        for sym in ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE"]:
            if sym.lower() in slug.lower():
                target_asset = sym
                break

        if target_asset:
            from src.strategy.lead_lag_arbitrage import BinanceTracker
            is_jump, jump_bps = BinanceTracker.detect_jump(target_asset, window_seconds=0.5, threshold_bps=10.0)
            if is_jump:
                self._diag["adverse_selection"] = self._diag.get("adverse_selection", 0) + 1
                self._pause_until = now + 15.0  # Pausar cotizaciones maker 15s tras salto tóxico
                return None

        # Liquidez real en ambas patas (shares -> USD)
        yes_depth = round(bid_size * cost_yes, 2)   # USD de profundidad en el lado YES
        no_depth = round(ask_size * cost_no, 2)     # USD de profundidad en el lado NO
        if yes_depth < min_usd_liquidity or no_depth < min_usd_liquidity:
            self._diag["liquidity_filtered"] += 1
            return None

        # VALIDACIÓN DE FRICCIÓN MAKER (0% fees, gas mínimo)
        from src.engine.friction_guard import friction_guard
        is_profitable, net_edge, _reason, _details = friction_guard.validate_arbitrage_profitability(
            "limitless", "limitless", maker_edge, self.position_size_usd, execution_role="maker"
        )
        if not is_profitable:
            self._diag["edge_filtered"] += 1
            return None

        self._diag["opportunities"] += 1
        self._last_signal_time[slug] = now

        title = getattr(event, "chart_price", None) or slug
        gross_profit = maker_edge
        event_id = f"limitless_crypto_{slug}"

        # ---- OBSERVACIÓN (sin capital) ----
        if self.observation_only:
            try:
                if self.db and hasattr(self.db, "record_opportunity"):
                    self.db.record_opportunity({
                        "worker_id": self.worker_id,
                        "platform_a": "limitless",
                        "platform_b": "limitless",
                        "event_id": event_id,
                        "event_title": f"Crypto Maker 2-Leg: {slug[:40]}",
                        "gross_edge_pct": gross_profit * 100,
                        "net_edge_pct": net_edge * 100,
                        "platform_a_yes_ask": cost_yes,
                        "platform_b_no_ask": cost_no,
                        "platform_a_depth": yes_depth,
                        "platform_b_depth": no_depth,
                        "liquidity_verified": True,
                        "viable": True,
                        "entry_price": total_maker_cost,
                        "expected_profit": gross_profit * self.position_size_usd,
                        "category": "crypto",
                        "direction": "MAKER_2LEG_1XN",
                        "outcomes_count": 2,
                        "market_slug": slug,
                    })
                if self.db:
                    self.db.log(
                        "INFO",
                        f"[Two-Sided AS Maker OBS] {slug[:40]} | YES@bid={cost_yes:.4f} NO@bid={cost_no:.4f} "
                        f"Cost={total_maker_cost:.4f} | FV={fair_value:.3f} r={r:.3f} q={q:.1f} | "
                        f"Edge(spread)={maker_edge:.2%} | Net={net_edge:.2%}",
                        self.worker_id,
                    )
                try:
                    from src.telegram_bot import telegram_bot
                    legs_detail = (
                        f"• YES @ {cost_yes:.4f} (prof: ${yes_depth:.2f})\n"
                        f"• NO @ {cost_no:.4f} (prof: ${no_depth:.2f})\n"
                        f"• FV: {fair_value:.3f} | r(q): {r:.3f} (q={q:.1f})\n"
                        f"• Costo total par: ${total_maker_cost:.4f}"
                    )
                    telegram_bot.send_opportunity(
                        event=f"Crypto Maker 2-Leg: {slug[:40]}",
                        edge=net_edge * 100,
                        platform_a="Limitless",
                        platform_b="Limitless",
                        event_id=event_id,
                        category="crypto",
                        worker_id=self.worker_id,
                        legs_detail=legs_detail,
                    )
                except Exception as tg_err:
                    if self.db:
                        self.db.log("WARNING", f"[Maker 2-Leg] error enviando alerta Telegram: {tg_err}", self.worker_id)
            except Exception as e:
                if self.db:
                    self.db.log("WARNING", f"[Maker 2-Leg] error registrando oportunidad: {e}", self.worker_id)
            return None

        # ---- EJECUCIÓN REAL: 2 patas GTC maker (post-only, 0% fees) ----
        # CONTROL ESTRICTO DE LEGGING RISK Y EXPOSICIÓN DIRECCIONAL:
        # 1. Máximo 1 orden resting activa por worker (nunca dispersar capital en múltiples frentes).
        # 2. Máximo 2 posiciones abiertas en DB para este worker (1 par en curso).
        try:
            from src.engine.maker_taker_coordinator import maker_taker_coordinator
            active_maker_orders = maker_taker_coordinator.get_active_orders(self.worker_id)
            if active_maker_orders:
                return None

            if self.db and hasattr(self.db, "get_open_positions"):
                open_pos = self.db.get_open_positions(worker_id=self.worker_id) or []
                if len(open_pos) >= 2:
                    return None
        except Exception as e_risk:
            if self.db:
                self.db.log("WARNING", f"[RiskLimit] Error verificando exposición: {e_risk}", self.worker_id)

        self.total_pairs_sent += 1
        self._last_signal_time[slug] = now

        # Dimensionamiento dinámico por edge, profundidad de libro y equity del worker
        leg_size_usd = self._compute_dynamic_leg_size_usd(net_edge, yes_depth, no_depth)
        usd_leg_yes = leg_size_usd
        usd_leg_no = leg_size_usd

        if self.sequential_mode:
            # MODO SECUENCIAL MAKER-TAKER (Legacy fallback):
            pick_yes = abs(cost_yes - 0.50) <= abs(cost_no - 0.50)
            chosen_leg = "YES" if pick_yes else "NO"
            chosen_cost = cost_yes if pick_yes else cost_no
            chosen_usd = usd_leg_yes if pick_yes else usd_leg_no
            hedge_leg = "NO" if pick_yes else "YES"

            reason = (
                f"Sequential Maker-Taker [1/2]: BUY {chosen_leg} GTC @{chosen_cost:.4f} | "
                f"Hedging con {hedge_leg} FOK al confirmar fill | Par total cost: {total_maker_cost:.4f}"
            )

            self.successful_pairs += 1
            if self.db:
                self.db.log(
                    "INFO",
                    f"🎯 [Sequential Maker-Taker] Colocando Pata 1: {chosen_leg} @ {chosen_cost:.4f} (prof=${yes_depth if pick_yes else no_depth:.2f}). "
                    f"Pata 2 ({hedge_leg}) se ejecutará FOK Taker al confirmar fill.",
                    self.worker_id,
                )

            return SignalEvent(
                symbol=f"{event_id}_{chosen_leg}",
                side="BUY",
                price=chosen_cost,
                reason=reason,
                position_size_usd=chosen_usd,
                position_id=None,
                order_type="GTC",
            )

        # MODO BILATERAL AVELLANEDA-STOIKOV (poly-maker):
        if not quote_yes and not quote_no:
            return None

        if quote_yes and quote_no:
            reason_yes = (
                f"Two-Sided AS Maker [1/2]: BUY YES GTC @{cost_yes:.4f} (FV={fair_value:.3f}, r={r:.3f}, q={q:.1f}) | "
                f"Cost total par: {total_maker_cost:.4f} | Edge(spread): {maker_edge:.2%}"
            )
            reason_no = (
                f"Two-Sided AS Maker [2/2]: BUY NO GTC @{cost_no:.4f} (FV={fair_value:.3f}, r={r:.3f}, q={q:.1f}) | "
                f"Cost total par: {total_maker_cost:.4f} | Edge(spread): {maker_edge:.2%}"
            )

            leg2_signal = SignalEvent(
                symbol=f"{event_id}_NO",
                side="BUY",
                price=cost_no,
                reason=reason_no,
                position_size_usd=usd_leg_no,
                position_id=None,
                order_type="GTC",
            )
            leg2_signal.expiration_timestamp = exp_ts
            self._pending_signals.append(leg2_signal)
            self._active_pairs[slug] = {"filled": [], "cost": total_maker_cost}

            self.successful_pairs += 1
            if self.db:
                self.db.log(
                    "INFO",
                    f"💎 [Two-Sided AS Maker] Quotes colocados | YES@bid {cost_yes:.4f} + NO@bid {cost_no:.4f} = {total_maker_cost:.4f} | "
                    f"FV={fair_value:.3f} r={r:.3f} q={q:.1f} | Edge(spread) {maker_edge:.2%} | Pairs: {self.successful_pairs}/{self.total_pairs_sent}",
                    self.worker_id,
                )

            leg1_signal = SignalEvent(
                symbol=f"{event_id}_YES",
                side="BUY",
                price=cost_yes,
                reason=reason_yes,
                position_size_usd=usd_leg_yes,
                position_id=None,
                order_type="GTC",
            )
            leg1_signal.expiration_timestamp = exp_ts
            return leg1_signal
        elif quote_yes and not quote_no:
            # REDUCE_ONLY: Solo cotizar YES para balancear q < -soft_cap
            reason_yes = f"Two-Sided AS Maker [REDUCE_ONLY]: BUY YES GTC @{cost_yes:.4f} para rebalancear q={q:.1f}"
            return SignalEvent(
                symbol=f"{event_id}_YES",
                side="BUY",
                price=cost_yes,
                reason=reason_yes,
                position_size_usd=usd_leg_yes,
                position_id=None,
                order_type="GTC",
            )
        elif quote_no and not quote_yes:
            # REDUCE_ONLY: Solo cotizar NO para balancear q > soft_cap
            reason_no = f"Two-Sided AS Maker [REDUCE_ONLY]: BUY NO GTC @{cost_no:.4f} para rebalancear q={q:.1f}"
            return SignalEvent(
                symbol=f"{event_id}_NO",
                side="BUY",
                price=cost_no,
                reason=reason_no,
                position_size_usd=usd_leg_no,
                position_id=None,
                order_type="GTC",
            )
