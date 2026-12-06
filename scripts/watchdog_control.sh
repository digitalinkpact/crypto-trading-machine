#!/usr/bin/env bash
# Shared, persistent operator control for the external watchdog.

WATCHDOG_CONTROL_STATE_FILE="${WATCHDOG_CONTROL_STATE_FILE:-/var/lib/crypto-bot-watchdog/control-state}"
WATCHDOG_CONTROL_LOCK_FILE="${WATCHDOG_CONTROL_STATE_FILE}.lock"

watchdog_control_lock() {
    local wait_seconds="$1"
    if [[ -n "${PROFITSTREAM_CONTROL_GUARD_ACTIVE:-}" ]]; then
        echo "watchdog control cannot be invoked from a guarded command" >&2
        return 1
    fi
    if [[ -L "$WATCHDOG_CONTROL_LOCK_FILE" ]] \
        || ! exec {WATCHDOG_CONTROL_FD}>>"$WATCHDOG_CONTROL_LOCK_FILE"; then
        echo "watchdog control lock is unavailable" >&2
        return 1
    fi
    if ! flock -w "$wait_seconds" "$WATCHDOG_CONTROL_FD"; then
        echo "watchdog control lock is busy or unavailable" >&2
        return 1
    fi
}

watchdog_control_state() {
    if [[ -e "${WATCHDOG_CONTROL_STATE_FILE}.pending" \
        || -L "${WATCHDOG_CONTROL_STATE_FILE}.pending" ]]; then
        echo "watchdog control transition is incomplete" >&2
        return 1
    fi
    if [[ -L "$WATCHDOG_CONTROL_STATE_FILE" || ! -f "$WATCHDOG_CONTROL_STATE_FILE" \
        || ! -r "$WATCHDOG_CONTROL_STATE_FILE" ]]; then
        echo "watchdog control state is missing or unreadable" >&2
        return 1
    fi
    if cmp -s -- "$WATCHDOG_CONTROL_STATE_FILE" <(printf 'allowed-v1\n'); then
        echo allowed
    elif cmp -s -- "$WATCHDOG_CONTROL_STATE_FILE" <(printf 'stopped-v1\n'); then
        echo stopped
    else
        echo "watchdog control state is invalid or unreadable" >&2
        return 1
    fi
}

watchdog_control_write() {
    local state="$1" target="${2:-$WATCHDOG_CONTROL_STATE_FILE}" tmp dir
    dir="$(dirname "$target")"
    if [[ -L "$target" ]]; then
        echo "watchdog control state must not be a symlink" >&2
        return 1
    fi
    tmp="$(mktemp "${target}.tmp.XXXXXX")" || return 1
    if ! printf '%s-v1\n' "$state" >"$tmp" \
        || ! sync -f "$tmp" \
        || ! mv -f -- "$tmp" "$target" \
        || ! sync -f "$dir"; then
        rm -f -- "$tmp"
        echo "could not durably persist watchdog control state" >&2
        return 1
    fi
}

watchdog_control_main() {
    if [[ "$#" -ne 1 || ( "$1" != stop && "$1" != resume && "$1" != status ) ]]; then
        echo "usage: bash scripts/watchdog_control.sh {stop|resume|status}" >&2
        return 2
    fi
    umask 077
    watchdog_control_lock 30 || return 1
    case "$1" in
        status)
            watchdog_control_state
            ;;
        stop)
            if ! watchdog_control_write stopped; then
                echo "service stop not attempted: stop intent could not be recorded" >&2
                return 1
            fi
            echo "stop intent recorded; stopping crypto-bot.service"
            if ! systemctl stop crypto-bot.service; then
                echo "service stop failed; stop intent remains in force" >&2
                return 1
            fi
            ;;
        resume)
            if ! watchdog_control_write pending "${WATCHDOG_CONTROL_STATE_FILE}.pending" \
                || ! watchdog_control_write allowed; then
                echo "watchdog recovery authorization could not be recorded" >&2
                return 1
            fi
            if ! rm -f -- "${WATCHDOG_CONTROL_STATE_FILE}.pending"; then
                echo "watchdog recovery authorization remains pending" >&2
                return 1
            fi
            if ! sync -f "$(dirname "$WATCHDOG_CONTROL_STATE_FILE")"; then
                echo "authorization recorded, but transition durability could not be confirmed" >&2
                return 1
            fi
            echo "watchdog recovery authorized; service was not started"
            ;;
    esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    set -euo pipefail
    watchdog_control_main "$@"
fi
