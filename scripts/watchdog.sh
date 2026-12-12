#!/usr/bin/env bash
# External service watchdog. It only restarts the systemd-managed application
# for a failed service or a stale completed-tick heartbeat.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"
source "$REPO_DIR/scripts/watchdog_control.sh"

APP_ENV_FILE="${APP_ENV_FILE:-/var/lib/crypto-bot/.env}"
RESTART_STATE_FILE="${WATCHDOG_RESTART_STATE_FILE:-/var/lib/crypto-bot/watchdog-last-restart}"
RESTART_COOLDOWN_SECONDS=1800
PY="$REPO_DIR/.venv/bin/python"
HOST="127.0.0.1"
PORT="8000"
SYSTEMD_AVAILABLE=false

log() {
    echo "$(date -u '+%Y-%m-%dT%H:%M:%S') [watchdog] $*"
}

if ! watchdog_control_lock 0; then
    log "WATCHDOG_STATUS=OPERATOR_STATE_UNAVAILABLE"
    exit 0
fi
if ! operator_state="$(watchdog_control_state)"; then
    log "WATCHDOG_STATUS=OPERATOR_STATE_UNAVAILABLE"
    exit 0
fi
if [[ "$operator_state" != allowed ]]; then
    log "WATCHDOG_STATUS=OPERATOR_STOP"
    exit 0
fi

if command -v systemctl >/dev/null 2>&1 && systemctl cat crypto-bot.service >/dev/null 2>&1; then
    SYSTEMD_AVAILABLE=true
fi

restart_service() {
    if [[ "$SYSTEMD_AVAILABLE" != true ]]; then
        log "automatic restart refused: crypto-bot.service is unavailable"
        return 1
    fi
    if ! operator_state="$(watchdog_control_state)" || [[ "$operator_state" != allowed ]]; then
        log "automatic restart refused: operator recovery is not authorized"
        return 1
    fi
    local now last age tmp
    now="$(date +%s)" || {
        log "automatic restart refused: system clock is unavailable"
        return 1
    }
    if [[ -e "$RESTART_STATE_FILE" || -L "$RESTART_STATE_FILE" ]]; then
        if [[ -L "$RESTART_STATE_FILE" || ! -r "$RESTART_STATE_FILE" ]] \
            || ! IFS= read -r last < "$RESTART_STATE_FILE" \
            || [[ ! "$last" =~ ^[0-9]{1,12}$ ]]; then
            log "automatic restart refused: restart cooldown state is invalid or unreadable"
            return 1
        fi
        age=$((now - last))
        if (( age < RESTART_COOLDOWN_SECONDS )); then
            log "restart suppressed: cooldown has $((RESTART_COOLDOWN_SECONDS - age))s remaining"
            return 0
        fi
    fi
    tmp="$(mktemp "${RESTART_STATE_FILE}.tmp.XXXXXX")" || {
        log "automatic restart refused: could not create restart cooldown state"
        return 1
    }
    if ! printf '%s\n' "$now" > "$tmp" \
        || ! mv -f -- "$tmp" "$RESTART_STATE_FILE"; then
        rm -f -- "$tmp"
        log "automatic restart refused: could not persist restart cooldown state"
        return 1
    fi
    log "restarting crypto-bot.service after verified service/tick failure or inactive state"
    if ! systemctl restart crypto-bot.service; then
        log "crypto-bot.service restart command failed"
        return 1
    fi
}

if [[ "$SYSTEMD_AVAILABLE" == true ]]; then
    set +e
    service_state="$(systemctl is-active crypto-bot.service 2>/dev/null)"
    service_state_rc=$?
    set -e
    case "$service_state" in
        active)
            if [[ "$service_state_rc" -ne 0 ]]; then
                log "WATCHDOG_STATUS=SERVICE_STATE_UNAVAILABLE"
                exit 0
            fi
            ;;
        failed)
            log "WATCHDOG_STATUS=SERVICE_FAILURE"
            restart_service || exit 1
            exit 0
            ;;
        inactive)
            log "WATCHDOG_STATUS=SERVICE_INACTIVE"
            restart_service || exit 1
            exit 0
            ;;
        activating|deactivating|reloading)
            log "WATCHDOG_STATUS=SERVICE_STATE_AMBIGUOUS ($service_state)"
            exit 0
            ;;
        *)
            log "WATCHDOG_STATUS=SERVICE_STATE_UNAVAILABLE"
            exit 0
            ;;
    esac
fi

if ! command -v curl >/dev/null 2>&1; then
    log "WATCHDOG_STATUS=HEALTH_CHECK_UNAVAILABLE"
    exit 0
fi

if ! curl -fsS --connect-timeout 2 --max-time 5 -o /dev/null \
    "http://$HOST:$PORT/healthz" 2>/dev/null; then
    log "WATCHDOG_STATUS=STALE_PROCESS"
    restart_service || exit 1
    exit 0
fi

if [[ ! -r "$APP_ENV_FILE" ]]; then
    log "WATCHDOG_STATUS=DATABASE_UNAVAILABLE (effective service environment file is unreadable)"
    exit 0
fi
if [[ ! -x "$PY" ]]; then
    log "WATCHDOG_STATUS=DATABASE_UNAVAILABLE (application Python is unavailable)"
    exit 0
fi

set +e
status_output="$(
    APP_ENV_FILE="$APP_ENV_FILE" "$PY" -m scripts.watchdog_status \
        --service-active true --healthz-ok true 2>&1
)"
status_rc=$?
set -e
log "$status_output"

if [[ "$status_rc" -eq 1 ]] && grep -q '^WATCHDOG_STATUS=STALE_HEARTBEAT' <<<"$status_output"; then
    restart_service || exit 1
elif [[ "$status_rc" -eq 2 ]]; then
    log "automatic restart refused because watchdog state could not be read safely"
elif [[ "$status_rc" -ne 0 ]]; then
    log "automatic restart refused because watchdog status command failed"
fi
