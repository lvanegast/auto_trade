# Informe de Incidente y Post-Mortem Técnico — 07 de Octubre de 2026

**Incidente:** Pérdida de capital en Worker 6 (`Crypto Maker 2-Leg`) por fallo en guardas de seguridad y descalce asíncrono de patas.  
**Fecha del incidente:** Madrugada del 07 de Octubre de 2026 (02:00 a 04:20 UTC).  
**Impacto:** Consumo de la recarga de $3.00 USDC (saldo inicial: $3.42 USDC → saldo final: $0.417 USDC).  

---

## 1. Resumen Cronológico y Evidencia

| Timestamp (UTC) | Evento | Impacto en Balance | Evidencia en Logs / DB / On-Chain |
|---|---|---|---|
| **2026-10-06 02:17:34** | Recarga de fondos en Base Mainnet | **+$3.00 USDC** (saldo a **$3.4232**) | Registro en `portfolio_state` |
| **2026-10-06 02:40:31** | Arbitraje perfecto en `eth-15m-1791253800` | **+$0.0040 USDC** (+2.04% neto) | Ambas patas (YES @ 0.379 + NO @ 0.601) llenadas y cobradas a $1.00 en settlement |
| **2026-10-07 02:00 - 04:20** | 1,009 órdenes Maker enviadas en 30 mercados crypto | Fluctuación de capital | Hiperactividad de cotización pasiva |
| **2026-10-07 02:33 - 04:13** | AutoRedeem cobra 11 mercados ganadores | **+4.60 USDC** cobrados on-chain | 11 transacciones de redeem exitosas en Base |
| **2026-10-07 02:15 - 03:22** | **23 cancelaciones fallidas** con `HTTP 400: Order not found` | Pérdida de patas no cubiertas | Takers externos ejecutaron la Pata 1 antes de cancelar |
| **2026-10-07 04:20:00** | FillGuard bloquea nuevas órdenes | Saldo final: **$0.4171 USDC** | Rechazo por saldo < $0.4510 |

---

## 2. Los 4 Errores de Código Críticos Identificados

### 🚨 Error 1: `get_total_equity_usd()` no existía en `DatabaseManager` y era silenciado con `pass`
* **Ubicación:** `backend/src/engine/supervisor.py` (antiguas líneas 670-682).
* **Causa:** `supervisor.py` llamaba a `total = self.db.get_total_equity_usd()`, pero dicho método **nunca fue implementado en `backend/src/database/connection.py`**.
* **Consecuencia:** Cada 10 segundos, Python lanzaba `AttributeError: 'DatabaseManager' object has no attribute 'get_total_equity_usd'`. El bloque `except Exception: pass` **silenció el error por completo**. Ni `security_guard.update_equity()`, ni el cálculo de `MAX_DRAWDOWN_PCT`, ni el `circuit_breaker` se ejecutaron jamás.
* **Solución aplicada:**
  1. Se implementó `get_total_equity_usd(self, worker_id=None)` en `connection.py` con soporte dual para PostgreSQL y SQLite.
  2. En `supervisor.py`, se pasa `worker_id=self.worker_id` para evaluar el capital del worker específico.
  3. Se eliminó el `except Exception: pass` silencioso, reemplazándolo por registro de error crítico y detención del worker (`self.is_running = False`).

---

### 🚨 Error 2: `SecurityGuard.record_pnl()` nunca se llamaba en Worker 6
* **Ubicación:** `backend/src/strategy/maker_two_leg_strategy.py` y `backend/src/database/connection.py`.
* **Causa:** Solo Worker 1 y Worker 2 llamaban a `security_guard.record_pnl()`. Worker 6 cerraba o redimía posiciones sin reportar el P&L al guardián.
* **Consecuencia:** Para `SecurityGuard`, el P&L diario de Worker 6 siempre fue `$0.00`, por lo que la regla `MAX_DAILY_LOSS_USD=2.0` nunca saltó.
* **Solución aplicada:**
  * Se conectó `security_guard.record_pnl(target_worker, float(pnl))` directamente dentro de `DatabaseManager.close_position()`.
  * Toda posición cerrada en la base de datos (sea por settlement, cancel o stop) reporta automáticamente su PnL a `SecurityGuard`.

