"""
Observabilidad P3: Métricas Prometheus y healthcheck detallado por worker.
"""

import time
from typing import Any, Dict


def collect_health_snapshot(engine, db, security_guard, circuit_breaker=None, coordinator=None) -> Dict[str, Any]:
    """Recopila estado de salud, equity, edad de sync y órdenes resting por worker."""
    now = time.time()
    db_healthy = True
    try:
        if db and hasattr(db, "get_total_equity_usd"):
            db.get_total_equity_usd()
    except Exception:
        db_healthy = False

    cb_tripped = bool(getattr(circuit_breaker, "is_tripped", False)) if circuit_breaker else False
    workers_data: Dict[str, Dict[str, Any]] = {}
    stale_workers = []

    workers = getattr(engine, "workers", {}) or {}
    for wid, worker in workers.items():
        is_running = bool(getattr(worker, "is_running", False))
        last_sync = getattr(worker, "last_equity_sync_ts", None)
        sync_age = round(max(0.0, now - float(last_sync)), 2) if last_sync else None

        if is_running and sync_age is not None and sync_age > 90.0:
            stale_workers.append(wid)

        equity = 0.0
        try:
            if db and hasattr(db, "get_total_equity_usd"):
                equity = float(db.get_total_equity_usd(worker_id=wid) or 0.0)
        except Exception:
            equity = 0.0

        resting_count = 0
        if coordinator and hasattr(coordinator, "get_active_orders"):
            try:
                resting_count = len(coordinator.get_active_orders(wid) or [])
            except Exception:
                resting_count = 0

        daily_pnl = 0.0
        if security_guard and hasattr(security_guard, "_daily_pnl"):
            daily_pnl = float(security_guard._daily_pnl.get(wid, 0.0) or 0.0)

        workers_data[wid] = {
            "is_running": is_running,
            "feeder_type": getattr(worker, "feeder_type", ""),
            "equity_usd": round(equity, 4),
            "equity_sync_age_seconds": sync_age,
            "resting_orders": resting_count,
            "daily_pnl_usd": round(daily_pnl, 4),
        }

    status = "ok"
    if not db_healthy or cb_tripped or stale_workers:
        status = "degraded"

    return {
        "status": status,
        "timestamp": now,
        "db_healthy": db_healthy,
        "circuit_breaker_tripped": cb_tripped,
        "stale_workers": stale_workers,
        "workers": workers_data,
    }


def format_prometheus_metrics(snapshot: Dict[str, Any]) -> str:
    """Formatea el snapshot en texto Prometheus exposition format (0.0.4)."""
    lines = [
        "# HELP bot_db_healthy 1 if database connection is healthy, 0 otherwise",
        "# TYPE bot_db_healthy gauge",
        f"bot_db_healthy {1 if snapshot.get('db_healthy') else 0}",
        "# HELP bot_circuit_breaker_tripped 1 if global circuit breaker is tripped",
        "# TYPE bot_circuit_breaker_tripped gauge",
        f"bot_circuit_breaker_tripped {1 if snapshot.get('circuit_breaker_tripped') else 0}",
        "# HELP bot_workers_running 1 if worker is running",
        "# TYPE bot_workers_running gauge",
    ]

    workers = snapshot.get("workers") or {}
    for wid, w in workers.items():
        lines.append(f'bot_workers_running{{worker_id="{wid}"}} {1 if w["is_running"] else 0}')

    lines.extend([
        "# HELP bot_worker_equity_usd Current worker mark-to-market equity in USD",
        "# TYPE bot_worker_equity_usd gauge",
    ])
    for wid, w in workers.items():
        lines.append(f'bot_worker_equity_usd{{worker_id="{wid}"}} {w["equity_usd"]}')

    lines.extend([
        "# HELP bot_worker_equity_sync_age_seconds Seconds since last equity sync",
        "# TYPE bot_worker_equity_sync_age_seconds gauge",
    ])
    for wid, w in workers.items():
        age = w["equity_sync_age_seconds"]
        if age is not None:
            lines.append(f'bot_worker_equity_sync_age_seconds{{worker_id="{wid}"}} {age}')

    lines.extend([
        "# HELP bot_worker_resting_orders Active resting maker orders per worker",
        "# TYPE bot_worker_resting_orders gauge",
    ])
    for wid, w in workers.items():
        lines.append(f'bot_worker_resting_orders{{worker_id="{wid}"}} {w["resting_orders"]}')

    lines.extend([
        "# HELP bot_worker_daily_pnl_usd Realized daily PnL per worker in USD",
        "# TYPE bot_worker_daily_pnl_usd gauge",
    ])
    for wid, w in workers.items():
        lines.append(f'bot_worker_daily_pnl_usd{{worker_id="{wid}"}} {w["daily_pnl_usd"]}')

    return "\n".join(lines) + "\n"
