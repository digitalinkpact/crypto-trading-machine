from __future__ import annotations

import json
import os
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.watchdog_status import (
    WatchdogStateUnavailable,
    classify_watchdog_status,
    effective_database_path,
    read_watchdog_snapshot,
)
from scripts import watchdog_status


_NOW = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc).timestamp()
_HEARTBEAT = datetime.fromtimestamp(_NOW, timezone.utc).isoformat()


def _snapshot(**overrides):
    kv = {
        "autopilot_state": {"running": True, "mode": "live"},
        "autopilot_last_completed_tick": _HEARTBEAT,
        "autopilot_last_success": "2000-01-01T00:00:00+00:00",
        "risk_loop_status": {"success": True, "errors": []},
        "risk_loop_last_run": _NOW,
        "emergency_halt": {"active": False},
        "tick_protection": {"active": False},
        "drawdown_halt": {"active": False},
        "entry_status": {"entry_halted": False},
        "profitstream_scan": {
            "actions": {"BUY": 1},
            "market_allowed": True,
            "breadth": {"allowed": True},
        },
    }
    kv.update(overrides.pop("kv", {}))
    return {
        "kv": kv,
        "latest_tick": {
            "status": "BLOCKED",
            "started_at": _HEARTBEAT,
            "completed_at": _HEARTBEAT,
            "payload": {"errors": [], "reasons": []},
        },
        **overrides,
    }


def _classify(snapshot, **kwargs):
    return classify_watchdog_status(
        service_active=True,
        healthz_ok=True,
        snapshot=snapshot,
        now=_NOW,
        **kwargs,
    )


def test_watchdog_snapshot_reads_validated_inode_after_path_swap(monkeypatch, tmp_path):
    original_directory = tmp_path / "live"
    replacement_directory = tmp_path / "replacement"
    held_directory = tmp_path / "original-held"
    displaced_directory = tmp_path / "replacement-held"
    original_directory.mkdir()
    replacement_directory.mkdir()
    db_path = original_directory / "trading.db"
    replacement_path = replacement_directory / "trading.db"
    for path, marker in ((db_path, "validated"), (replacement_path, "substituted")):
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute(
                "CREATE TABLE tick_runs(status TEXT, payload TEXT, started_at TEXT, completed_at TEXT)"
            )
            connection.execute(
                "INSERT INTO tick_runs VALUES(?,?,?,?)",
                ("BLOCKED", json.dumps({"source": marker}), _HEARTBEAT, _HEARTBEAT),
            )
    original_identity = os.stat(db_path).st_ino
    replacement_identity = os.stat(replacement_path).st_ino
    original_connect = watchdog_status.sqlite3.connect
    opened_identity = None
    sqlite_target_identity = None

    def swap_during_connect(target, *args, **kwargs):
        nonlocal opened_identity, sqlite_target_identity
        os.rename(original_directory, held_directory)
        os.rename(replacement_directory, original_directory)
        opened_identity = os.stat(db_path).st_ino
        target_path = urllib.parse.unquote(urllib.parse.urlsplit(str(target)).path)
        sqlite_target_identity = os.stat(target_path).st_ino
        connection = original_connect(target, *args, **kwargs)
        os.rename(original_directory, displaced_directory)
        os.rename(held_directory, original_directory)
        return connection

    monkeypatch.setattr(watchdog_status.sqlite3, "connect", swap_during_connect)

    snapshot = read_watchdog_snapshot(db_path)

    assert opened_identity == replacement_identity
    assert sqlite_target_identity == original_identity
    assert snapshot["latest_tick"]["payload"]["source"] == "validated"


def test_fresh_completed_blocked_tick_does_not_use_last_success_for_liveness():
    assert _classify(_snapshot()) == "HEALTHY"


def test_market_gate_block_is_not_a_stale_tick():
    snapshot = _snapshot(kv={
        "profitstream_scan": {
            "actions": {"BUY": 0},
            "market_allowed": False,
            "breadth": {"allowed": False},
        },
    })

    assert _classify(snapshot) == "MARKET_GATE_BLOCKED"


def test_completed_tick_with_no_buy_is_reported_separately():
    snapshot = _snapshot(kv={
        "profitstream_scan": {
            "actions": {"BUY": 0},
            "market_allowed": True,
            "breadth": {"allowed": True},
        },
    })

    assert _classify(snapshot) == "COMPLETED_TICK_NO_BUY"


def test_intentional_stop_and_halt_are_not_restarted():
    stopped = _snapshot(kv={"autopilot_state": {"running": False, "mode": "live"}})
    halted = _snapshot(kv={"emergency_halt": {"active": True}})
    malformed = _snapshot(kv={"tick_protection": "unknown"})

    assert _classify(stopped) == "TRADING_STOPPED_INTENTIONALLY"
    assert _classify(halted) == "TRADING_HALTED"
    assert _classify(malformed) == "SAFETY_STATE_UNAVAILABLE"


