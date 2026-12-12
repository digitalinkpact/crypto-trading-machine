from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "watchdog.sh"


def _write_status_db(
    path: Path,
    *,
    tick_status: str = "EXECUTED",
    tick_age_seconds: int = 0,
    heartbeat_age_seconds: int | None = 0,
    errors: list | None = None,
    actions: dict | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    completed = (now - timedelta(seconds=tick_age_seconds)).isoformat()
    heartbeat = (
        (now - timedelta(seconds=heartbeat_age_seconds)).isoformat()
        if heartbeat_age_seconds is not None else None
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE tick_runs(status TEXT, payload TEXT, completed_at TEXT, started_at TEXT)"
        )
        values = {
            "autopilot_state": {"running": True, "mode": "live"},
            "risk_loop_status": {"success": True, "errors": []},
            "risk_loop_last_run": now.timestamp(),
            "emergency_halt": {"active": False},
            "tick_protection": {"active": False},
            "drawdown_halt": {"active": False},
            "entry_status": {"entry_halted": False},
            "profitstream_scan": {
                "actions": actions or {"BUY": 1},
                "market_allowed": True,
                "breadth": {"allowed": True},
            },
        }
        if heartbeat is not None:
            values["autopilot_last_completed_tick"] = heartbeat
        connection.executemany(
            "INSERT INTO kv(key, value) VALUES(?, ?)",
            [(key, json.dumps(value)) for key, value in values.items()],
        )
        connection.execute(
            "INSERT INTO tick_runs(status, payload, completed_at, started_at) VALUES(?, ?, ?, ?)",
            (
                tick_status,
                json.dumps({"errors": errors or [], "reasons": []}),
                completed,
                completed,
            ),
        )


def _run_watchdog(
    tmp_path: Path,
    *,
    service_state: str = "active",
    health_ok: bool = True,
    db_exists: bool = True,
    restart_result: int = 0,
    restart_state_content: str | None = None,
    control_state_content: str | None = None,
) -> tuple[subprocess.CompletedProcess, Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "live-data"
    env_file = tmp_path / "service.env"
    env_file.write_text(
        f"TRADING_MODE=live\nDATA_CACHE_DIR={data_dir}\n",
        encoding="utf-8",
    )
    if db_exists:
        _write_status_db(data_dir / "trading.db")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        """#!/usr/bin/env bash
set -eu
case "$1" in
  cat) exit 0 ;;
  is-active)
    printf '%s\\n' "${FAKE_SERVICE_STATE:-active}"
    [[ "${FAKE_SERVICE_STATE:-active}" == active ]]
    ;;
  restart)
    printf '%s\\n' "$*" >> "$FAKE_RESTART_LOG"
    exit "${FAKE_RESTART_RESULT:-0}"
    ;;
  *) exit 2 ;;
esac
""",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    curl = fake_bin / "curl"
    curl.write_text(
        """#!/usr/bin/env bash
exit "${FAKE_HEALTH_OK:-0}"
""",
        encoding="utf-8",
    )
    curl.chmod(0o755)

    restart_log = tmp_path / "restarts.log"
    restart_state = tmp_path / "watchdog-last-restart"
    control_state = tmp_path / "watchdog-control"
    if not control_state.exists():
        control_state.write_text(control_state_content or "allowed-v1\n", encoding="utf-8")
    elif control_state_content is not None:
        control_state.write_text(control_state_content, encoding="utf-8")
    if restart_state_content is not None:
        restart_state.write_text(restart_state_content, encoding="utf-8")
    env = {
        key: value for key, value in os.environ.items()
        if key not in {
            "APP_ENV_FILE", "DATA_CACHE_DIR", "TRADING_MODE", "LIVE_MODE",
            "PAPER_TRADING", "DRY_RUN",
        }
    }
    env.update({
        "APP_ENV_FILE": str(env_file),
        "WATCHDOG_RESTART_STATE_FILE": str(restart_state),
        "WATCHDOG_CONTROL_STATE_FILE": str(control_state),
        "FAKE_SERVICE_STATE": service_state,
        "FAKE_HEALTH_OK": "0" if health_ok else "7",
        "FAKE_RESTART_RESULT": str(restart_result),
        "FAKE_RESTART_LOG": str(restart_log),
        "PATH": f"{fake_bin}{os.pathsep}/usr/bin:/bin",
    })
    result = subprocess.run(
        ["/bin/bash", str(_SCRIPT)],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return result, restart_log, restart_state


def _restart_calls(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_fresh_failed_tick_does_not_restart_progressing_service(tmp_path):
    db_path = tmp_path / "live-data" / "trading.db"
    _write_status_db(
        db_path,
        tick_status="FAILED",
        errors=[{"stage": "signal_execution", "type": "RuntimeError"}],
    )

    result, restart_log, _state = _run_watchdog(
        tmp_path, db_exists=False,
    )

    assert result.returncode == 0
    assert "WATCHDOG_STATUS=TICK_FAILURE" in result.stdout + result.stderr
    assert _restart_calls(restart_log) == []


def test_stale_failed_tick_restarts_correct_service_once(tmp_path):
    db_path = tmp_path / "live-data" / "trading.db"
    _write_status_db(
        db_path,
        tick_status="FAILED",
        tick_age_seconds=3600,
        heartbeat_age_seconds=3600,
        errors=[{"stage": "market_data:BTCUSDT"}],
    )

    result, restart_log, _state = _run_watchdog(tmp_path, db_exists=False)

    assert result.returncode == 0
    assert "WATCHDOG_STATUS=STALE_HEARTBEAT" in result.stdout + result.stderr
    assert _restart_calls(restart_log) == ["restart crypto-bot.service"]


def test_malformed_heartbeat_with_stale_tick_does_not_restart(tmp_path):
    db_path = tmp_path / "live-data" / "trading.db"
    _write_status_db(db_path, tick_age_seconds=3600, heartbeat_age_seconds=3600)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE kv SET value=? WHERE key='autopilot_last_completed_tick'",
            (json.dumps("invalid"),),
        )
    result, restart_log, _ = _run_watchdog(tmp_path, db_exists=False)
    assert "WATCHDOG_STATUS=HEARTBEAT_UNAVAILABLE" in result.stdout + result.stderr
    assert _restart_calls(restart_log) == []


def test_restart_cooldown_prevents_repeat_after_failed_restart_attempt(tmp_path):
    db_path = tmp_path / "live-data" / "trading.db"
    _write_status_db(
        db_path,
        tick_status="FAILED",
        tick_age_seconds=3600,
        heartbeat_age_seconds=3600,
    )

    first, restart_log, restart_state = _run_watchdog(
        tmp_path, db_exists=False, restart_result=1,
    )
    second, _, _ = _run_watchdog(tmp_path, db_exists=False)

    assert first.returncode != 0
    assert second.returncode == 0
    assert restart_state.is_file()
    assert _restart_calls(restart_log) == ["restart crypto-bot.service"]
    assert "restart suppressed: cooldown" in second.stdout + second.stderr


def test_invalid_restart_cooldown_state_fails_closed(tmp_path):
    db_path = tmp_path / "live-data" / "trading.db"
    _write_status_db(
        db_path,
        tick_age_seconds=3600,
        heartbeat_age_seconds=3600,
    )

    result, restart_log, _state = _run_watchdog(
        tmp_path, db_exists=False, restart_state_content="not-a-timestamp\n",
    )

    assert result.returncode != 0
    assert "restart cooldown state is invalid" in result.stdout + result.stderr
    assert _restart_calls(restart_log) == []


def test_failed_and_unexpectedly_inactive_services_restart_but_ambiguous_do_not(tmp_path):
    failed, failed_log, _ = _run_watchdog(
        tmp_path / "failed", service_state="failed", db_exists=False,
    )
    inactive, inactive_log, _ = _run_watchdog(
        tmp_path / "inactive", service_state="inactive", db_exists=False,
    )
    ambiguous, ambiguous_log, _ = _run_watchdog(
        tmp_path / "ambiguous", service_state="activating", db_exists=False,
    )

    assert inactive.returncode == 0
    assert _restart_calls(inactive_log) == ["restart crypto-bot.service"]
    assert "SERVICE_INACTIVE" in inactive.stdout + inactive.stderr
    assert failed.returncode == 0
    assert _restart_calls(failed_log) == ["restart crypto-bot.service"]
    assert ambiguous.returncode == 0
    assert "SERVICE_STATE_AMBIGUOUS" in ambiguous.stdout + ambiguous.stderr
    assert _restart_calls(ambiguous_log) == []


def test_inactive_service_is_not_restarted_after_durable_operator_stop(tmp_path):
    result, restart_log, _ = _run_watchdog(
        tmp_path, service_state="inactive", db_exists=False,
        control_state_content="stopped-v1\n",
    )

    assert result.returncode == 0
    assert "WATCHDOG_STATUS=OPERATOR_STOP" in result.stdout + result.stderr
    assert _restart_calls(restart_log) == []


def test_missing_database_and_hold_without_buy_do_not_restart(tmp_path):
    unavailable, unavailable_log, _ = _run_watchdog(
        tmp_path / "missing-db", db_exists=False,
    )
    hold_root = tmp_path / "hold"
    hold_data = hold_root / "live-data" / "trading.db"
    _write_status_db(hold_data, actions={"BUY": 0, "HOLD": 5})
    holding, holding_log, _ = _run_watchdog(hold_root, db_exists=False)

    assert unavailable.returncode == 0
    assert "DATABASE_UNAVAILABLE" in unavailable.stdout + unavailable.stderr
    assert _restart_calls(unavailable_log) == []
    assert holding.returncode == 0
    assert "COMPLETED_TICK_NO_BUY" in holding.stdout + holding.stderr
    assert _restart_calls(holding_log) == []


def test_health_check_failure_restarts_only_systemd_unit(tmp_path):
    result, restart_log, _state = _run_watchdog(
        tmp_path, health_ok=False,
    )

    assert result.returncode == 0
    assert _restart_calls(restart_log) == ["restart crypto-bot.service"]
