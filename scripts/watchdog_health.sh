#!/usr/bin/env bash
# External Watchdog para Jetson Nano (cron cada 1 min: * * * * * /path/to/scripts/watchdog_health.sh)
# Detecta si el backend murió, PostgreSQL cayó o algún worker se congeló (>90s sin sync).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="${ENV_FILE:-$REPO_ROOT/.env}"
HEALTH_URL="${WATCHDOG_URL:-http://127.0.0.1:8080/api/health/detailed}"
LOCK_ALERT_FILE="/tmp/auto_trade_watchdog_alerted"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

send_telegram_alert() {
  local msg="$1"
  if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "[Watchdog] Telegram no configurado; alerta: $msg" >&2
    return 0
  fi
  curl -sS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    -d "chat_id=${TELEGRAM_CHAT_ID}" \
    --data-urlencode "text=${msg}" >/dev/null || true
}

HTTP_CODE=$(curl -sS -m 5 -o /tmp/auto_trade_health.json -w "%{http_code}" "$HEALTH_URL" || echo "000")

if [[ "$HTTP_CODE" == "200" ]]; then
  rm -f "$LOCK_ALERT_FILE"
  exit 0
fi

# Evitar spam: alertar una vez cada 10 minutos mientras siga caído/degradado
if [[ -f "$LOCK_ALERT_FILE" ]]; then
  LAST_ALERT=$(stat -c %Y "$LOCK_ALERT_FILE" 2>/dev/null || echo 0)
  NOW=$(date +%s)
  if (( NOW - LAST_ALERT < 600 )); then
    exit 1
  fi
fi

touch "$LOCK_ALERT_FILE"
BODY=$(head -c 400 /tmp/auto_trade_health.json 2>/dev/null || echo "sin respuesta")
send_telegram_alert "🚨 [WATCHDOG] Bot degradado o caído en Jetson Nano | HTTP=${HTTP_CODE} | URL=${HEALTH_URL} | ${BODY}"
exit 1