def test_data_unavailable_has_a_distinct_status():
    snapshot = _snapshot(kv={
        "profitstream_scan": {"data_available": False, "actions": {"BUY": 0}},
    })

    assert _classify(snapshot) == "DATA_UNAVAILABLE"


def test_market_data_failure_is_not_collapsed_into_generic_tick_failure():
    snapshot = _snapshot()
    snapshot["latest_tick"] = {
        "status": "FAILED",
        "started_at": _HEARTBEAT,
        "completed_at": _HEARTBEAT,
        "payload": {"errors": [{"stage": "market_data:BTCUSDT"}], "reasons": []},
    }

    assert _classify(snapshot) == "DATA_UNAVAILABLE"


def test_service_and_process_failures_are_distinguished():
    snapshot = _snapshot()

    assert classify_watchdog_status(
        service_active=False, healthz_ok=False, snapshot=snapshot, now=_NOW,
    ) == "SERVICE_FAILURE"
    assert classify_watchdog_status(
        service_active=True, healthz_ok=False, snapshot=snapshot, now=_NOW,
    ) == "STALE_PROCESS"


def test_tick_failure_and_stale_heartbeat_are_distinguished():
    failed = _snapshot()
    failed["latest_tick"] = {
        "status": "FAILED",
        "started_at": _HEARTBEAT,
        "completed_at": _HEARTBEAT,
        "payload": {"errors": ["timeout"], "reasons": []},
    }
    stale = _snapshot(kv={
        "autopilot_last_completed_tick": "2000-01-01T00:00:00+00:00",
    })
    stale["latest_tick"]["completed_at"] = "2000-01-01T00:00:00+00:00"
    stale["latest_tick"]["started_at"] = "2000-01-01T00:00:00+00:00"

    assert _classify(failed) == "TICK_FAILURE"
    assert _classify(stale) == "STALE_HEARTBEAT"


def test_stale_heartbeat_takes_priority_over_success_failed_and_data_error_ticks():
    for status, errors in (
        ("EXECUTED", []),
        ("FAILED", ["timeout"]),
        ("FAILED", [{"stage": "market_data:BTCUSDT"}]),
    ):
        snapshot = _snapshot(kv={
            "autopilot_last_completed_tick": "2000-01-01T00:00:00+00:00",
        })
        snapshot["latest_tick"] = {
            "status": status,
            "started_at": "2000-01-01T00:00:00+00:00",
            "completed_at": "2000-01-01T00:00:00+00:00",
            "payload": {"errors": errors, "reasons": []},
        }
        assert _classify(snapshot) == "STALE_HEARTBEAT"


def test_recent_failed_tick_uses_latest_completed_tick_when_liveness_key_is_old():
    snapshot = _snapshot(kv={
        "autopilot_last_completed_tick": "2000-01-01T00:00:00+00:00",
    })
    snapshot["latest_tick"] = {
        "status": "FAILED",
        "started_at": _HEARTBEAT,
        "completed_at": _HEARTBEAT,
        "payload": {"errors": ["signal execution failed"], "reasons": []},
    }

    assert _classify(snapshot) == "TICK_FAILURE"


def test_missing_heartbeat_falls_back_to_persisted_completed_tick():
    snapshot = _snapshot()
    snapshot["kv"].pop("autopilot_last_completed_tick")

    assert _classify(snapshot) == "HEALTHY"


def test_missing_or_malformed_progress_information_is_not_healthy():
    missing = _snapshot()
    missing["kv"].pop("autopilot_last_completed_tick")
    missing["latest_tick"]["completed_at"] = None
    malformed = _snapshot(kv={"autopilot_last_completed_tick": "not-a-timestamp"})
    malformed_stale = _snapshot(kv={
        "autopilot_last_completed_tick": "not-a-timestamp",
    })
    malformed_stale["latest_tick"]["completed_at"] = "2000-01-01T00:00:00+00:00"
    malformed_stale["latest_tick"]["started_at"] = "2000-01-01T00:00:00+00:00"

    assert _classify(missing) == "HEARTBEAT_UNAVAILABLE"
    assert _classify(malformed) == "HEARTBEAT_UNAVAILABLE"
    assert _classify(malformed_stale) == "HEARTBEAT_UNAVAILABLE"


@pytest.mark.parametrize("field,value", [
    ("started_at", None),
    ("started_at", "invalid"),
    ("started_at", _NOW + 1),
    ("completed_at", "invalid"),
    ("completed_at", _NOW + 1),
])
def test_invalid_tick_timestamps_never_prove_stale_recovery(field, value):
    snapshot = _snapshot(kv={"autopilot_last_completed_tick": "2000-01-01T00:00:00+00:00"})
    snapshot["latest_tick"].update(
        started_at="2000-01-01T00:00:00+00:00",
        completed_at="2000-01-01T00:00:00+00:00",
    )
    snapshot["latest_tick"][field] = value
    assert _classify(snapshot) == "HEARTBEAT_UNAVAILABLE"


