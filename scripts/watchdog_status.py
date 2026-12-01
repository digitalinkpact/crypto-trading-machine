"""Read-only status classification for the external service watchdog."""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote


_KV_KEYS = (
    "autopilot_state",
    "autopilot_last_completed_tick",
    "autopilot_last_technical_error",
    "risk_loop_status",
    "risk_loop_last_run",
    "risk_loop_last_attempt",
    "emergency_halt",
    "entry_status",
    "tick_protection",
    "drawdown_halt",
    "profitstream_scan",
)


class WatchdogStateUnavailable(RuntimeError):
    pass


def effective_database_path(env_file: str | None = None) -> Path:
    if env_file:
        from app.config import Settings

        return Settings(_env_file=env_file).trading_database_path
    from app.config import get_settings

    return get_settings().trading_database_path


def read_watchdog_snapshot(database_path: Path) -> dict[str, Any]:
    path = database_path.resolve(strict=True)
    if not path.is_file():
        raise WatchdogStateUnavailable("database path is not a regular file")
    uri = f"file:{quote(str(path))}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only=ON")
            tables = {
                row["name"] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "kv" not in tables or "tick_runs" not in tables:
                raise WatchdogStateUnavailable("required watchdog tables are unavailable")
            placeholders = ",".join("?" for _ in _KV_KEYS)
            kv = {
                row["key"]: json.loads(row["value"])
                for row in connection.execute(
                    f"SELECT key,value FROM kv WHERE key IN ({placeholders})",
                    _KV_KEYS,
                )
            }
            row = connection.execute(
                "SELECT status,payload,started_at,completed_at FROM tick_runs "
                "ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            latest_tick = None
            if row:
                latest_tick = {
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "completed_at": row["completed_at"],
                    "payload": json.loads(row["payload"]),
                }
            return {"kv": kv, "latest_tick": latest_tick}
        finally:
            connection.close()
    except (sqlite3.Error, OSError, json.JSONDecodeError, TypeError) as exc:
        raise WatchdogStateUnavailable(type(exc).__name__) from exc


def _timestamp(value: Any) -> float | None:
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            parsed = float(value)
            return parsed if math.isfinite(parsed) and parsed > 0 else None
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        timestamp = parsed.timestamp()
        return timestamp if timestamp > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def classify_watchdog_status(
    *,
    service_active: bool,
    healthz_ok: bool,
    snapshot: dict[str, Any] | None,
    now: float | None = None,
    tick_stale_after_seconds: int = 1200,
    risk_stale_after_seconds: int = 120,
) -> str:
    if not service_active:
        return "SERVICE_FAILURE"
    if not healthz_ok:
        return "STALE_PROCESS"
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("kv"), dict):
        return "DATABASE_UNAVAILABLE"

    current_time = time.time() if now is None else now
    kv = snapshot["kv"]
    state = kv.get("autopilot_state")
    if not isinstance(state, dict):
        return "DATABASE_UNAVAILABLE"
    if not isinstance(state.get("running"), bool) or state.get("mode") != "live":
        return "SERVICE_MISCONFIGURED"
    if not state.get("running"):
        return "TRADING_STOPPED_INTENTIONALLY"

    latest_tick = snapshot.get("latest_tick")
    if not isinstance(latest_tick, dict):
        return "TICK_STATE_UNAVAILABLE"
    tick_status = latest_tick.get("status")
    if not isinstance(tick_status, str) or tick_status not in {
        "RUNNING", "EXECUTED", "BLOCKED", "SKIPPED", "FAILED",
    }:
        return "TICK_STATE_UNAVAILABLE"
    tick_payload = latest_tick.get("payload")
    if not isinstance(tick_payload, dict):
        return "TICK_STATE_UNAVAILABLE"
    scan = kv.get("profitstream_scan")
    if scan is not None and not isinstance(scan, dict):
        return "TICK_STATE_UNAVAILABLE"
    if scan is not None:
        for key in ("data_available", "market_allowed"):
            if key in scan and not isinstance(scan[key], bool):
                return "TICK_STATE_UNAVAILABLE"
        breadth = scan.get("breadth")
        if breadth is not None and not isinstance(breadth, dict):
            return "TICK_STATE_UNAVAILABLE"
        if (
            isinstance(breadth, dict)
            and "allowed" in breadth
            and not isinstance(breadth["allowed"], bool)
        ):
            return "TICK_STATE_UNAVAILABLE"
    tick_errors = tick_payload.get("errors", [])
    reasons = tick_payload.get("reasons", [])
    if (
        not isinstance(tick_errors, list)
        or not isinstance(reasons, list)
        or any(not isinstance(reason, str) for reason in reasons)
    ):
        return "TICK_STATE_UNAVAILABLE"

    heartbeat_raw = kv.get("autopilot_last_completed_tick")
    heartbeat = _timestamp(heartbeat_raw) if heartbeat_raw is not None else None
    started_raw = latest_tick.get("started_at")
    started = _timestamp(started_raw) if started_raw is not None else None
    completed_raw = latest_tick.get("completed_at")
    completed = _timestamp(completed_raw) if completed_raw is not None else None

    if (
        not math.isfinite(current_time)
        or started is None
        or (heartbeat_raw is not None and heartbeat is None)
        or (completed_raw is not None and completed is None)
        or (tick_status != "RUNNING" and completed is None)
        or (tick_status == "RUNNING" and completed_raw is not None)
    ):
        return "HEARTBEAT_UNAVAILABLE"
    progress_times = [value for value in (heartbeat, completed) if value is not None]
    if not progress_times:
        return "HEARTBEAT_UNAVAILABLE"
    if any(value > current_time for value in [started, *progress_times]):
        return "HEARTBEAT_UNAVAILABLE"
    if completed is not None and (
        started > completed or (heartbeat is not None and heartbeat > completed)
    ):
        return "HEARTBEAT_UNAVAILABLE"
    if tick_status == "RUNNING" and current_time - started <= tick_stale_after_seconds:
        return "TICK_IN_PROGRESS"
    last_progress = max(progress_times)
    if current_time - last_progress > tick_stale_after_seconds:
        if heartbeat is None:
            return "HEARTBEAT_UNAVAILABLE"
        return "STALE_HEARTBEAT"
    if tick_status == "RUNNING":
        return "TICK_IN_PROGRESS"

    halted = False
    for key in ("emergency_halt", "tick_protection", "drawdown_halt"):
        record = kv.get(key)
        if not isinstance(record, dict) or not isinstance(record.get("active"), bool):
            return "SAFETY_STATE_UNAVAILABLE"
        halted = halted or record["active"]
    entry_status = kv.get("entry_status")
    if not isinstance(entry_status, dict) or not isinstance(
        entry_status.get("entry_halted"), bool
    ):
        return "SAFETY_STATE_UNAVAILABLE"
    halted = halted or entry_status["entry_halted"]
    if halted:
        return "TRADING_HALTED"

    if (
        isinstance(scan, dict) and scan.get("error")
    ) or any(
        isinstance(error, dict)
        and str(error.get("stage", "")).lower().startswith(("market_data", "btc_daily_context"))
        for error in tick_errors
    ):
        return "DATA_UNAVAILABLE"
    if tick_status == "FAILED" or tick_errors:
        return "TICK_FAILURE"

    risk_status = kv.get("risk_loop_status")
    risk_heartbeat = _timestamp(kv.get("risk_loop_last_run"))
    if (
        not isinstance(risk_status, dict)
        or risk_status.get("success") is not True
        or risk_heartbeat is None
        or risk_heartbeat - current_time > 60
        or current_time - risk_heartbeat > risk_stale_after_seconds
    ):
        return "RISK_LOOP_FAILURE"

    if (
        isinstance(scan, dict) and scan.get("data_available") is False
    ) or any(
        str(reason).lower() in {
            "data_unavailable", "market_data_unavailable", "stale_market_data",
        }
        for reason in reasons
    ):
        return "DATA_UNAVAILABLE"
    if isinstance(scan, dict) and (
        scan.get("market_allowed") is False
        or (
            isinstance(scan.get("breadth"), dict)
            and scan["breadth"].get("allowed") is False
        )
    ):
        return "MARKET_GATE_BLOCKED"

    actions = scan.get("actions") if isinstance(scan, dict) else None
    if not isinstance(actions, dict):
        return "TICK_STATE_UNAVAILABLE"
    if any(type(count) is not int or count < 0 for count in actions.values()):
        return "TICK_STATE_UNAVAILABLE"
    buy_count = actions.get("BUY", 0)
    if buy_count < 0:
        return "DATABASE_UNAVAILABLE"
    if buy_count == 0:
        return "COMPLETED_TICK_NO_BUY"
    return "HEALTHY"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path)
    parser.add_argument("--service-active", choices=("true", "false"), default="true")
    parser.add_argument("--healthz-ok", choices=("true", "false"), default="true")
    args = parser.parse_args(argv)

    try:
        database_path = args.database or effective_database_path()
        snapshot = read_watchdog_snapshot(database_path)
    except Exception as exc:  # noqa: BLE001
        print(f"WATCHDOG_STATUS=DATABASE_UNAVAILABLE ({type(exc).__name__})")
        return 2

    status = classify_watchdog_status(
        service_active=args.service_active == "true",
        healthz_ok=args.healthz_ok == "true",
        snapshot=snapshot,
    )
    print(f"WATCHDOG_STATUS={status}")
    if status in {"STALE_PROCESS", "STALE_HEARTBEAT"}:
        return 1
    if status in {
        "DATABASE_UNAVAILABLE",
        "HEARTBEAT_UNAVAILABLE",
        "TICK_STATE_UNAVAILABLE",
        "SERVICE_MISCONFIGURED",
        "SAFETY_STATE_UNAVAILABLE",
    }:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