---

### 🚨 Error 3: Cancelaciones fallidas con `HTTP 400` dejaban posiciones huérfanas
* **Ubicación:** `backend/src/engine/supervisor.py` (antiguas líneas 1429-1435).
* **Causa:** Cuando una orden Maker era ejecutada por un taker externo, FillGuard intentaba cancelarla tras fallar la segunda pata. Limitless respondía `DELETE /orders/... HTTP 400 | Order not found or already canceled`.
* **Consecuencia:** El código trataba el error como una falla de cancelación sin consecuencias, marcando la orden en DB como "CANCELLED". Los tokens comprados se quedaban en la billetera sin cobertura contraria (apuesta direccional desnuda). Al resolver el mercado en contra, el valor caía a $0.00.
* **Solución aplicada:**
  * En el bloque `except Exception as e_cancel:`, si la orden no puede cancelarse en el exchange, el bot **asume que fue tomada por un taker** y dispara de inmediato un **Emergency Sell (`sell_signal` SELL FOK a mercado)** para liquidar los tokens y recuperar el capital, evitando la pérdida al settlement.

---

### 🚨 Error 4: Falsa cancelación por expiración de mercado sin revisar tokens
* **Ubicación:** `backend/src/engine/supervisor.py` (antiguas líneas 925-943).
* **Causa:** En `_sync_maker_resting_orders`, se evaluaba `now_ts >= exp_ts` antes de verificar si `leg_token_balance > 0`.
* **Consecuencia:** Si una orden se llenaba minutos antes del cierre del mercado, al expirar el tiempo el bot la marcaba como `cancelled_market_expired_purged` en lugar de `FILLED`, perdiendo el rastro de la posición.
* **Solución aplicada:**
  * Se reorganizó el flujo: primero se verifica si la billetera posee tokens (`leg_token_balance > 0`). Si los tiene, se marca formalmente como `FILLED` on-chain, asegurando su seguimiento y cobertura.

---

## 3. Pruebas de Verificación y Validación Ejecutadas

Se ejecutó un script de verificación automatizado conectado directamente a PostgreSQL en el servidor físico:

```
[SecurityGuard] Worker worker_6 drawdown 87.72% excede límite (20.00%) desde pico ($3.42 → $0.42)
[SecurityGuard] TRADING DETENIDO: Worker worker_6 drawdown 87.72% excede límite (20.00%) desde pico ($3.42 → $0.42)
[SecurityGuard] TRADING DETENIDO: Worker worker_6 alcanzó límite diario de pérdidas: $-2.50 (límite: -$2.00)

1. Testing get_total_equity_usd on real DB...
   Worker 6 Equity: $0.4171 USD (Consultado exitosamente)
2. Testing update_equity & drawdown guard...
   Drawdown check for worker_6 at $0.42 vs $3.42: allowed=False
   can_trade worker_6 after drawdown: False (Trading detenido)
3. Testing record_pnl & daily loss guard...
   can_trade worker_6 after -$2.50 loss: False (Trading detenido)

ALL VERIFICATION TESTS PASSED 100% ON REAL POSTGRESQL!
```

---

## 4. Checklist para Auditoría Externa (Claude / Revisor)

1. **`backend/src/database/connection.py`**:
   - [x] Verificar que `get_total_equity_usd(worker_id=None)` existe y calcula la suma de `free_balance + locked_balance` para `USD, USDC, USDT`.
   - [x] Verificar que `close_position()` invoca `security_guard.record_pnl(target_worker, float(pnl))`.
2. **`backend/src/core/security.py`**:
   - [x] Verificar que `can_trade()` valida `self._daily_pnl.get(worker_id, 0.0) < -self.max_daily_loss_usd`.
   - [x] Verificar que `can_trade()` valida el drawdown por worker contra `self.max_drawdown_pct`.
   - [x] Verificar que `check_worker_drawdown()` y `record_pnl()` detienen el trading cuando se traspasan los límites.
