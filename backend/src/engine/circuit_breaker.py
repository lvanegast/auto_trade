"""
CircuitBreaker — Fusible de Seguridad Financiera Global.

Monitorea las pérdidas diarias acumuladas en el portafolio de todos los workers.
Si la pérdida diaria alcanza o supera el umbral máximo permitido (MAX_DAILY_LOSS_PCT),
detiene inmediatamente la ejecución de todos los trabajadores y bloquea la emisión de nuevas órdenes.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Tuple

logger = logging.getLogger(__name__)


class CircuitBreaker:
    def __init__(self, max_daily_loss_pct: float = 0.03, max_consecutive_errors: int = None):
        # Límite máximo de pérdida diaria (por defecto 3.0%)
        self.max_daily_loss_pct = float(os.getenv("MAX_DAILY_LOSS_PCT", str(max_daily_loss_pct)))
        self.max_consecutive_errors = int(
            max_consecutive_errors if max_consecutive_errors is not None else os.getenv("MAX_CONSECUTIVE_EXEC_ERRORS", "5")
        )
        self.consecutive_errors = 0
        self.is_tripped = False
        self.tripped_reason = ""
        self.tripped_timestamp = None
        self.starting_capital_day = 0.0
        self._day_anchor = None  # date (UTC) en que se fijó starting_capital_day

    def _notify_telegram_trip(self, reason: str) -> None:
        try:
            from src.telegram_bot import telegram_bot
            if getattr(telegram_bot, "enabled", False):
                telegram_bot.send_alert(
                    "CIRCUIT_BREAKER",
                    f"🚨 <b>CIRCUIT BREAKER ACTIVADO</b>\n{reason}",
                    force=True,
                )
        except Exception as e:
            logger.warning(f"[CIRCUIT BREAKER] Error enviando alerta Telegram: {e}")

    def update_daily_baseline(self, current_total_equity: float) -> float:
        """
        Fija/reinicia el baseline de pérdida DIARIA. Debe llamarse antes de
        check_portfolio_safety en cada ciclo — reinicia automáticamente al
        cruzar medianoche UTC, en vez de fijar el baseline una sola vez para
        toda la vida del proceso.
        """
        today = datetime.now(timezone.utc).date()
        if self._day_anchor != today or self.starting_capital_day <= 0:
            self.starting_capital_day = current_total_equity
            self._day_anchor = today
            logger.info(f"[CIRCUIT BREAKER] Baseline diario reiniciado ({today}): ${current_total_equity:.2f}")
        return self.starting_capital_day

    def check_portfolio_safety(self, initial_capital: float, current_total_equity: float) -> Tuple[bool, str]:
        """
        Evalúa si la pérdida diaria acumulada ha superado el límite permitido.
        Retorna (safe_to_trade, reason).
        """
        if self.is_tripped:
            return False, f"CIRCUIT BREAKER ACTIVADO desde {self.tripped_timestamp}: {self.tripped_reason}"

        if initial_capital <= 0:
            return True, "Capital inicial no configurado"

        pnl_pct = (current_total_equity - initial_capital) / initial_capital

        # Verificar si la pérdida excede el límite (ej. -3.0%)
        if pnl_pct <= -self.max_daily_loss_pct:
            self.is_tripped = True
            self.tripped_reason = (
                f"Pérdida diaria acumulada ({pnl_pct:.2%}) superó el límite máximo de "
                f"-{self.max_daily_loss_pct:.2%}. Todos los workers detenidos automáticamente."
            )
            self.tripped_timestamp = datetime.now().isoformat()
            logger.critical(f"[CIRCUIT BREAKER] 🚨 FUSIBLE DISPARADO! {self.tripped_reason}")
            self._notify_telegram_trip(self.tripped_reason)
            return False, self.tripped_reason

        return True, f"Portafolio Seguro | PnL Diario: {pnl_pct:+.2%} (Límite: -{self.max_daily_loss_pct:.2%})"

    def record_execution_success(self) -> None:
        """Reinicia el contador de errores consecutivos tras una ejecución exitosa."""
        self.consecutive_errors = 0

    def record_execution_error(self, error_msg: str) -> bool:
        """
        Registra un fallo de ejecución (exchange/RPC/firma).
        Si alcanza max_consecutive_errors, dispara el fusible global y notifica por Telegram.
        Retorna True si el fusible se disparó.
        """
        self.consecutive_errors += 1
        if not self.is_tripped and self.consecutive_errors >= self.max_consecutive_errors:
            self.is_tripped = True
            self.tripped_reason = (
                f"{self.consecutive_errors} errores consecutivos de ejecución "
                f"(último: {str(error_msg)[:120]}). Trading detenido."
            )
            self.tripped_timestamp = datetime.now().isoformat()
            logger.critical(f"[CIRCUIT BREAKER] 🚨 ERROR-RATE TRIP! {self.tripped_reason}")
            self._notify_telegram_trip(self.tripped_reason)
            return True
        return False

    def reset_circuit(self):
        """Restablece manualmente el fusible de seguridad."""
        self.is_tripped = False
        self.tripped_reason = ""
        self.tripped_timestamp = None
        self.consecutive_errors = 0
        logger.info("[CIRCUIT BREAKER] 🟢 Fusible restablecido manualmente.")


circuit_breaker = CircuitBreaker()
