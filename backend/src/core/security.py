"""
SecurityGuard — Global risk management for the trading bot.
"""

import os
import time
import datetime
import logging
import asyncio
from typing import Optional

logger = logging.getLogger("security")


class SecurityGuard:
    def __init__(self, db=None):
        self.db = db

        # --- Config from env ---
        self.max_daily_loss_usd = float(os.getenv("MAX_DAILY_LOSS_USD", "50.0"))
        self.max_drawdown_pct = float(os.getenv("MAX_DRAWDOWN_PCT", "0.05"))
        self.max_concurrent_positions = int(os.getenv("MAX_CONCURRENT_POSITIONS", "2"))
        self.max_trades_per_minute = int(os.getenv("MAX_TRADES_PER_MINUTE", "20"))
        self.cooldown_after_loss_seconds = float(
            os.getenv("COOLDOWN_AFTER_LOSS_SECONDS", "30")
        )
        self.max_order_size_usd = float(os.getenv("MAX_ORDER_SIZE_USD", "500"))

        # --- Backtesting mode ---
        self._backtesting = False

        # --- State ---
        self._kill_switch = False
        self._kill_reason = ""
        self._paused_workers: set = set()
        self._trade_timestamps: list = []  # timestamps of recent trades
        self._peak_equity = 0.0
        self._daily_pnl: dict[str, float] = {}
        self._daily_reset_date: str = ""
        self._consecutive_losses: dict[str, int] = {}
        self._last_loss_time: dict[str, float] = {}
        self._halted = False
        self._halt_reason = ""
        self._worker_peak_equity: dict[str, float] = {}
        self._cancel_all_hooks: list = []

        if self.db:
            self._load_state_from_db()

    def register_cancel_all_hook(self, callback):
        """Registra un callback para cancelar órdenes vivas en el exchange ante un halt."""
        self._cancel_all_hooks.append(callback)

    def _persist_state(self, worker_id: Optional[str] = None):
        """Persiste el estado de riesgo en DB (bot_state) para sobrevivir reinicios."""
        if not self.db or not hasattr(self.db, "set_state"):
            return
        try:
            today = datetime.date.today().isoformat()
            self.db.set_state("SEC_DAILY_RESET_DATE", today)
            if worker_id:
                self.db.set_state(f"SEC_DAILY_PNL_{worker_id}", str(self._daily_pnl.get(worker_id, 0.0)))
                self.db.set_state(f"SEC_PEAK_EQUITY_{worker_id}", str(self._worker_peak_equity.get(worker_id, 0.0)))
            else:
                for wid, pnl in self._daily_pnl.items():
                    self.db.set_state(f"SEC_DAILY_PNL_{wid}", str(pnl))
                for wid, peak in self._worker_peak_equity.items():
                    self.db.set_state(f"SEC_PEAK_EQUITY_{wid}", str(peak))
            if self._halted:
                self.db.set_state("SEC_HALTED", "true")
                self.db.set_state("SEC_HALT_REASON", self._halt_reason)
            else:
                self.db.set_state("SEC_HALTED", "false")
        except Exception as e:
            logger.error(f"[SecurityGuard] Error persistiendo estado de riesgo en DB: {e}")

    def _load_state_from_db(self):
        """Restaura el estado de riesgo acumulado desde DB (bot_state) tras un reinicio."""
        if not self.db or not hasattr(self.db, "get_state"):
            return
        try:
            today = datetime.date.today().isoformat()
            saved_date = self.db.get_state("SEC_DAILY_RESET_DATE", "")
            if saved_date == today:
                self._daily_reset_date = today
                # Cargar PnL y picos de workers dinámicamente
                if hasattr(self.db, "get_states_by_prefix"):
                    pnl_states = self.db.get_states_by_prefix("SEC_DAILY_PNL_")
                    for k, v in pnl_states.items():
                        wid = k.replace("SEC_DAILY_PNL_", "")
                        try:
                            self._daily_pnl[wid] = float(v)
                        except (ValueError, TypeError):
                            pass
                    peak_states = self.db.get_states_by_prefix("SEC_PEAK_EQUITY_")
                    for k, v in peak_states.items():
                        wid = k.replace("SEC_PEAK_EQUITY_", "")
                        try:
                            self._worker_peak_equity[wid] = float(v)
                        except (ValueError, TypeError):
                            pass
                else:
                    for w_num in range(1, 10):
                        wid = f"worker_{w_num}"
                        saved_pnl = self.db.get_state(f"SEC_DAILY_PNL_{wid}")
                        if saved_pnl:
                            try:
                                self._daily_pnl[wid] = float(saved_pnl)
                            except ValueError:
                                pass
                        saved_peak = self.db.get_state(f"SEC_PEAK_EQUITY_{wid}")
                        if saved_peak:
                            try:
                                self._worker_peak_equity[wid] = float(saved_peak)
                            except ValueError:
                                pass
            else:
                # Nuevo día: resetear
                self._daily_reset_date = today
                self._daily_pnl = {}
                self._persist_state()

            is_halted = self.db.get_state("SEC_HALTED", "false")
            if is_halted.lower() in ("true", "1", "yes"):
                self._halted = True
                self._halt_reason = self.db.get_state("SEC_HALT_REASON", "Trading previamente detenido por límite de riesgo")
        except Exception as e:
            logger.error(f"[SecurityGuard] Error cargando estado de riesgo desde DB: {e}")

    def set_db(self, db):
        """Set database manager instance."""
        self.db = db
        self._load_state_from_db()

    def can_trade(
        self,
        worker_id: str,
        is_hedge: bool = False,
        market_slug: Optional[str] = None,
    ) -> tuple[bool, str]:
        if self._backtesting:
            return True, "OK"

        # REGLA CRÍTICA DE ARBITRAJE PURO:
        # Una orden de cobertura (hedge) o de cierre (scratch) REDUCE el riesgo y completa la neutralidad delta.
        # NUNCA debe ser bloqueada por límites de posición, cooldowns o trades/minuto.
        if is_hedge:
            return True, "OK_HEDGE"

        if self.db and hasattr(self.db, "get_state"):
            try:
                db_loss = self.db.get_state("MAX_DAILY_LOSS_USD")
                if db_loss:
                    self.max_daily_loss_usd = float(db_loss)
                db_dd = self.db.get_state("MAX_DRAWDOWN_PCT")
                if db_dd:
                    self.max_drawdown_pct = float(db_dd)
                db_pos = self.db.get_state("MAX_CONCURRENT_POSITIONS")
                if db_pos:
                    self.max_concurrent_positions = int(db_pos)
            except Exception:
                pass

        if self._kill_switch:
            return False, f"KILL SWITCH activo: {self._kill_reason}"

        if self._halted:
            return False, f"Trading detenido: {self._halt_reason}"

        if worker_id in self._paused_workers:
            return False, f"Worker {worker_id} pausado por pérdidas consecutivas o límite de riesgo excedido"

        # Verificación directa de límite diario por worker
        worker_daily = self._daily_pnl.get(worker_id, 0.0)
        if worker_daily < -self.max_daily_loss_usd:
            return False, f"Worker {worker_id} excedió límite diario de pérdidas (${worker_daily:.2f} < -${self.max_daily_loss_usd:.2f})"

        # Verificación de drawdown del worker
        worker_peak = self._worker_peak_equity.get(worker_id, 0.0)
        if worker_peak > 0 and self.db and hasattr(self.db, "get_total_equity_usd"):
            curr_eq = self.db.get_total_equity_usd(worker_id=worker_id)
            if curr_eq > 0:
                dd = (worker_peak - curr_eq) / worker_peak
                if dd >= self.max_drawdown_pct:
                    self._paused_workers.add(worker_id)
                    return False, f"Worker {worker_id} drawdown {dd:.2%} excede límite ({self.max_drawdown_pct:.2%})"

        last_loss = self._last_loss_time.get(worker_id, 0)
        if time.monotonic() - last_loss < self.cooldown_after_loss_seconds:
            remaining = self.cooldown_after_loss_seconds - (
                time.monotonic() - last_loss
            )
            return False, f"Cooldown post-pérdida: {remaining:.0f}s restantes"

        now = time.time()
        self._trade_timestamps = [t for t in self._trade_timestamps if now - t < 60]
        if len(self._trade_timestamps) >= self.max_trades_per_minute:
            return (
                False,
                f"Límite de trades/minuto alcanzado ({self.max_trades_per_minute})",
            )

        if self.db:
            open_positions = self.db.get_open_positions(worker_id=worker_id) or []
            # Agrupar por mercado único para no penalizar que un arbitraje 1xN tenga múltiples patas
            open_market_slugs = set()
            for pos in open_positions:
                sym = pos.get("symbol", "")
                base_sym = sym.rsplit("_", 1)[0] if ("_YES" in sym or "_NO" in sym) else sym
                open_market_slugs.add(base_sym)

            # Si la orden entrante es una pata del mismo mercado ya abierto, permitir completar la canasta
            if market_slug and any(market_slug in s for s in open_market_slugs):
                return True, "OK_SAME_MARKET"

            if len(open_market_slugs) >= self.max_concurrent_positions:
                return (
                    False,
                    f"Máximo de mercados simultáneos alcanzado para {worker_id}: {len(open_market_slugs)}/{self.max_concurrent_positions}",
                )

        return True, "OK"

    def record_trade(self):
        self._trade_timestamps.append(time.time())

    def record_pnl(self, worker_id: str, pnl: float):
        self._ensure_daily_reset()
        self._daily_pnl[worker_id] = self._daily_pnl.get(worker_id, 0.0) + pnl

        if self._backtesting:
            return

        if pnl < 0:
            self._consecutive_losses[worker_id] = (
                self._consecutive_losses.get(worker_id, 0) + 1
            )
            self._last_loss_time[worker_id] = time.monotonic()

            if self._consecutive_losses[worker_id] >= 3:
                self._paused_workers.add(worker_id)
                logger.warning(
                    f"[SecurityGuard] Worker {worker_id} PAUSADO: {self._consecutive_losses[worker_id]} pérdidas consecutivas"
                )
                if self.db:
                    self.db.log(
                        "WARNING",
                        f"[SecurityGuard] Worker {worker_id} pausado: {self._consecutive_losses[worker_id]} pérdidas consecutivas",
                        worker_id,
                    )
        else:
            self._consecutive_losses[worker_id] = 0

        # Chequeo por worker individual
        worker_daily = self._daily_pnl.get(worker_id, 0.0)
        self._persist_state(worker_id)
        if worker_daily < -self.max_daily_loss_usd:
            self._paused_workers.add(worker_id)
            self._halt_all(
                f"Worker {worker_id} alcanzó límite diario de pérdidas: ${worker_daily:.2f} (límite: -${self.max_daily_loss_usd:.2f})"
            )

        # Chequeo global
        total_daily = sum(self._daily_pnl.values())
        if total_daily < -self.max_daily_loss_usd:
            self._halt_all(
                f"Límite diario global de pérdidas alcanzado: ${total_daily:.2f} (límite: -${self.max_daily_loss_usd:.2f})"
            )

    def update_equity(self, total_equity: float):
        if self._backtesting:
            return
        if total_equity > self._peak_equity:
            self._peak_equity = total_equity

        if self._peak_equity > 0:
            drawdown = (self._peak_equity - total_equity) / self._peak_equity
            if drawdown >= self.max_drawdown_pct:
                self._halt_all(
                    f"Drawdown máximo global alcanzado: {drawdown:.2%} desde pico (${self._peak_equity:.2f} → ${total_equity:.2f})"
                )

    def check_worker_drawdown(self, worker_id: str, current_equity: float, peak_equity: float) -> bool:
        if self._backtesting:
            return True

        if current_equity > self._worker_peak_equity.get(worker_id, 0.0):
            self._worker_peak_equity[worker_id] = current_equity
            self._persist_state(worker_id)

        worker_peak = self._worker_peak_equity.get(worker_id, 0.0)
        if worker_peak > 0 and current_equity > 0:
            drawdown = (worker_peak - current_equity) / worker_peak
            if drawdown >= self.max_drawdown_pct:
                msg = f"Worker {worker_id} drawdown {drawdown:.2%} excede límite ({self.max_drawdown_pct:.2%}) desde pico (${worker_peak:.2f} → ${current_equity:.2f})"
                logger.error(f"[SecurityGuard] {msg}")
                self._paused_workers.add(worker_id)
                self._halt_all(msg)
                if self.db:
                    self.db.log(
                        "CRITICAL",
                        f"[SecurityGuard] {msg}",
                        worker_id,
                    )
                return False

        return True

    def check_order_size(self, worker_id: str, order_value_usd: float) -> tuple[bool, str]:
        if self._backtesting:
            return True, "OK"

        if order_value_usd > self.max_order_size_usd:
            msg = f"Orden de ${order_value_usd:.2f} excede MAX_ORDER_SIZE_USD (${self.max_order_size_usd:.2f})"
            logger.warning(f"[SecurityGuard] Worker {worker_id}: {msg}")
            if self.db:
                self.db.log("WARNING", f"[SecurityGuard] {msg}", worker_id)
            return False, msg

        return True, "OK"

    def trigger_kill_switch(self, reason: str = "Manual emergency stop"):
        self._kill_switch = True
        self._kill_reason = reason
        logger.critical(f"[SecurityGuard] KILL SWITCH ACTIVADO: {reason}")
        if self.db:
            self.db.log("CRITICAL", f"[SecurityGuard] KILL SWITCH: {reason}", "ALL")

    def release_kill_switch(self):
        self._kill_switch = False
        self._kill_reason = ""
        self._halted = False
        self._halt_reason = ""
        logger.info("[SecurityGuard] Kill switch liberado")
        if self.db:
            self.db.log("INFO", "[SecurityGuard] Kill switch liberado", "ALL")

    def unpause_worker(self, worker_id: str):
        self._paused_workers.discard(worker_id)
        self._consecutive_losses[worker_id] = 0
        logger.info(f"[SecurityGuard] Worker {worker_id} reanudado manualmente")

    def _halt_all(self, reason: str):
        if self._halted:
            return
        self._halted = True
        breakdown = ", ".join(
            f"{wid}: ${pnl:.2f}" for wid, pnl in sorted(self._daily_pnl.items())
        )
        full_reason = f"{reason} | P&L por worker: [{breakdown}]" if breakdown else reason
        self._halt_reason = full_reason
        logger.error(f"[SecurityGuard] TRADING DETENIDO: {full_reason}")
        if self.db:
            self.db.log("ERROR", f"[SecurityGuard] Trading detenido: {full_reason}", "ALL")
        self._persist_state()

        # Ejecutar hooks de cancelación masiva en exchanges para fail-closed
        for hook in list(self._cancel_all_hooks):
            try:
                res = hook(full_reason)
                if asyncio.iscoroutine(res):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(res)
                    except RuntimeError:
                        asyncio.run(res)
            except Exception as e_hook:
                logger.error(f"[SecurityGuard] Error ejecutando cancel_all hook: {e_hook}")

    def get_metrics(self) -> dict:
        self._ensure_daily_reset()
        return {
            "kill_switch": self._kill_switch,
            "kill_reason": self._kill_reason,
            "halted": self._halted,
            "halt_reason": self._halt_reason,
            "paused_workers": list(self._paused_workers),
            "daily_pnl": dict(self._daily_pnl),
            "total_daily_pnl": sum(self._daily_pnl.values()),
            "max_daily_loss_usd": self.max_daily_loss_usd,
            "peak_equity": self._peak_equity,
            "max_drawdown_pct": self.max_drawdown_pct,
            "trades_last_minute": len(
                [t for t in self._trade_timestamps if time.time() - t < 60]
            ),
            "max_trades_per_minute": self.max_trades_per_minute,
            "consecutive_losses": dict(self._consecutive_losses),
            "concurrent_positions": len(self.db.get_open_positions()) if self.db else 0,
            "concurrent_positions_per_worker": self._positions_per_active_worker(),
            "max_concurrent_positions": self.max_concurrent_positions,
        }

    def _positions_per_active_worker(self) -> dict:
        """
        Cuenta posiciones abiertas por worker a partir de los datos reales
        (una sola consulta), en vez de una lista fija de worker_ids que queda
        desactualizada cada vez que se agrega un worker nuevo.
        """
        if not self.db:
            return {}
        counts: dict[str, int] = {}
        for pos in self.db.get_open_positions():
            wid = pos.get("worker_id")
            if wid:
                counts[wid] = counts.get(wid, 0) + 1
        return counts

    def _ensure_daily_reset(self):
        today = datetime.date.today().isoformat()
        if self._daily_reset_date != today:
            if self._daily_pnl:
                logger.info(
                    f"[SecurityGuard] Daily reset: yesterday P&L = ${sum(self._daily_pnl.values()):.2f}"
                )
            self._daily_pnl = {}
            self._consecutive_losses = {}
            self._paused_workers = set()
            self._daily_reset_date = today


security_guard = SecurityGuard()