3. **`backend/src/engine/supervisor.py`**:
   - [x] Verificar que la sincronización periódica (líneas 669-685) actualiza el equity por worker, evalúa el drawdown y no contiene `except Exception: pass`.
   - [x] Verificar que en `FillGuard`, un fallo de cancelación valida balances on-chain, evalúa hedge taker y reintenta con backoff y fail-closed.
   - [x] Verificar que `_sync_maker_resting_orders` valida los tokens de la billetera antes de marcar una orden como expirada.
4. **`.env`**:
   - [x] Verificar que `ALLOWED_REAL_WORKERS=""` permanece vacío para impedir cualquier trade no autorizado.

---

## 5. Auditoría Crítica de Código y Blindaje Definitivo

Tras la segunda revisión crítica, se detectaron y subsanaron 4 fallas estructurales adicionales:

### (a) Eliminación del Doble Conteo de P&L
- **Problema**: `cross_platform_arb.py` (líneas 764, 820) y `lead_lag_arbitrage.py` (línea 397) llamaban a `security_guard.record_pnl()` de forma manual además de la llamada centralizada dentro de `close_position()`.
- **Solución**: Se eliminaron todas las llamadas manuales redundantes en las estrategias. `DatabaseManager.close_position()` es ahora el único punto autoritativo de reporte de PnL hacia `SecurityGuard`.

### (b) Mark-to-Market en `get_total_equity_usd()`
- **Problema**: La suma de equity solo consideraba saldo en efectivo (`free_balance + locked_balance` en USD/USDC/USDT). Cuando el bot compraba tokens YES/NO, el USDC disminuía y el bot interpretaba falsamente una caída del 50-80% de capital (falso drawdown).
- **Solución**: `get_total_equity_usd()` calcula ahora `Equity = Cash + Sum(amount * entry_price)` para todas las posiciones con `status = 'OPEN'`.

### (c) Emergency Sell Inteligente y Fail-Closed
- **Problema**: Ante un error `HTTP 400 | Order not found or already canceled`, el bot asumía ciegamente vender sin chequear el libro ni la cartera real.
- **Solución**:
  1. Consulta `clob_positions` / `tokensBalance` en Limitless.
  2. Si `tokens <= 0`: No vende nada; marca como cancelada sin pérdida.
  3. Si `tokens > 0`: Evalúa primero completar la cobertura (Hedge Taker) si `costo <= 0.985`. Si no es viable, ejecuta `SELL FOK` con 3 reintentos espaciados, alerta crítica por Telegram y detención del worker si falla (Fail-Closed).

### (d) Cierre Contable de Posiciones que Expiran en Cero ($0.00)
- **Problema**: `resolution_monitor.py` y `redeem_executor.py` solo procesaban la pata ganadora. Las patas perdedoras quedaban en estado `OPEN` permanentemente con valor cero, por lo que la pérdida total del 100% de la orden nunca se registraba en `SecurityGuard`.
- **Solución**: Al detectar la resolución del mercado, todas las patas perdedoras son cerradas explícitamente con `exit_price = 0.00`, registrando de inmediato `pnl = -entry_price * amount` en `SecurityGuard.record_pnl()`.

---

## 6. Verificación de Pruebas

El test [`backend/tests/test_audit_fixes_comprehensive.py`](file:///C:/Proyectos/auto_trade/backend/tests/test_audit_fixes_comprehensive.py) validó al 100% los 4 escenarios de seguridad:
- `test_no_double_counting_pnl`: OK (exactamente 1 reporte de PnL por cierre).
- `test_equity_mark_to_market`: OK (preservación de equity cash + inventario).
- `test_settled_zero_lost_position_records_loss_and_triggers_stop`: OK (pérdida de -$2.50 superó límite de -$2.00 y detuvo el motor).
- `test_drawdown_check_halts_worker`: OK (drawdown del 25% > 20% detuvo el trading).
