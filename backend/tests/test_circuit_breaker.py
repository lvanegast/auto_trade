"""
Prueba unitaria para el fusible financiero CircuitBreaker.
"""

import pytest
from src.engine.circuit_breaker import CircuitBreaker, circuit_breaker


def test_circuit_breaker_normal_operation():
    """Valida la operación normal del portafolio cuando la pérdida está dentro de límites."""
    cb = CircuitBreaker(max_daily_loss_pct=0.03)  # Límite de 3.0%
    cb.reset_circuit()
    
    # Capital inicial $1000, capital actual $980 (pérdida de -2.0%) -> DEBE SEGUIR OPERANDO
    is_safe, reason = cb.check_portfolio_safety(initial_capital=1000.0, current_total_equity=980.0)
    assert is_safe is True
    assert cb.is_tripped is False
    assert "Portafolio Seguro" in reason


def test_circuit_breaker_tripped_on_excessive_loss():
    """Valida el disparo instantáneo del fusible cuando la pérdida excede el 3.0%."""
    cb = CircuitBreaker(max_daily_loss_pct=0.03)
    cb.reset_circuit()

    # Capital inicial $1000, capital actual $950 (pérdida de -5.0%) -> DEBE DETENER TODO
    is_safe, reason = cb.check_portfolio_safety(initial_capital=1000.0, current_total_equity=950.0)
    assert is_safe is False
    assert cb.is_tripped is True
    assert "Pérdida diaria acumulada" in reason or "CIRCUIT BREAKER" in reason

    # Verificación de que bloquea evaluaciones subsiguientes mientras siga activado
    is_safe_2, _ = cb.check_portfolio_safety(initial_capital=1000.0, current_total_equity=990.0)
    assert is_safe_2 is False


def test_circuit_breaker_consecutive_errors_and_telegram():
    """Valida el disparo por errores consecutivos y reseteo tras éxito."""
    from unittest.mock import MagicMock, patch

    cb = CircuitBreaker(max_daily_loss_pct=0.03, max_consecutive_errors=3)
    cb.reset_circuit()

    mock_tg = MagicMock()
    mock_tg.enabled = True

    with patch("src.telegram_bot.telegram_bot", mock_tg):
        assert cb.record_execution_error("HTTP 502 Bad Gateway") is False
        assert cb.record_execution_error("Timeout") is False
        cb.record_execution_success()
        assert cb.consecutive_errors == 0

        assert cb.record_execution_error("RPC error 1") is False
        assert cb.record_execution_error("RPC error 2") is False
        assert cb.record_execution_error("RPC error 3") is True
        assert cb.is_tripped is True
        assert "3 errores consecutivos" in cb.tripped_reason
        mock_tg.send_alert.assert_called_once()


if __name__ == "__main__":
    test_circuit_breaker_normal_operation()
    test_circuit_breaker_tripped_on_excessive_loss()
    test_circuit_breaker_consecutive_errors_and_telegram()
    print("test_circuit_breaker: ALL 3 TESTS PASSED")