def test_future_contradictory_and_missing_stale_heartbeats_fail_closed():
    future = _snapshot(kv={"autopilot_last_completed_tick": _NOW + 1})
    contradictory = _snapshot(kv={"autopilot_last_completed_tick": _HEARTBEAT})
    contradictory["latest_tick"].update(
        started_at="2000-01-01T00:00:00+00:00",
        completed_at="2000-01-01T00:00:00+00:00",
    )
    missing = _snapshot()
    missing["kv"].pop("autopilot_last_completed_tick")
    missing["latest_tick"].update(
        started_at="2000-01-01T00:00:00+00:00",
        completed_at="2000-01-01T00:00:00+00:00",
    )
    for snapshot in (future, contradictory, missing):
        assert _classify(snapshot) == "HEARTBEAT_UNAVAILABLE"


def test_recent_running_tick_is_not_restarted_for_old_completed_heartbeat():
    snapshot = _snapshot(kv={"autopilot_last_completed_tick": "2000-01-01T00:00:00+00:00"})
    snapshot["latest_tick"].update(status="RUNNING", completed_at=None)
    assert _classify(snapshot) == "TICK_IN_PROGRESS"


def test_stale_running_tick_and_stale_completed_heartbeat_allow_recovery():
    snapshot = _snapshot(kv={"autopilot_last_completed_tick": "2000-01-01T00:00:00+00:00"})
    snapshot["latest_tick"].update(
        status="RUNNING", started_at="2000-01-01T00:00:00+00:00", completed_at=None,
    )
    assert _classify(snapshot) == "STALE_HEARTBEAT"


def test_invalid_tick_state_is_not_reported_healthy():
    snapshot = _snapshot()
    snapshot["latest_tick"]["payload"] = []

    assert _classify(snapshot) == "TICK_STATE_UNAVAILABLE"


def test_live_mode_is_required_and_hold_does_not_imply_failure():
    not_live = _snapshot(kv={
        "autopilot_state": {"running": True, "mode": "paper"},
    })
    hold = _snapshot(kv={
        "profitstream_scan": {
            "actions": {"BUY": 0, "HOLD": 4},
            "market_allowed": True,
            "breadth": {"allowed": True},
        },
    })

    assert _classify(not_live) == "SERVICE_MISCONFIGURED"
    assert _classify(hold) == "COMPLETED_TICK_NO_BUY"


def test_risk_loop_failure_is_reported_independently():
    snapshot = _snapshot(kv={
        "risk_loop_status": {"success": False, "errors": ["risk iteration failed"]},
    })

    assert _classify(snapshot) == "RISK_LOOP_FAILURE"


def test_watchdog_reads_the_explicit_database_without_mutating_it(tmp_path):
    selected = tmp_path / "live.db"
    other = tmp_path / "paper.db"
    schema = (
        "CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE tick_runs(status TEXT, payload TEXT, completed_at TEXT, started_at TEXT)",
    )
    for path, state in ((selected, "live"), (other, "paper")):
        with sqlite3.connect(path) as connection:
            for statement in schema:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO kv(key,value) VALUES('autopilot_state',?)",
                (json.dumps({"running": True, "mode": state}),),
            )
            connection.execute(
                "INSERT INTO tick_runs(status,payload,completed_at,started_at) VALUES(?,?,?,?)",
                ("BLOCKED", json.dumps({"errors": [], "reasons": []}), _HEARTBEAT, _HEARTBEAT),
            )

    before = selected.read_bytes()
    result = read_watchdog_snapshot(selected)

    assert result["kv"]["autopilot_state"]["mode"] == "live"
    assert selected.read_bytes() == before


def test_watchdog_does_not_create_or_migrate_a_missing_database(tmp_path):
    missing = tmp_path / "missing.db"

    try:
        read_watchdog_snapshot(missing)
    except (FileNotFoundError, WatchdogStateUnavailable):
        pass
    else:
        raise AssertionError("missing database must be reported unavailable")

    assert not missing.exists()


def test_watchdog_reports_database_read_failure(tmp_path):
    damaged = tmp_path / "damaged.db"
    damaged.write_bytes(b"not a sqlite database")

    try:
        read_watchdog_snapshot(damaged)
    except WatchdogStateUnavailable:
        pass
    else:
        raise AssertionError("unreadable database must be reported unavailable")


def test_database_path_uses_the_service_environment_file(tmp_path, monkeypatch):
    data_dir = tmp_path / "cache"
    env_file = tmp_path / "service.env"
    env_file.write_text(f"TRADING_MODE=live\nDATA_CACHE_DIR={data_dir}\n", encoding="utf-8")
    for name in ("DATA_CACHE_DIR", "TRADING_MODE", "LIVE_MODE", "PAPER_TRADING", "DRY_RUN"):
        monkeypatch.delenv(name, raising=False)

    assert effective_database_path(str(env_file)) == (data_dir / "trading.db").resolve()
