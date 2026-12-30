from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import urllib.parse
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.check_live_buy_readiness as readiness
from app.config import Settings
from app.storage.db import (
    LIVE_BUY_RECONCILIATION_LOCK,
    Storage,
    managed_position_lock_name,
)
from scripts import operator_control_attestation as attestation
from scripts.check_live_buy_readiness import (
    BLOCKED,
    MANDATORY_CHECKS,
    READY,
    UNKNOWN,
    Check,
    ReadinessReport,
    collect_exchange_evidence,
    entry_signal_blockers,
    evaluate_readiness,
    main,
    read_only_kv_snapshot,
    read_only_state_snapshot,
    render_report,
)


def _settings(**overrides):
    values = dict(
        _env_file=None,
        live_mode=True,
        paper_trading=False,
        dry_run=False,
        live_buys_enabled=True,
        binance_api_key="test-key-not-real",
        binance_api_secret="test-secret-not-real",
    )
    values.update(overrides)
    return Settings(**values)


class FakeClient:
    """Read-only exchange double; records every call it receives."""

    def __init__(self, *, balances=None, prices=None, open_orders=None, can_trade=True,
                 account_error=None, orders_error=None):
        self.balances = balances if balances is not None else [
            {"asset": "USDT", "free": "500", "locked": "0"},
            {"asset": "BTC", "free": "0.01", "locked": "0"},
        ]
        self.prices = prices if prices is not None else {"BTCUSDT": Decimal("50000")}
        self.orders = open_orders if open_orders is not None else []
        self.can_trade = can_trade
        self.account_error = account_error
        self.orders_error = orders_error
        self.calls: list[str] = []

    async def account(self):
        self.calls.append("account")
        if self.account_error:
            raise self.account_error
        return {"canTrade": self.can_trade, "accountType": "SPOT", "balances": self.balances}

    async def ticker_price(self, symbol):
        self.calls.append(f"ticker_price:{symbol}")
        if symbol not in self.prices:
            raise RuntimeError("symbol not listed")
        return self.prices[symbol]

    async def open_orders(self, symbol=None):
        self.calls.append("open_orders")
        if self.orders_error:
            raise self.orders_error
        return self.orders


def _seed_clean(store: Storage) -> None:
    now = time.time()
    store.kv_set("autopilot_state", {"running": True, "mode": "live", "starting_balance_usdt": "1000"})
    for key in ("drawdown_halt", "emergency_halt", "tick_protection"):
        store.kv_set(key, {"active": False})
    store.kv_set("entry_status", {"entry_halted": False, "reasons": []})
    store.kv_set("risk_loop_status", {"success": True, "errors": []})
    store.kv_set("risk_loop_last_run", now)
    store.kv_set("profitstream_scan", {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "actions": {"BUY": 1}, "qualified_buy_candidates": 1,
        "highest_score": 90, "score_threshold": 80,
        "market_allowed": True, "breadth": {"allowed": True},
    })
    store.open_position(symbol="BTCUSDT", mode="live", qty=0.01, entry_price=40000.0, agents=["a"])


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "trading.db"
    store = Storage(path)
    _seed_clean(store)
    assert not Path(f"{path}-wal").exists()
    _integrity_backup(tmp_path)
    return store, path


@pytest.fixture
def control_file(tmp_path):
    path = tmp_path / "control-state"
    path.write_bytes(b"allowed-v1\n")
    return path


def _symbol_filters(**entries):
    """Runtime SymbolFilters preloaded in memory: SYMBOL=(step, min_qty, min_notional)."""
    from app.exchange.filters import SymbolFilters

    loaded = SymbolFilters()
    for symbol, (step, min_qty, min_notional) in entries.items():
        loaded._info[symbol] = {
            "status": "TRADING", "step_size": Decimal(step),
            "min_qty": Decimal(min_qty), "min_notional": Decimal(min_notional),
        }
    loaded._loaded = True
    return loaded


_DEFAULT_FILTERS = object()
_DEFAULT_INTEGRITY = object()


def _integrity_backup(directory: Path, name: str = "integrity-backup.db", tables=None) -> Path:
    """A standalone, healthy backup file (rollback-journal mode, no sidecars)."""
    backup = directory / name
    if backup.exists():
        return backup
    with closing(sqlite3.connect(backup)) as connection:
        for table in tables if tables is not None else readiness._REQUIRED_TABLES:
            connection.execute(f"CREATE TABLE {table}(id INTEGER)")
        connection.execute("PRAGMA user_version=1")  # matches the live schema version
        connection.commit()
    return backup


async def _report(path, *, settings=None, client=None, service_state="active",
                  control=("allowed", None), exchange=True, service_pid=None, probe=None,
                  symbol_filters=_DEFAULT_FILTERS, integrity_db=_DEFAULT_INTEGRITY, live_wal=True):
    if integrity_db is _DEFAULT_INTEGRITY:
        integrity_db = _integrity_backup(path.parent)
    # A running service holds the WAL open, giving the checker a consistent WAL snapshot.
    with _live_wal(path) if live_wal else nullcontext():
        snapshot, error = read_only_state_snapshot(path, integrity_db)
    if symbol_filters is _DEFAULT_FILTERS:
        symbol_filters = _symbol_filters(BTCUSDT=("0.00001", "0.00001", "10"))
    evidence = (
        await collect_exchange_evidence(client or FakeClient(), symbol_filters) if exchange else None
    )
    return evaluate_readiness(
        settings or _settings(),
        snapshot,
        snapshot_error=error,
        service_state=service_state,
        operator_control=control[0],
        operator_control_error=control[1],
        **({"operator_control_source": control[2]} if len(control) > 2 else {}),
        exchange=evidence,
        service_pid=service_pid,
        process_probe=probe,
    )


def _status(report: ReadinessReport) -> dict[str, str]:
    return {check.name: check.status for check in report.checks}


def _detail(report: ReadinessReport, name: str) -> str:
    return next(check.detail for check in report.checks if check.name == name)


async def test_clean_state_is_ready(db):
    report = await _report(db[1])

    assert set(_status(report)) == set(MANDATORY_CHECKS)
    assert all(status == READY for status in _status(report).values()), render_report(report)
    assert report.authorization == READY
    assert report.recovery == "CLEAR"
    assert report.service == "ACTIVE"
    text = render_report(report)
    assert "does not start, resume, or authorize trading" in text
    assert "test-key-not-real" not in text and "test-secret-not-real" not in text


@pytest.mark.parametrize("stage", [None, "FILLS_PENDING", "FILLED_VERIFIED"])
async def test_recorded_intent_requires_terminal_exchange_verification(db, stage):
    store, path = db
    store.record_order_intent({
        "client_order_id": "recorded-check", "mode": "live", "symbol": "ETHUSDT",
        "side": "BUY", "qty": "1",
    })
    store.update_order_intent("recorded-check", "FILLED", {}, recorded=True)
    if stage is not None:
        store.upsert_fill_reconciliation({
            "client_order_id": "recorded-check", "mode": "live", "symbol": "ETHUSDT",
            "side": "BUY", "stage": stage,
        })

    report = await _report(path)

    assert _status(report)["order_intents"] == (READY if stage == "FILLED_VERIFIED" else BLOCKED)


@pytest.mark.parametrize("stage", [None, "FILLS_PENDING", "FILLED_VERIFIED"])
async def test_legacy_recorded_order_requires_exchange_verification(db, stage):
    store, path = db
    store.record_order(mode="live", symbol="ETHUSDT", side="SELL", qty=1,
                       price=100, client_order_id="legacy-order")
    if stage is not None:
        store.upsert_fill_reconciliation({
            "client_order_id": "legacy-order", "mode": "live", "symbol": "ETHUSDT",
            "side": "SELL", "stage": stage,
        })

    report = await _report(path)

    assert _status(report)["order_intents"] == (READY if stage == "FILLED_VERIFIED" else BLOCKED)
    assert bool(store.unresolved_order_intents("live")) is (stage != "FILLED_VERIFIED")


@pytest.mark.parametrize("side", [None, "BUY"])
async def test_legacy_recorded_order_rejects_missing_or_mismatched_side(db, side):
    store, path = db
    store.record_order(mode="live", symbol="ETHUSDT", side="SELL", qty=1,
                       price=100, client_order_id="legacy-side")
    store.upsert_fill_reconciliation({
        "client_order_id": "legacy-side", "mode": "live", "symbol": "ETHUSDT",
        "side": side, "stage": "FILLED_VERIFIED",
    })

    report = await _report(path)

    assert _status(report)["order_intents"] == BLOCKED
    assert store.unresolved_order_intents("live")


async def test_emergency_halt_blocks(db):
    store, path = db
    store.kv_set("emergency_halt", {"active": True, "level": "order_outcome_unknown", "reason": "verify coid"})

    report = await _report(path)

    assert report.authorization == BLOCKED
    assert _status(report)["halt:emergency_halt"] == BLOCKED
    assert "order_outcome_unknown" in _detail(report, "halt:emergency_halt")
    assert report.recovery == "RECOVERY_REQUIRED"


async def test_entries_disabled_blocks(db):
    store, path = db
    store.kv_set("entry_status", {"entry_halted": True, "reasons": ["drawdown_circuit_breaker"]})

    report = await _report(path)

    assert _status(report)["entry_status"] == BLOCKED
    assert "drawdown_circuit_breaker" in _detail(report, "entry_status")
    assert report.authorization == BLOCKED


async def test_unresolved_reconciliation_blocks(db):
    store, path = db
    store.mark_reconciliation_unresolved(mode="live", symbol="ETHUSDT", reason="exchange qty mismatch")

    report = await _report(path)

    assert _status(report)["reconciliation_records"] == BLOCKED
    assert "ETHUSDT" in _detail(report, "reconciliation_records")
    assert report.authorization == BLOCKED
    assert report.recovery == "RECOVERY_REQUIRED"


@pytest.mark.parametrize("status", ["SUBMITTING", "UNKNOWN", "NEW", "PARTIALLY_FILLED"])
async def test_unknown_or_unresolved_submitted_order_blocks(db, status):
    store, path = db
    store.record_order_intent({
        "client_order_id": "ctm-test-1", "mode": "live", "symbol": "ETHUSDT",
        "side": "BUY", "qty": "1",
    })
    store.update_order_intent("ctm-test-1", status, {})

    report = await _report(path)

    assert _status(report)["order_intents"] == BLOCKED
    assert "ctm-test-1" in _detail(report, "order_intents")
    assert report.authorization == BLOCKED


async def test_order_outcome_unknown_marker_blocks(db):
    store, path = db
    store.kv_set("order_outcome_unknown", {"symbol": "ETHUSDT", "side": "BUY", "client_order_id": "ctm-x"})

    report = await _report(path)

    assert _status(report)["order_intents"] == BLOCKED
    assert "ctm-x" in _detail(report, "order_intents")


async def test_position_quarantine_blocks(db):
    store, path = db
    name = managed_position_lock_name("BTCUSDT")
    assert store.try_acquire_lock(name, ttl_seconds=60, owner="test-owner")
    store.quarantine_managed_position(name, "test-owner", reason="risk SELL outcome unresolved")

    report = await _report(path)

    assert _status(report)["position_quarantine"] == BLOCKED
    assert "risk SELL outcome unresolved" in _detail(report, "position_quarantine")
    assert report.recovery == "RECOVERY_REQUIRED"


async def test_reconciliation_lock_with_non_pid_owner_is_unknown(db):
    store, path = db
    assert store.try_acquire_lock(LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=60, owner="other-owner")

    report = await _report(path)

    assert _status(report)["reconciliation_lock"] == UNKNOWN
    assert "never takes the lock over" in _detail(report, "reconciliation_lock")
    assert report.authorization == UNKNOWN


async def test_unhealthy_risk_loop_blocks(db):
    store, path = db
    store.kv_set("risk_loop_status", {"success": False, "errors": [{"stage": "risk_iteration"}]})

    report = await _report(path)

    assert _status(report)["risk_loop"] == BLOCKED
    assert report.authorization == BLOCKED


async def test_stale_heartbeat_blocks_and_missing_heartbeat_is_unknown(db):
    store, path = db
    store.kv_set("risk_loop_last_run", time.time() - 3600)
    stale = await _report(path)
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM kv WHERE key='risk_loop_last_run'")
    missing = await _report(path)

    assert _status(stale)["risk_loop"] == BLOCKED
    assert "stale" in _detail(stale, "risk_loop")
    assert _status(missing)["risk_loop"] == UNKNOWN
    assert missing.authorization == UNKNOWN


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("risk_loop_last_run", "not-a-time"),
        ("risk_loop_last_run", True),
        ("risk_loop_last_run", float("nan")),
        ("risk_loop_last_run", time.time() + 3600),
        ("risk_loop_status", {"success": "yes"}),
        ("risk_loop_status", ["success"]),
    ],
)
async def test_malformed_or_contradictory_heartbeat_is_unknown(db, key, value):
    store, path = db
    store.kv_set(key, value)

    report = await _report(path)

    assert _status(report)["risk_loop"] == UNKNOWN
    assert report.authorization != READY


async def test_intentional_operator_stop_is_not_reported_as_runtime_failure(db):
    store, path = db
    store.kv_set("risk_loop_last_run", time.time() - 86400)

    report = await _report(path, service_state="inactive", control=("stopped", None))

    assert report.service == "INACTIVE (intentional operator stop)"
    assert report.operator_control == "stopped"
    assert _status(report)["operator_control"] == BLOCKED
    assert "intentional" in _detail(report, "operator_control")
    blocked = {name for name, status in _status(report).items() if status == BLOCKED}
    assert blocked == {"operator_control"}
    assert _status(report)["service_runtime"] == UNKNOWN
    assert _status(report)["risk_loop"] == UNKNOWN
    assert report.authorization == BLOCKED
    assert report.recovery == "CLEAR"


async def test_inactive_service_without_operator_stop_is_unknown_not_blocked(db):
    report = await _report(db[1], service_state="inactive")

    assert report.service == "INACTIVE"
    assert BLOCKED not in _status(report).values()
    assert report.authorization == UNKNOWN


async def test_service_running_does_not_imply_authorization(db):
    store, path = db
    store.kv_set("tick_protection", {"active": True, "reason": "tick stalled"})

    report = await _report(path, service_state="active")
    text = render_report(report)

    assert report.service == "ACTIVE"
    assert _status(report)["service_runtime"] == READY
    assert report.authorization == BLOCKED
    assert text.splitlines()[0] == "LIVE BUY authorization readiness: BLOCKED"
    assert "Service runtime: ACTIVE" in text


async def test_missing_usdt_balance_blocks(db):
    client = FakeClient(balances=[{"asset": "BTC", "free": "0.01", "locked": "0"}])

    report = await _report(db[1], client=client)

    assert _status(report)["financial_snapshot"] == BLOCKED
    assert "USDT balance is missing" in _detail(report, "financial_snapshot")
    assert _status(report)["available_funds"] == UNKNOWN
    assert report.authorization == BLOCKED


async def test_unpriceable_nonzero_holding_is_unknown(db):
    client = FakeClient(balances=[
        {"asset": "USDT", "free": "500", "locked": "0"},
        {"asset": "BTC", "free": "0.01", "locked": "0"},
        {"asset": "XYZ", "free": "3", "locked": "0"},
    ])

    report = await _report(db[1], client=client)

    assert _status(report)["financial_snapshot"] == UNKNOWN
    assert "XYZUSDT" in _detail(report, "financial_snapshot")
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-1", "abc"])
async def test_non_finite_or_invalid_financial_values_are_unknown(db, bad):
    client = FakeClient(balances=[
        {"asset": "USDT", "free": bad, "locked": "0"},
        {"asset": "BTC", "free": "0.01", "locked": "0"},
    ])

    report = await _report(db[1], client=client)

    assert _status(report)["financial_snapshot"] == UNKNOWN
    assert report.authorization != READY


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        (FakeClient(balances=[
            {"asset": "USDT", "free": "0", "locked": "500"},
            {"asset": "BTC", "free": "0.01", "locked": "0"},
        ]), "no free USDT"),
        (FakeClient(balances=[
            {"asset": "USDT", "free": "100", "locked": "0"},
            {"asset": "BTC", "free": "0.018", "locked": "0"},
        ]), "long exposure"),
        (FakeClient(can_trade=False), "cannot trade"),
    ],
)
async def test_invalid_funds_or_sizing_blocks(db, client, expected):
    report = await _report(db[1], client=client)

    assert _status(report)["available_funds"] == BLOCKED
    assert expected in _detail(report, "available_funds")


async def test_position_limit_violation_blocks_and_mode_dependent_cap_is_unknown(db):
    at_cap = await _report(db[1], settings=_settings(max_open_positions=1))
    mode_dependent = await _report(
        db[1],
        settings=_settings(rollback_max_open_positions=1, aggressive_max_open_positions=2),
    )

    assert _status(at_cap)["position_limits"] == BLOCKED
    assert at_cap.authorization == BLOCKED
    assert _status(mode_dependent)["position_limits"] == UNKNOWN
    assert "depending on aggressive mode" in _detail(mode_dependent, "position_limits")


async def test_local_position_without_exchange_balance_blocks(db):
    client = FakeClient(balances=[{"asset": "USDT", "free": "1000", "locked": "0"}])

    report = await _report(db[1], client=client)

    assert _status(report)["exchange_position_balances"] == BLOCKED
    assert "BTCUSDT" in _detail(report, "exchange_position_balances")


async def test_unexpected_open_order_blocks(db):
    client = FakeClient(open_orders=[{
        "symbol": "ETHUSDT", "clientOrderId": "manual-1", "side": "BUY",
        "type": "LIMIT", "status": "NEW", "origQty": "1",
    }])

    report = await _report(db[1], client=client)

    assert _status(report)["open_orders"] == BLOCKED
    assert "ETHUSDT" in _detail(report, "open_orders")


@pytest.mark.parametrize("stop_present, expected", [(True, READY), (False, BLOCKED)])
async def test_expected_protective_stop_is_required_when_native_stops_enabled(
    db, stop_present, expected
):
    from app.trading.protective_stops import stop_coid

    snapshot, _ = read_only_state_snapshot(db[1])
    position = snapshot["live_positions"][0]
    orders = [{
        "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS", "status": "NEW",
        "origQty": "0.01", "stopPrice": "1",
        "clientOrderId": stop_coid("pstop-", "BTCUSDT", str(position["entry_ts"])),
    }] if stop_present else []
    settings = _settings(
        exchange_native_stops_enabled=True, exchange_native_stops_canary_symbols="BTCUSDT"
    )

    report = await _report(db[1], settings=settings, client=FakeClient(open_orders=orders))

    assert _status(report)["open_orders"] == expected
    if not stop_present:
        assert "protective stop" in _detail(report, "open_orders")


async def test_undercovered_protective_stop_blocks_live_buy_readiness(db):
    from app.trading.protective_stops import stop_coid

    snapshot, _ = read_only_state_snapshot(db[1])
    position = snapshot["live_positions"][0]
    order = {
        "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS", "status": "NEW",
        "origQty": "0.005", "executedQty": "0", "stopPrice": "1",
        "clientOrderId": stop_coid("pstop-", "BTCUSDT", str(position["entry_ts"])),
    }
    settings = _settings(
        exchange_native_stops_enabled=True, exchange_native_stops_canary_symbols="BTCUSDT"
    )

    report = await _report(db[1], settings=settings, client=FakeClient(open_orders=[order]))

    assert _status(report)["open_orders"] == BLOCKED
    assert "protective stop" in _detail(report, "open_orders")


@pytest.mark.parametrize("failure", ["account", "orders", "malformed"])
async def test_exchange_evidence_failures_are_unknown(db, failure):
    client = {
        "account": FakeClient(account_error=RuntimeError("boom")),
        "orders": FakeClient(orders_error=RuntimeError("boom")),
        "malformed": FakeClient(open_orders={"not": "a list"}),
    }[failure]

    report = await _report(db[1], client=client)

    assert report.authorization == UNKNOWN
    assert BLOCKED not in _status(report).values()


async def test_without_exchange_verification_result_is_unknown(db):
    report = await _report(db[1], exchange=False)

    for name in ("financial_snapshot", "available_funds", "exchange_position_balances", "open_orders"):
        assert _status(report)[name] == UNKNOWN
    assert report.authorization == UNKNOWN


async def test_database_read_failures_are_unknown(tmp_path):
    missing = tmp_path / "missing.db"
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"this is not sqlite" * 100)

    for path in (missing, garbage):
        report = await _report(path, live_wal=False)
        assert _status(report)["database"] == UNKNOWN
        assert report.authorization == UNKNOWN
        assert BLOCKED not in _status(report).values()
    assert not missing.exists()


async def test_wal_present_is_unknown_without_touching_files(db):
    _store, path = db
    wal = Path(f"{path}-wal")
    wal.write_bytes(b"uncheckpointed")
    before = path.read_bytes()

    report = await _report(path, live_wal=False)

    assert _status(report)["database"] == UNKNOWN
    assert "WAL" in _detail(report, "database")
    assert path.read_bytes() == before and wal.read_bytes() == b"uncheckpointed"


@pytest.mark.parametrize(
    ("mutate", "check"),
    [
        ("DELETE FROM kv WHERE key='drawdown_halt'", "halt:drawdown_halt"),
        ("UPDATE kv SET value='{\"active\": \"false\"}' WHERE key='emergency_halt'", "halt:emergency_halt"),
        ("UPDATE kv SET value='{}' WHERE key='tick_protection'", "halt:tick_protection"),
        ("DELETE FROM kv WHERE key='entry_status'", "entry_status"),
        ("UPDATE kv SET value='{\"reasons\": []}' WHERE key='entry_status'", "entry_status"),
        ("DELETE FROM kv WHERE key='autopilot_state'", "autopilot_state"),
        ("UPDATE kv SET value='{not json' WHERE key='emergency_halt'", "database"),
        ("INSERT INTO kv(key,value) VALUES('lock:live_buy_reconciliation','[]')", "reconciliation_lock"),
        ("INSERT INTO kv(key,value) VALUES('lock:managed_position:live:BTCUSDT','{\"owner\":\"x\"}')",
         "position_quarantine"),
        ("INSERT INTO kv(key,value) VALUES('ml_gate_unavailable','\"yes\"')", "failure_markers"),
        ("DROP TABLE reconciliation_states", "database"),
    ],
)
async def test_missing_or_corrupt_state_is_unknown(db, mutate, check):
    _store, path = db
    with sqlite3.connect(path) as connection:
        connection.execute(mutate)

    report = await _report(path)

    assert _status(report)[check] == UNKNOWN, render_report(report)
    assert report.authorization == UNKNOWN


async def test_multiple_simultaneous_blockers_are_all_reported(db):
    store, path = db
    store.kv_set("emergency_halt", {"active": True, "reason": "halted"})
    store.kv_set("entry_status", {"entry_halted": True, "reasons": ["x"]})
    store.mark_reconciliation_unresolved(mode="live", symbol="ETHUSDT", reason="r")
    name = managed_position_lock_name("BTCUSDT")
    assert store.try_acquire_lock(name, ttl_seconds=60, owner="o")
    store.quarantine_managed_position(name, "o", reason="q")
    store.kv_set("risk_loop_last_run", "corrupt")

    report = await _report(path, settings=_settings(live_buys_enabled=False))

    blocked = {name for name, status in _status(report).items() if status == BLOCKED}
    assert {
        "configuration", "halt:emergency_halt", "entry_status",
        "reconciliation_records", "position_quarantine",
    } <= blocked
    assert _status(report)["risk_loop"] == UNKNOWN
    assert report.authorization == BLOCKED
    assert "LIVE_BUYS_ENABLED is false" in _detail(report, "configuration")


async def test_unknown_or_missing_mandatory_check_never_results_in_ready(db):
    ready = await _report(db[1])
    assert ready.authorization == READY

    for index, check in enumerate(ready.checks):
        checks = list(ready.checks)
        checks[index] = Check(check.name, UNKNOWN, "unverifiable")
        assert ReadinessReport(checks, "active", "allowed").authorization == UNKNOWN
        without = [c for c in ready.checks if c.name != check.name]
        assert ReadinessReport(without, "active", "allowed").authorization == UNKNOWN


async def test_operator_control_file_states(tmp_path, db):
    control = tmp_path / "control"
    cases = {
        b"allowed-v1\n": READY, b"stopped-v1\n": BLOCKED,
        b"allowed\n": UNKNOWN, b"": UNKNOWN,
    }
    for content, expected in cases.items():
        control.write_bytes(content)
        report = await _report(db[1], control=readiness.read_operator_control(control))
        assert _status(report)["operator_control"] == expected
    control.write_bytes(b"allowed-v1\n")
    Path(f"{control}.pending").write_bytes(b"pending-v1\n")
    report = await _report(db[1], control=readiness.read_operator_control(control))
    assert _status(report)["operator_control"] == UNKNOWN
    missing = readiness.read_operator_control(tmp_path / "absent")
    assert missing[0] is None and "missing" in missing[1]


def _deny_control_reads(monkeypatch, control: Path) -> None:
    real = Path.read_bytes

    def read_bytes(self):
        if self == control:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


@pytest.fixture
def trusted_uid(monkeypatch):
    """Tests cannot create root-owned files; treat the current user as the trusted authority."""
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.getuid())


@pytest.fixture
def unreadable_control(monkeypatch, tmp_path):
    control = tmp_path / "control-state"
    control.write_bytes(b"allowed-v1\n")
    _deny_control_reads(monkeypatch, control)
    return control


def _write_attestation(directory: Path, state="allowed", age=0.0) -> Path:
    directory.mkdir(exist_ok=True)
    os.chmod(directory, 0o755)
    path = directory / "operator-control.v1"
    path.write_bytes(attestation.render(state, time.time() - age))
    os.chmod(path, 0o644)
    return path


async def test_unreadable_control_without_attestation_is_unknown_with_full_error(
    unreadable_control, tmp_path, db
):
    value, error, source = readiness.resolve_operator_control(unreadable_control, tmp_path / "none")
    report = await _report(db[1], control=(value, error, source))

    assert value is None and source == "none"
    assert "PermissionError" in error and "Permission denied" in error
    assert "no valid root attestation" in error
    assert _status(report)["operator_control"] == UNKNOWN
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize("state, expected", [("allowed", READY), ("stopped", BLOCKED)])
async def test_valid_attestation_is_labelled_as_not_the_authoritative_file(
    unreadable_control, trusted_uid, tmp_path, db, state, expected
):
    path = _write_attestation(tmp_path / "att", state, age=10)

    value, error, source = readiness.resolve_operator_control(unreadable_control, path)
    report = await _report(db[1], control=(value, error, source))

    assert (value, error) == (state, None)
    detail = _detail(report, "operator_control")
    assert "root attestation issued" in detail and "not readable by this process" in detail
    assert "authoritative" not in detail
    assert _status(report)["operator_control"] == expected
    assert report.authorization == expected


async def test_readable_control_file_is_labelled_authoritative(tmp_path, db):
    control = tmp_path / "control-state"
    control.write_bytes(b"allowed-v1\n")

    value, error, source = readiness.resolve_operator_control(control, None)
    report = await _report(db[1], control=(value, error, source))

    assert (value, error) == ("allowed", None)
    assert "authoritative watchdog control file" in _detail(report, "operator_control")
    assert report.authorization == READY


@pytest.mark.parametrize(
    "case",
    [
        "missing", "malformed_order", "malformed_state", "extra_line", "non_ascii", "stale",
        "future", "not_root_owned", "group_writable", "dir_writable", "symlink", "oversized",
    ],
)
async def test_missing_malformed_stale_or_untrusted_attestation_never_yields_ready(
    monkeypatch, unreadable_control, trusted_uid, tmp_path, db, case
):
    now = time.time()
    good = attestation.render("allowed", now)
    data, mode, dir_mode = good, 0o644, 0o755
    if case == "malformed_order":
        data = b"state=allowed\nversion=1\nissued_at=%d\n" % now
    elif case == "malformed_state":
        data = good.replace(b"allowed", b"allow")
    elif case == "extra_line":
        data = good + b"extra=1\n"
    elif case == "non_ascii":
        data = good.replace(b"allowed", "allowéd".encode())
    elif case == "stale":
        data = attestation.render("allowed", now - 120)
    elif case == "future":
        data = attestation.render("allowed", now + 3600)
    elif case == "group_writable":
        mode = 0o664
    elif case == "dir_writable":
        dir_mode = 0o777
    elif case == "oversized":
        data = good + b"#" * 1000
    directory = tmp_path / "att"
    directory.mkdir()
    os.chmod(directory, dir_mode)
    path = directory / "operator-control.v1"
    if case == "symlink":
        real = tmp_path / "real"
        real.write_bytes(good)
        os.chmod(real, 0o644)
        path.symlink_to(real)
    elif case != "missing":
        path.write_bytes(data)
        os.chmod(path, mode)
    if case == "not_root_owned":
        monkeypatch.setattr(attestation, "TRUSTED_UID", os.getuid() + 1)

    value, error, source = readiness.resolve_operator_control(unreadable_control, path, now=now)
    report = await _report(db[1], control=(value, error, source))

    assert value is None and "no valid root attestation" in error
    assert _status(report)["operator_control"] == UNKNOWN
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize("race", ["file_swap", "file_chmod", "directory_swap"])
def test_attestation_rejects_changes_between_stat_and_open(monkeypatch, trusted_uid, tmp_path, race):
    directory = tmp_path / "att"
    path = _write_attestation(directory)
    if race == "file_swap":
        replacement = directory / "replacement"
        replacement.write_bytes(attestation.render("allowed", time.time()))
        replacement.chmod(0o644)
    elif race == "directory_swap":
        replacement = tmp_path / "replacement"
        _write_attestation(replacement)

    real_open = os.open
    triggered = False

    def raced_open(target, flags, *args, **kwargs):
        nonlocal triggered
        if not triggered and (
            (race == "directory_swap" and target == directory)
            or (race != "directory_swap" and target == path.name and "dir_fd" in kwargs)
        ):
            triggered = True
            if race == "directory_swap":
                directory.rename(tmp_path / "old-att")
                replacement.rename(directory)
            elif race == "file_swap":
                os.replace(replacement, path)
            else:
                path.chmod(0o666)
        return real_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(attestation.os, "open", raced_open)
    value, error = attestation.verify(path)

    assert triggered
    assert value is None
    assert "changed" in error or "writable" in error


def test_attestation_rejects_symlink_substitution_after_stat(monkeypatch, trusted_uid, tmp_path):
    path = _write_attestation(tmp_path / "att", "stopped")
    replacement = tmp_path / "replacement"
    replacement.write_bytes(attestation.render("allowed", time.time()))
    real_open = os.open
    triggered = False

    def raced_open(target, flags, *args, **kwargs):
        nonlocal triggered
        if target == path.name and "dir_fd" in kwargs:
            triggered = True
            path.unlink()
            path.symlink_to(replacement)
        return real_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(attestation.os, "open", raced_open)
    value, error = attestation.verify(path)

    assert triggered and value is None and error


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_attestation_checks_opened_descriptor_ownership(monkeypatch, trusted_uid, tmp_path, kind):
    path = _write_attestation(tmp_path / "att")
    real_fstat = os.fstat

    def untrusted_fstat(fd):
        info = real_fstat(fd)
        if (kind == "file" and stat.S_ISREG(info.st_mode)) or (
            kind == "directory" and stat.S_ISDIR(info.st_mode)
        ):
            return SimpleNamespace(st_mode=info.st_mode, st_uid=attestation.TRUSTED_UID + 1)
        return info

    monkeypatch.setattr(attestation.os, "fstat", untrusted_fstat)
    value, error = attestation.verify(path)

    assert value is None and "not owned by root" in error


@pytest.mark.parametrize(
    ("issued", "accepted"),
    [(940, True), (939, False), (1005, True), (1006, False)],
)
def test_attestation_timestamp_boundaries(trusted_uid, tmp_path, issued, accepted):
    path = _write_attestation(tmp_path / "att")
    path.write_bytes(attestation.render("allowed", issued))

    value, error = attestation.verify(path, now=1000)

    assert (value is not None) is accepted
    assert (error is None) is accepted


def test_attestation_rejects_fifo_without_blocking(trusted_uid, tmp_path):
    directory = tmp_path / "att"
    directory.mkdir(mode=0o755)
    path = directory / "operator-control.v1"
    os.mkfifo(path)

    value, error = attestation.verify(path)

    assert value is None and "not a regular file" in error


def test_attestation_reads_opened_inode_after_path_replacement(monkeypatch, trusted_uid, tmp_path):
    path = _write_attestation(tmp_path / "att", "stopped")
    replacement = path.with_name("replacement")
    replacement.write_bytes(attestation.render("allowed", time.time()))
    replacement.chmod(0o644)
    real_read = os.read
    triggered = False

    def raced_read(fd, size):
        nonlocal triggered
        if not triggered:
            triggered = True
            os.replace(replacement, path)
        return real_read(fd, size)

    monkeypatch.setattr(attestation.os, "read", raced_read)
    value, error = attestation.verify(path)

    assert triggered
    assert value is None or value[0] == "stopped"
    assert value is not None or error


@pytest.mark.parametrize(
    ("control_bytes", "attested"),
    [
        (b"stopped-v1\n", "allowed"),
        (b"allowed-v1\n", "stopped"),
        (b"garbage\n", "allowed"),
        ("pending", "allowed"),
    ],
)
async def test_contradictory_or_invalid_control_file_beats_attestation(
    trusted_uid, tmp_path, db, control_bytes, attested
):
    control = tmp_path / "control-state"
    if control_bytes == "pending":
        control.write_bytes(b"allowed-v1\n")
        Path(f"{control}.pending").write_bytes(b"pending-v1\n")
    else:
        control.write_bytes(control_bytes)
    path = _write_attestation(tmp_path / "att", attested)

    value, error, source = readiness.resolve_operator_control(control, path)
    report = await _report(db[1], control=(value, error, source))

    if control_bytes == b"stopped-v1\n" or control_bytes == b"allowed-v1\n":
        assert "root attestation says" in error
    assert value is None
    assert _status(report)["operator_control"] == UNKNOWN
    assert report.authorization == UNKNOWN


async def test_stale_attestation_is_ignored_when_control_file_is_readable(trusted_uid, tmp_path, db):
    control = tmp_path / "control-state"
    control.write_bytes(b"allowed-v1\n")
    path = _write_attestation(tmp_path / "att", "stopped", age=3600)

    value, error, source = readiness.resolve_operator_control(control, path)

    assert (value, error, source) == ("allowed", None, "authoritative watchdog control file")


def test_issue_writes_a_fresh_root_attestation_that_verifies(trusted_uid, tmp_path):
    control = tmp_path / "control-state"
    control.write_bytes(b"stopped-v1\n")
    output = tmp_path / "run" / "operator-control.v1"

    assert attestation.issue(control, output) == "stopped"

    assert oct(output.stat().st_mode & 0o777) == "0o644"
    assert not list(output.parent.glob("*.tmp"))
    verified, error = attestation.verify(output)
    assert error is None and verified[0] == "stopped"


@pytest.mark.parametrize("case", ["pending", "symlink", "invalid", "missing", "not_root"])
def test_issue_refuses_unless_control_state_is_valid_and_caller_is_root(
    monkeypatch, trusted_uid, tmp_path, case
):
    control = tmp_path / "control-state"
    control.write_bytes(b"allowed-v1\n")
    output = tmp_path / "run" / "operator-control.v1"
    if case == "pending":
        Path(f"{control}.pending").write_bytes(b"x")
    elif case == "symlink":
        control.rename(tmp_path / "real")
        control.symlink_to(tmp_path / "real")
    elif case == "invalid":
        control.write_bytes(b"allowed\n")
    elif case == "missing":
        control.unlink()
    else:
        monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid() + 1)

    with pytest.raises(attestation.AttestationError):
        attestation.issue(control, output)

    assert not output.exists()


async def test_live_database_is_never_integrity_scanned(monkeypatch, db):
    _store, path = db
    seen: list[tuple[str, str]] = []
    connect = sqlite3.connect

    def recording_connect(target, *args, **kwargs):
        connection = connect(target, *args, **kwargs)
        if str(target).startswith("file:"):
            opened = os.stat(urllib.parse.unquote(urllib.parse.urlsplit(str(target)).path))
            label = (opened.st_dev, opened.st_ino)  # the inode SQLite actually holds
        else:
            label = str(target)
        connection.set_trace_callback(lambda statement: seen.append((label, statement)))
        return connection

    monkeypatch.setattr(readiness.sqlite3, "connect", recording_connect)
    without = await _report(path, integrity_db=None)
    assert not any("quick_check" in statement for _target, statement in seen)
    assert _status(without)["database"] == UNKNOWN
    assert "integrity not verified" in _detail(without, "database")
    assert without.authorization == UNKNOWN

    backup = _integrity_backup(path.parent)
    seen.clear()
    with_backup = await _report(path, integrity_db=backup)
    scans = [target for target, statement in seen if "quick_check" in statement]
    backup_stat, live_stat = os.stat(backup), os.stat(path)
    assert scans and all(target == (backup_stat.st_dev, backup_stat.st_ino) for target in scans)
    assert (live_stat.st_dev, live_stat.st_ino) not in scans
    assert with_backup.authorization == READY


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("live_itself", "is the live database"),
        ("sidecar", "sidecar files"),
        ("stale", "older than"),
        ("missing_tables", "missing required tables"),
        ("not_a_database", "file is not a database"),
    ],
)
async def test_unusable_integrity_backup_is_unknown(db, case, expected):
    _store, path = db
    backup = _integrity_backup(path.parent)
    if case == "live_itself":
        backup = path
    elif case == "sidecar":
        Path(f"{backup}-wal").write_bytes(b"")
    elif case == "stale":
        old = time.time() - 48 * 3600
        os.utime(backup, (old, old))
    elif case == "missing_tables":
        backup = _integrity_backup(path.parent, "partial.db", tables=["kv"])
    else:
        backup = path.parent / "garbage.db"
        backup.write_bytes(b"not a database" * 1000)

    report = await _report(path, integrity_db=backup)

    assert _status(report)["database"] == UNKNOWN
    assert expected in _detail(report, "database")
    assert report.authorization != READY


async def test_failed_quick_check_result_is_not_ready(monkeypatch, db):
    monkeypatch.setattr(
        readiness, "read_integrity_check",
        lambda live, backup, version=None: (["row 7 missing from index x"], None, "b.db"),
    )

    report = await _report(db[1])

    assert _status(report)["database"] == UNKNOWN
    assert "row 7 missing from index x" in _detail(report, "database")
    assert report.authorization != READY


def test_snapshot_error_keeps_sqlite_message(monkeypatch, db):
    def fail(_path):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(readiness, "_snapshot_connection", fail)

    snapshot, error = read_only_state_snapshot(db[1])

    assert snapshot is None
    assert "DatabaseError" in error and "database disk image is malformed" in error


def test_snapshot_reads_live_state_after_backup_scan(monkeypatch, db):
    store, path = db
    store.kv_set("autopilot_last_completed_tick", "before")

    def scan(_live, _backup, _version):
        store.kv_set("autopilot_last_completed_tick", "after")
        return ["ok"], None, "backup.db"

    monkeypatch.setattr(readiness, "read_integrity_check", scan)
    with store.keep_wal_available():
        snapshot, error = read_only_state_snapshot(path, path.parent / "backup.db")
        assert error is None
        assert snapshot["read_mode"] == "wal-snapshot"
        assert snapshot["kv"]["autopilot_last_completed_tick"] == "after"
        assert snapshot["quick_check"] == ["ok"]

    snapshot, error = read_only_state_snapshot(path)
    assert error is None
    assert snapshot["read_mode"] == "immutable"

def test_main_reports_integrity_and_uses_root_attestation(monkeypatch, capsys, tmp_path, trusted_uid):
    store = Storage(tmp_path / "trading.db")
    _seed_clean(store)
    control = tmp_path / "control-state"
    control.write_bytes(b"allowed-v1\n")
    backup = _integrity_backup(tmp_path)
    monkeypatch.setattr(readiness, "get_settings", lambda: _settings(data_cache_dir=tmp_path))
    _deny_control_reads(monkeypatch, control)
    base = ["--service-state", "active", "--watchdog-control-file", str(control)]
    anchor = sqlite3.connect(tmp_path / "trading.db", isolation_level=None)  # service-like WAL holder
    anchor.execute("SELECT count(*) FROM kv").fetchone()

    assert main(base) == 2
    output = capsys.readouterr().out
    assert "[UNKNOWN] database: integrity not verified" in output
    assert "[UNKNOWN] operator_control" in output and "PermissionError" in output

    att = _write_attestation(tmp_path / "att", "allowed")
    assert main([*base, "--integrity-db", str(backup), "--operator-control-attestation", str(att)]) == 2
    output = capsys.readouterr().out
    assert "[READY] database" in output and "[READY] operator_control" in output
    assert output.startswith("LIVE BUY authorization readiness: UNKNOWN")  # exchange unverified
    anchor.close()


def test_documented_backup_output_passes_the_integrity_check(db):
    from scripts.backup_trading_db import backup_database

    backup = db[1].parent / "bk" / "trading.db"
    backup_database(db[1], backup, timeout=5, max_seconds=30)

    rows, error, source = readiness.read_integrity_check(db[1], backup, 1)

    assert (rows, error) == (["ok"], None)
    assert "trading.db" in source


def test_backup_with_other_schema_version_is_rejected(tmp_path, db):
    backup = _integrity_backup(tmp_path, "other.db")

    rows, error, _ = readiness.read_integrity_check(db[1], backup, 7)

    assert rows is None and "user_version" in error


@pytest.mark.parametrize("redirect", ["directory", "symlink", "inode"])
def test_backup_scan_does_not_open_a_substituted_live_database(monkeypatch, tmp_path, redirect):
    backup_dir, live_dir = tmp_path / "backup", tmp_path / "live"
    backup_dir.mkdir()
    live_dir.mkdir()
    backup = _integrity_backup(backup_dir, "trading.db")
    live = _integrity_backup(live_dir, "trading.db")
    for path, marker in ((backup, "backup"), (live, "live")):
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE source_marker(value TEXT)")
            connection.execute("INSERT INTO source_marker VALUES (?)", (marker,))
    real_connect = sqlite3.connect
    opened_sources = []

    def redirected_connect(*args, **kwargs):
        held = tmp_path / "held"
        if redirect == "inode":
            backup.rename(held)
            os.link(live, backup)
        else:
            backup_dir.rename(held)
            if redirect == "symlink":
                backup_dir.symlink_to(live_dir, target_is_directory=True)
            else:
                backup_dir.mkdir()
                os.link(live, backup)
        try:
            connection = real_connect(*args, **kwargs)
            opened_sources.append(connection.execute("SELECT value FROM source_marker").fetchone()[0])
        finally:
            if redirect == "inode":
                backup.unlink()
                held.rename(backup)
            else:
                if redirect == "symlink":
                    backup_dir.unlink()
                else:
                    backup.unlink()
                    backup_dir.rmdir()
                held.rename(backup_dir)
        return connection

    monkeypatch.setattr(readiness.sqlite3, "connect", redirected_connect)
    result = readiness.read_integrity_check(live, backup, 1)

    assert "live" not in opened_sources, f"SQLite opened the substituted live database; result={result!r}"


def test_integrity_scan_fails_closed_when_sqlite_cannot_pin_a_descriptor(monkeypatch, db):
    backup = _integrity_backup(db[1].parent, "pin.db")
    monkeypatch.setattr(readiness, "_descriptor_binding_error", lambda: "SQLite reopened the pathname")
    monkeypatch.setattr(readiness.sqlite3, "connect", lambda *a, **k: pytest.fail("must not connect by name"))

    rows, error, _ = readiness.read_integrity_check(db[1], backup, 1)

    assert rows is None and "cannot pin" in error


def test_integrity_scan_is_read_only_and_leaks_no_descriptors(db):
    backup = _integrity_backup(db[1].parent, "ro.db")
    before = (backup.read_bytes(), os.stat(backup).st_mtime_ns)
    open_fds = len(os.listdir("/proc/self/fd"))

    for _ in range(3):
        assert readiness.read_integrity_check(db[1], backup, 1)[:2] == (["ok"], None)
    assert readiness.read_integrity_check(db[1], db[1].parent / "missing.db", 1)[0] is None

    assert (backup.read_bytes(), os.stat(backup).st_mtime_ns) == before
    assert not [p for p in backup.parent.iterdir() if p.name.startswith("ro.db-")]
    assert len(os.listdir("/proc/self/fd")) == open_fds


async def test_ready_detail_does_not_claim_live_consistency(db):
    report = await _report(db[1])

    detail = _detail(report, "database")
    assert "backup" in detail and "not the current live database" in detail


def test_live_file_changing_during_read_is_unknown(monkeypatch, db):
    connect = sqlite3.connect

    def connect_then_touch(*args, **kwargs):
        connection = connect(*args, **kwargs)

        def touch_mid_read(statement):
            if "SELECT key, value FROM kv" in statement:
                os.utime(db[1], ns=(1, 1))

        connection.set_trace_callback(touch_mid_read)
        return connection

    monkeypatch.setattr(readiness.sqlite3, "connect", connect_then_touch)

    snapshot, error = read_only_state_snapshot(db[1])

    assert snapshot is None and "changed during inspection" in error


def test_guard_runs_command_only_while_state_is_allowed_under_the_control_lock(trusted_uid, tmp_path):
    control = tmp_path / "control-state"
    control.write_bytes(b"allowed-v1\n")
    probe = tmp_path / "ran"
    held = (
        "import fcntl,sys;f=open(sys.argv[1]+'.lock','ab');"
        "\ntry: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)\nexcept BlockingIOError: open(sys.argv[2],'w').write('locked')"
    )

    assert attestation.guard(control, [sys.executable, "-c", held, str(control), str(probe)]) == 0
    assert probe.read_text() == "locked"  # a stop/resume could not take the lock meanwhile

    probe.unlink()
    for content in (b"stopped-v1\n", b"garbage\n"):
        control.write_bytes(content)
        with pytest.raises(attestation.AttestationError):
            attestation.guard(control, [sys.executable, "-c", "open(%r,'w')" % str(probe)])
        assert not probe.exists()


def test_guard_refuses_pending_transition_and_non_root(monkeypatch, trusted_uid, tmp_path):
    control = tmp_path / "control-state"
    control.write_bytes(b"allowed-v1\n")
    Path(f"{control}.pending").write_bytes(b"x")
    with pytest.raises(attestation.AttestationError):
        attestation.guard(control, ["true"])
    Path(f"{control}.pending").unlink()
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid() + 1)
    with pytest.raises(attestation.AttestationError):
        attestation.guard(control, ["true"])


def test_guard_cli_uses_watchdog_control_environment(monkeypatch, trusted_uid, tmp_path):
    control = tmp_path / "custom-control"
    control.write_bytes(b"stopped-v1\n")
    monkeypatch.setenv("WATCHDOG_CONTROL_STATE_FILE", str(control))
    probe = tmp_path / "ran"

    assert attestation.main(["guard", "--", sys.executable, "-c", f"open({str(probe)!r}, 'w')"]) == 1
    assert not probe.exists()
    assert Path(f"{control}.lock").is_file()


def test_issue_cli_rejects_misplaced_options(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(attestation, "issue", lambda *args: calls.append(args) or "allowed")

    with pytest.raises(SystemExit) as exc:
        attestation.main(["issue", "--output", str(tmp_path / "custom")])

    assert exc.value.code == 2
    assert calls == []


def test_checker_empty_control_environment_uses_watchdog_default(monkeypatch, tmp_path):
    monkeypatch.setenv("WATCHDOG_CONTROL_STATE_FILE", "")
    monkeypatch.setattr(readiness, "get_settings", lambda: _settings(data_cache_dir=tmp_path))
    monkeypatch.setattr(readiness, "read_only_state_snapshot", lambda *args: (None, "unavailable"))
    observed = []
    monkeypatch.setattr(
        readiness, "resolve_operator_control",
        lambda path, att: (observed.append(path) or None, "unavailable", "none"),
    )

    assert main([]) == 2
    assert observed == [Path(readiness._DEFAULT_CONTROL_FILE)]


def test_importing_the_checker_attaches_no_log_file(tmp_path):
    code = (
        "import logging, scripts.check_live_buy_readiness as r;"
        "from app.logging_setup import get_logger; get_logger('x');"
        "import sys;"
        "sys.exit(any(getattr(h,'baseFilename',None) for h in logging.getLogger().handlers))"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTEST_VERSION", "PYTEST_CURRENT_TEST")}
    result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent.parent,
                            env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*")) if path.is_file()
    }


@pytest.mark.parametrize("blocked", [False, True])
def test_diagnostics_do_not_mutate_persisted_safety_state(monkeypatch, capsys, tmp_path, blocked):
    path = tmp_path / "trading.db"
    store = Storage(path)
    _seed_clean(store)
    if blocked:
        store.kv_set("emergency_halt", {"active": True, "level": "order_outcome_unknown", "reason": "r"})
        store.mark_reconciliation_unresolved(mode="live", symbol="ETHUSDT", reason="r")
        store.record_order_intent({"client_order_id": "c1", "mode": "live", "symbol": "ETHUSDT",
                                   "side": "BUY", "qty": "1"})
        name = managed_position_lock_name("BTCUSDT")
        assert store.try_acquire_lock(name, ttl_seconds=60, owner="o")
        store.quarantine_managed_position(name, "o", reason="q")
    control = tmp_path / "control-state"
    control.write_bytes(b"stopped-v1\n" if blocked else b"allowed-v1\n")
    backup = _integrity_backup(tmp_path)
    client = FakeClient()
    monkeypatch.setattr(readiness, "get_settings", lambda: _settings(
        data_cache_dir=tmp_path,
    ))
    monkeypatch.setattr("app.exchange.BinanceUSClient", lambda settings=None: client)
    preloaded = _symbol_filters(BTCUSDT=("0.00001", "0.00001", "10"))
    monkeypatch.setattr("app.exchange.filters.SymbolFilters", lambda: preloaded)
    anchor = sqlite3.connect(path, isolation_level=None)  # like the service: keeps the WAL open
    anchor.execute("PRAGMA wal_autocheckpoint=0")
    anchor.execute("SELECT count(*) FROM kv").fetchone()
    before = _tree_digest(tmp_path)

    # main() calls asyncio.run(); a worker thread keeps it from replacing the
    # event loop pytest-asyncio leaves installed on the main thread.
    with ThreadPoolExecutor(max_workers=1) as pool:
        code = pool.submit(main, [
            "--service-state", "active",
            "--watchdog-control-file", str(control),
            "--integrity-db", str(backup),
            "--verify-exchange",
        ]).result()

    output = capsys.readouterr().out
    assert _tree_digest(tmp_path) == before
    anchor.close()
    assert client.calls[0] == "account" and "open_orders" in client.calls
    assert all(call.split(":")[0] in {"account", "ticker_price", "open_orders"} for call in client.calls)
    if blocked:
        assert code == 1
        assert output.startswith("LIVE BUY authorization readiness: BLOCKED")
    else:
        assert code == 0, output
        assert output.startswith("LIVE BUY authorization readiness: READY")
    assert "resume trading" not in output.lower().replace("does not start, resume, or authorize trading", "")


def test_main_without_database_is_unknown_and_creates_nothing(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(readiness, "get_settings", lambda: _settings(data_cache_dir=tmp_path / "absent"))

    assert main(["--watchdog-control-file", str(tmp_path / "control")]) == 2
    assert capsys.readouterr().out.startswith("LIVE BUY authorization readiness: UNKNOWN")
    assert not (tmp_path / "absent").exists()


async def test_checker_matches_final_live_buy_gate_on_shared_state(monkeypatch, db):
    import app.trading.autopilot as autopilot_module
    from app.trading.autopilot import Autopilot

    store, path = db
    monkeypatch.setattr(autopilot_module, "storage", store)
    monkeypatch.setattr(autopilot_module.filters, "_loaded", True)
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: _settings())
    ap = Autopilot()
    ap.state.mode, ap.state.running, ap.state.starting_balance_usdt = "live", True, Decimal("1000")
    cases = [
        (lambda: store.kv_set("emergency_halt", {"active": True}), "emergency_halt", "halt:emergency_halt"),
        (lambda: store.kv_set("entry_status", {"reasons": []}), "safety_state_corrupt:entry_status", "entry_status"),
        (lambda: store.mark_reconciliation_unresolved(mode="live", symbol="X", reason="r"),
         "reconciliation_unresolved", "reconciliation_records"),
        (lambda: store.kv_set("risk_loop_status", {"success": False}), "risk_loop_unhealthy", "risk_loop"),
    ]
    for apply, gate_reason, check in cases:
        _seed_reset = {k: store.kv_get(k) for k in ("emergency_halt", "entry_status", "risk_loop_status")}
        apply()
        allowed, reason, _ = await ap._final_live_buy_safety_check(symbol="BTCUSDT", qty=Decimal("0.001"))
        report = await _report(path)
        assert (allowed, reason) == (False, gate_reason)
        assert _status(report)[check] != READY and report.authorization != READY
        for key, value in _seed_reset.items():
            store.kv_set(key, value)
        store.clear_reconciliation_unresolved("live", "X")


def test_entry_signal_conditions_are_informational():
    settings = _settings()
    now = datetime(2026, 11, 11, 12, 1, tzinfo=timezone.utc)
    scan = {
        "timestamp": (now - timedelta(minutes=10)).isoformat(),
        "actions": {"HOLD": 44}, "qualified_buy_candidates": 0, "highest_score": 30,
        "market_allowed": False, "breadth": {"allowed": False},
    }

    blockers = entry_signal_blockers(settings, scan, now=now)

    assert any(item.startswith("ProfitStream scan is stale") for item in blockers)
    assert "latest ProfitStream scan produced no BUY actions" in blockers
    assert "highest scan score 30 is below threshold 80" in blockers
    assert "BTC market-regime gate is not allowing entries" in blockers
    assert "alt-market breadth gate is not allowing entries" in blockers
    assert "no BUY candidate passed the runner score threshold" in blockers
    assert entry_signal_blockers(settings, {"timestamp": now.isoformat(), "actions": {"BUY": []}}, now=now)
    assert entry_signal_blockers(settings, None, now=now) == ["no persisted ProfitStream scan"]


async def test_entry_signal_conditions_do_not_change_authorization(db):
    store, path = db
    store.kv_set("profitstream_scan", {"timestamp": "bad", "actions": []})

    report = await _report(path)

    assert report.entry_signal
    assert report.authorization == READY


def test_readiness_refuses_nonempty_wal_without_opening_database(tmp_path):
    db_path = tmp_path / "trading.db"
    db_path.write_bytes(b"not-a-real-database")
    wal_path = Path(f"{db_path}-wal")
    wal_path.write_bytes(b"uncheckpointed")

    for reader in (read_only_kv_snapshot, read_only_state_snapshot):
        snapshot, error = reader(db_path)
        assert snapshot is None
        assert "WAL file" in error
    assert db_path.read_bytes() == b"not-a-real-database"
    assert wal_path.read_bytes() == b"uncheckpointed"


def test_readiness_detects_wal_created_during_immutable_read(monkeypatch, tmp_path):
    db_path = tmp_path / "trading.db"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute(
            "INSERT INTO kv(key,value) VALUES('emergency_halt',?)",
            (json.dumps({"active": False}),),
        )
    wal_path = Path(f"{db_path}-wal")
    connect = sqlite3.connect

    def create_wal_after_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        wal_path.write_bytes(b"")
        return connection

    monkeypatch.setattr(readiness.sqlite3, "connect", create_wal_after_connect)

    snapshot, error = readiness.read_only_kv_snapshot(db_path)

    assert snapshot is None
    assert "changed during inspection" in error


def test_snapshot_connection_rejects_database_swapped_during_sqlite_open(monkeypatch, tmp_path):
    original_directory = tmp_path / "live"
    replacement_directory = tmp_path / "replacement"
    held_directory = tmp_path / "original-held"
    displaced_directory = tmp_path / "replacement-held"
    original_directory.mkdir()
    replacement_directory.mkdir()
    db_path = original_directory / "trading.db"
    replacement_path = replacement_directory / "trading.db"
    for path, marker in ((db_path, "validated"), (replacement_path, "substituted")):
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE marker(value TEXT)")
            connection.execute("INSERT INTO marker VALUES (?)", (marker,))
            connection.commit()
    replacement_identity = os.stat(replacement_path).st_ino
    original_identity = os.stat(db_path).st_ino
    original_connect = readiness._SQLITE_CONNECT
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

    monkeypatch.setattr(readiness.sqlite3, "connect", swap_during_connect)

    with readiness._snapshot_connection(db_path) as (connection, _):
        observed = connection.execute("SELECT value FROM marker").fetchone()[0]

    assert opened_identity == replacement_identity
    assert sqlite_target_identity == original_identity
    assert observed == "validated"


def test_wal_snapshot_connection_rejects_database_swapped_during_sqlite_open(monkeypatch, tmp_path):
    original_directory = tmp_path / "live"
    replacement_directory = tmp_path / "replacement"
    held_directory = tmp_path / "original-held"
    displaced_directory = tmp_path / "replacement-held"
    original_directory.mkdir()
    replacement_directory.mkdir()
    db_path = original_directory / "trading.db"
    replacement_path = replacement_directory / "trading.db"
    anchors = []
    for path, marker in ((db_path, "validated"), (replacement_path, "substituted")):
        anchor = sqlite3.connect(path, isolation_level=None)
        anchor.execute("PRAGMA journal_mode=WAL")
        anchor.execute("PRAGMA wal_autocheckpoint=0")
        anchor.execute("CREATE TABLE marker(value TEXT)")
        anchor.execute("INSERT INTO marker VALUES (?)", (marker,))
        anchors.append(anchor)
    replacement_identity = os.stat(replacement_path).st_ino
    original_identity = os.stat(db_path).st_ino
    assert Path(f"{db_path}-wal").exists() and Path(f"{db_path}-shm").exists()
    assert Path(f"{replacement_path}-wal").exists() and Path(f"{replacement_path}-shm").exists()
    original_connect = readiness._SQLITE_CONNECT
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

    monkeypatch.setattr(readiness.sqlite3, "connect", swap_during_connect)
    try:
        with readiness._snapshot_connection(db_path) as (connection, _):
            observed = connection.execute("SELECT value FROM marker").fetchone()[0]
    finally:
        for anchor in anchors:
            anchor.close()

    assert opened_identity == replacement_identity
    assert sqlite_target_identity == original_identity
    assert observed == "validated"


def test_readiness_module_import_does_not_initialize_storage():
    code = (
        "import sys; import scripts.check_live_buy_readiness; "
        "print('app.storage.db' in sys.modules, 'app.trading.autopilot' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=60, check=True,
    )
    assert result.stdout.strip() == "False False"


# ── WAL-mode snapshot reads ──────────────────────────────────────────────

# WAL-index (-shm) layout: two 48-byte header copies, then WalCkptInfo with
# nBackfill at 96 and the five aReadMark reader slots at 100..119. A mode=ro
# reader may refresh a stale reader slot; nothing else may change.
_SHM_READER_SLOTS = range(100, 120)


@contextmanager
def _live_wal(path: Path):
    """Hold a connection open like the running service, so the WAL persists."""
    anchor = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    anchor.execute("PRAGMA wal_autocheckpoint=0")
    anchor.execute("SELECT count(*) FROM kv").fetchone()
    try:
        yield anchor
    finally:
        anchor.close()


def _source_bytes(path: Path) -> dict[str, bytes | None]:
    return {
        suffix: (Path(f"{path}{suffix}").read_bytes() if Path(f"{path}{suffix}").exists() else None)
        for suffix in ("", "-wal", "-shm", "-journal")
    }


def _assert_source_preserved(before: dict, after: dict) -> None:
    assert after[""] == before[""]
    assert after["-wal"] == before["-wal"]
    assert after["-journal"] is None and before["-journal"] is None
    assert after["-shm"] is not None and len(after["-shm"]) == len(before["-shm"])
    changed = [i for i, (old, new) in enumerate(zip(before["-shm"], after["-shm"])) if old != new]
    assert set(changed) <= set(_SHM_READER_SLOTS), changed


def _set_kv(anchor: sqlite3.Connection, key: str, value) -> None:
    anchor.execute(
        "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


def _quarantine(store: Storage) -> None:
    name = managed_position_lock_name("BTCUSDT")
    assert store.try_acquire_lock(name, ttl_seconds=60, owner="test-owner")
    store.quarantine_managed_position(name, "test-owner", reason="wal quarantine")


@pytest.mark.parametrize(
    ("mutate", "check", "expected"),
    [
        (None, "database", READY),
        (lambda s: s.kv_set("emergency_halt", {"active": True, "reason": "wal halt"}), "halt:emergency_halt", BLOCKED),
        (lambda s: s.kv_set("entry_status", {"entry_halted": True, "reasons": ["wal"]}), "entry_status", BLOCKED),
        (lambda s: s.mark_reconciliation_unresolved(mode="live", symbol="ETHUSDT", reason="wal"), "reconciliation_records", BLOCKED),
        (_quarantine, "position_quarantine", BLOCKED),
    ],
)
async def test_wal_committed_records_are_evaluated_and_source_preserved(db, mutate, check, expected):
    store, path = db
    with _live_wal(path):
        if mutate:
            mutate(store)
        store.kv_set("risk_loop_last_run", time.time())  # committed only in the WAL
        assert Path(f"{path}-wal").stat().st_size > 0 and Path(f"{path}-shm").exists()
        assert path.read_bytes()[18:20] == b"\x02\x02"  # WAL-mode header
        before = _source_bytes(path)

        report = await _report(path)

        _assert_source_preserved(before, _source_bytes(path))
    assert _status(report)["database"] == READY
    assert _status(report)[check] == expected
    assert report.authorization == expected


async def test_wal_snapshot_is_consistent_while_a_writer_commits(monkeypatch, db):
    _store, path = db
    connect = sqlite3.connect
    with _live_wal(path) as anchor:
        _set_kv(anchor, "emergency_halt", {"active": False})

        def connect_with_concurrent_commit(*args, **kwargs):
            connection = connect(*args, **kwargs)

            def commit_mid_read(statement):
                if "SELECT key, value FROM kv" in statement:
                    _set_kv(anchor, "emergency_halt", {"active": True, "reason": "late"})
                    anchor.execute(
                        "INSERT INTO reconciliation_states(mode,symbol,status,reason,updated_at) "
                        "VALUES('live','ETHUSDT','UNRESOLVED','late','2026-01-01')"
                    )

            connection.set_trace_callback(commit_mid_read)
            return connection

        monkeypatch.setattr(readiness.sqlite3, "connect", connect_with_concurrent_commit)
        snapshot, error = read_only_state_snapshot(path)
        monkeypatch.setattr(readiness.sqlite3, "connect", connect)
        later, _ = read_only_state_snapshot(path)

    assert error is None
    assert snapshot["kv"]["emergency_halt"] == {"active": False}
    assert snapshot["reconciliation_states"] == []
    assert later["kv"]["emergency_halt"]["active"] is True
    assert later["reconciliation_states"]


def test_wal_snapshots_never_observe_a_partial_transaction(db):
    _store, path = db
    with _live_wal(path) as anchor:
        writer = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        stop = False

        def write():
            n = 0
            while not stop:
                n += 1
                writer.execute("BEGIN IMMEDIATE")
                _set_kv(writer, "probe_a", n)
                _set_kv(writer, "probe_b", n)
                writer.execute("COMMIT")

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(write)
            try:
                snapshots = [read_only_kv_snapshot(path) for _ in range(25)]
            finally:
                stop = True
            future.result(timeout=10)
        writer.close()
        _set_kv(anchor, "probe_done", True)

    for snapshot, error in snapshots:
        assert error is None
        assert snapshot.get("probe_a") == snapshot.get("probe_b")


def test_wal_reader_rejects_writes_and_never_checkpoints_on_close(db):
    store, path = db
    with _live_wal(path) as anchor:
        store.kv_set("emergency_halt", {"active": True, "reason": "in wal"})
        before = _source_bytes(path)
        with readiness._snapshot_connection(path) as (connection, _path):
            with pytest.raises(sqlite3.OperationalError):
                connection.execute("DELETE FROM kv")
            # Leave the diagnostic as the last connection: it must not checkpoint or delete.
            anchor.close()
        after = _source_bytes(path)
    _assert_source_preserved(before, after)
    assert Storage(path).kv_get("emergency_halt")["active"] is True


@pytest.mark.parametrize("sidecars", ["none", "stale_shm_only"])
async def test_wal_mode_database_without_wal_uses_immutable_read(db, sidecars):
    _store, path = db
    shm = Path(f"{path}-shm")
    assert path.read_bytes()[18:20] == b"\x02\x02"
    if sidecars == "stale_shm_only":
        shm.write_bytes(b"\x00" * 32768)
    before = _source_bytes(path)

    report = await _report(path, live_wal=False)
    inactive = await _report(path, live_wal=False, service_state="inactive")

    assert _source_bytes(path) == before
    assert not Path(f"{path}-wal").exists()
    # immutable=1 cannot prove a consistent read against a possibly-writing service
    assert _status(report)["database"] == UNKNOWN
    assert "immutable=1" in _detail(report, "database")
    assert report.authorization == UNKNOWN
    assert _status(inactive)["database"] == READY


async def test_wal_without_shm_is_unknown_and_creates_nothing(db):
    store, path = db
    with _live_wal(path):
        store.kv_set("emergency_halt", {"active": False})
        wal_bytes = Path(f"{path}-wal").read_bytes()
    Path(f"{path}-wal").write_bytes(wal_bytes)  # orphaned WAL, index gone
    assert not Path(f"{path}-shm").exists()
    before = _source_bytes(path)

    report = await _report(path, live_wal=False)

    assert _source_bytes(path) == before
    assert _status(report)["database"] == UNKNOWN
    assert "-shm" in _detail(report, "database")
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize(
    ("sidecar", "change"),
    [("-wal", "replaced"), ("-wal", "removed"), ("-shm", "replaced"), ("-shm", "removed"),
     ("-journal", "appeared")],
)
async def test_sidecar_changes_during_wal_read_are_unknown(monkeypatch, db, sidecar, change):
    store, path = db
    identity = readiness._file_identity
    connect = sqlite3.connect
    connected = False

    def connect_and_flag(*args, **kwargs):
        nonlocal connected
        connected = True
        return connect(*args, **kwargs)

    def changed_identity(candidate):
        if connected and str(candidate).endswith(sidecar):
            return None if change == "removed" else (0, 0)
        return identity(candidate)

    with _live_wal(path):
        store.kv_set("emergency_halt", {"active": False})
        monkeypatch.setattr(readiness.sqlite3, "connect", connect_and_flag)
        monkeypatch.setattr(readiness, "_file_identity", changed_identity)
        report = await _report(path, live_wal=False)
        monkeypatch.undo()

    assert _status(report)["database"] == UNKNOWN
    assert "changed during inspection" in _detail(report, "database")
    assert report.authorization == UNKNOWN


async def test_corrupt_wal_mode_database_is_unknown(db):
    store, path = db
    page_size = sqlite3.connect(path).execute("PRAGMA page_size").fetchone()[0]
    with _live_wal(path):
        store.kv_set("emergency_halt", {"active": False})
        data = bytearray(path.read_bytes())
        data[page_size:] = b"\xa5" * (len(data) - page_size)
        path.write_bytes(bytes(data))

        report = await _report(path, live_wal=False)

    assert _status(report)["database"] == UNKNOWN
    assert report.authorization == UNKNOWN


async def test_wal_read_failure_is_unknown(monkeypatch, db):
    store, path = db

    def failing_connect(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    with _live_wal(path):
        store.kv_set("emergency_halt", {"active": False})
        monkeypatch.setattr(readiness.sqlite3, "connect", failing_connect)
        report = await _report(path, live_wal=False)

    assert _status(report)["database"] == UNKNOWN
    assert "OperationalError" in _detail(report, "database")
    assert report.authorization == UNKNOWN


# ── Lock-owner verification ──────────────────────────────────────────────

SERVICE_PID = 1000
_NS = "pid:[4026531836]"


class FakeProcessProbe:
    """Simulated process table; records every probe so tests can prove read-only use."""

    def __init__(self, *, alive=(), unsignalable=(), errors=(), starts=None,
                 namespaces=None, cmdlines=None, raise_on=None):
        self.alive = {SERVICE_PID, *alive}
        self.unsignalable = set(unsignalable)
        self.errors = set(errors)
        self.starts = {SERVICE_PID: time.time() - 3600, **(starts or {})}
        self.namespaces = {None: _NS, SERVICE_PID: _NS, **(namespaces or {})}
        self.cmdlines = {
            SERVICE_PID: b"/opt/venv/bin/uvicorn\x00app.main:app\x00--workers\x001\x00",
            **(cmdlines or {}),
        }
        self.raise_on = raise_on
        self.calls: list[tuple] = []

    def liveness(self, pid):
        self.calls.append(("liveness", pid))
        if self.raise_on == "liveness" and pid != SERVICE_PID:
            raise RuntimeError("probe failed")
        if pid in self.errors:
            return "error"
        if pid in self.unsignalable:
            return "unsignalable"
        return "alive" if pid in self.alive else "absent"

    def pid_namespace(self, pid):
        self.calls.append(("pid_namespace", pid))
        return self.namespaces.get(pid)

    def cmdline(self, pid):
        self.calls.append(("cmdline", pid))
        return self.cmdlines.get(pid)

    def start_time(self, pid):
        self.calls.append(("start_time", pid))
        return self.starts.get(pid)


def _hold_recon_lock(store: Storage, owner: str) -> None:
    assert store.try_acquire_lock(LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=300, owner=owner)


def _hold_guard(store: Storage, symbol: str, owner: str, operation: str | None = "risk_sell") -> None:
    name = managed_position_lock_name(symbol)
    assert store.try_acquire_lock(name, ttl_seconds=300, owner=owner)
    if operation:
        store.note_managed_position_operation(name, owner, operation=operation, client_order_id=None)


def _runtime_acquire(monkeypatch, store: Storage, name: str, alive: bool) -> bool:
    """What the real runtime does with this lock when its liveness probe says `alive`."""
    import app.storage.db as db_module

    monkeypatch.setattr(db_module, "_owner_is_alive", lambda _owner: alive)
    return store.try_acquire_lock(name, ttl_seconds=300, owner=f"{SERVICE_PID}-runtime-check")


async def test_verified_active_reconciliation_lock_blocks_and_runtime_keeps_it(monkeypatch, db):
    store, path = db
    _hold_recon_lock(store, f"{SERVICE_PID}-reconciliation-live-{time.time_ns()}")

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    assert _status(report)["reconciliation_lock"] == BLOCKED
    assert "verified active: held by the running service" in _detail(report, "reconciliation_lock")
    assert report.authorization == BLOCKED
    assert _runtime_acquire(monkeypatch, store, LIVE_BUY_RECONCILIATION_LOCK, alive=True) is False


async def test_verified_stale_reconciliation_lock_is_runtime_recoverable(monkeypatch, db):
    store, path = db
    _hold_recon_lock(store, "4242-live-buy-deadbeef")

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    assert _status(report)["reconciliation_lock"] == READY
    assert "stale lock: owner PID 4242 no longer exists" in _detail(report, "reconciliation_lock")
    assert report.authorization == READY
    assert _runtime_acquire(monkeypatch, store, LIVE_BUY_RECONCILIATION_LOCK, alive=False) is True


@pytest.mark.parametrize(
    "record",
    [
        {"expires": 9e9},
        {"owner": "", "expires": 9e9},
        {"owner": None, "expires": 9e9},
        {"owner": "4242-live-buy-x", "expires": "never"},
        {"owner": "4242-live-buy-x", "expires": "nan"},
        "not-a-record",
    ],
)
async def test_malformed_or_missing_reconciliation_lock_owner_is_unknown(monkeypatch, db, record):
    store, path = db
    store.kv_set(f"lock:{LIVE_BUY_RECONCILIATION_LOCK}", record)

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    assert _status(report)["reconciliation_lock"] == UNKNOWN
    assert "fails closed" in _detail(report, "reconciliation_lock")
    assert report.authorization == UNKNOWN
    assert _runtime_acquire(monkeypatch, store, LIVE_BUY_RECONCILIATION_LOCK, alive=False) is False


async def test_missing_lock_expiry_follows_runtime_parsing(monkeypatch, db):
    store, path = db
    store.kv_set(f"lock:{LIVE_BUY_RECONCILIATION_LOCK}", {"owner": "4242-live-buy-x"})

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    assert _status(report)["reconciliation_lock"] == READY
    assert "stale lock" in _detail(report, "reconciliation_lock")
    assert _runtime_acquire(monkeypatch, store, LIVE_BUY_RECONCILIATION_LOCK, alive=False) is True


async def test_reused_owner_pid_blocks_without_claiming_stale(monkeypatch, db):
    store, path = db
    acquired_ns = time.time_ns() - 600 * 10**9
    _hold_recon_lock(store, f"4242-reconciliation-live-{acquired_ns}")
    probe = FakeProcessProbe(alive={4242}, starts={4242: time.time() - 60})

    report = await _report(path, service_pid=SERVICE_PID, probe=probe)

    detail = _detail(report, "reconciliation_lock")
    assert _status(report)["reconciliation_lock"] == BLOCKED
    assert "reused by a process started after the lock was taken" in detail
    assert "will not take the lock over until it exits" in detail
    assert _runtime_acquire(monkeypatch, store, LIVE_BUY_RECONCILIATION_LOCK, alive=True) is False


async def test_live_buy_owner_acquisition_time_is_derived_from_lease(db):
    store, path = db
    _hold_recon_lock(store, "4242-live-buy-abc")
    old = FakeProcessProbe(alive={4242}, starts={4242: time.time() - 3600})
    new = FakeProcessProbe(alive={4242}, starts={4242: time.time() + 30})

    held = await _report(path, service_pid=SERVICE_PID, probe=old)
    reused = await _report(path, service_pid=SERVICE_PID, probe=new)

    assert "held by live process PID 4242" in _detail(held, "reconciliation_lock")
    assert "reused" in _detail(reused, "reconciliation_lock")


@pytest.mark.parametrize(
    ("service_pid", "probe", "reason"),
    [
        (None, FakeProcessProbe(), "service PID not supplied"),
        (0, FakeProcessProbe(), "service PID not supplied"),
        (SERVICE_PID, FakeProcessProbe(namespaces={SERVICE_PID: "pid:[999]"}), "different PID namespaces"),
        (SERVICE_PID, FakeProcessProbe(namespaces={None: None}), "cannot be read"),
        (SERVICE_PID, FakeProcessProbe(cmdlines={SERVICE_PID: b"/usr/bin/sleep\x00600\x00"}), "not the trading service"),
        (2000, FakeProcessProbe(), "not a live process visible"),
    ],
    ids=["no-pid", "mainpid-zero", "namespace-mismatch", "namespace-unreadable", "not-service", "service-gone"],
)
async def test_unverifiable_runtime_namespace_never_claims_stale(db, service_pid, probe, reason):
    store, path = db
    _hold_recon_lock(store, "4242-live-buy-abc")  # 4242 is absent in the checker's view

    report = await _report(path, service_pid=service_pid, probe=probe)

    detail = _detail(report, "reconciliation_lock")
    assert _status(report)["reconciliation_lock"] == UNKNOWN
    assert reason in detail and "stale" not in detail
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize(
    ("probe", "status", "text"),
    [
        (FakeProcessProbe(errors={4242}), UNKNOWN, "liveness could not be determined"),
        (FakeProcessProbe(raise_on="liveness"), UNKNOWN, "could not be probed"),
        (FakeProcessProbe(unsignalable={4242}), BLOCKED, "belongs to another user"),
    ],
    ids=["probe-error", "probe-exception", "other-user"],
)
async def test_owner_verification_failures_are_never_ready(db, probe, status, text):
    store, path = db
    _hold_recon_lock(store, "4242-live-buy-abc")

    report = await _report(path, service_pid=SERVICE_PID, probe=probe)

    assert _status(report)["reconciliation_lock"] == status
    assert text in _detail(report, "reconciliation_lock")
    assert report.authorization != READY


async def test_active_position_guard_blocks(monkeypatch, db):
    store, path = db
    _hold_guard(store, "BTCUSDT", f"{SERVICE_PID}-risk_sell-abc")

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    detail = _detail(report, "position_quarantine")
    assert _status(report)["position_quarantine"] == BLOCKED
    assert "BTCUSDT operation in progress (risk_sell): held by the running service" in detail
    assert _runtime_acquire(monkeypatch, store, managed_position_lock_name("BTCUSDT"), alive=True) is False
    assert store.kv_get(f"lock:{managed_position_lock_name('BTCUSDT')}")["quarantined"] is False


async def test_orphaned_position_guard_blocks_because_runtime_will_quarantine(monkeypatch, db):
    store, path = db
    _hold_guard(store, "BTCUSDT", "4242-risk_sell-abc")
    key = f"lock:{managed_position_lock_name('BTCUSDT')}"

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    detail = _detail(report, "position_quarantine")
    assert _status(report)["position_quarantine"] == BLOCKED
    assert "orphaned guard" in detail and "will quarantine this position" in detail
    assert report.recovery == "RECOVERY_REQUIRED"
    assert store.kv_get(key)["quarantined"] is False  # readiness did not quarantine it
    assert _runtime_acquire(monkeypatch, store, managed_position_lock_name("BTCUSDT"), alive=False) is False
    assert store.kv_get(key)["quarantined"] is True
    assert store.kv_get(key)["quarantine_reason"] == "guard owner died before release"


async def test_position_guard_with_reused_pid_blocks(db):
    store, path = db
    _hold_guard(store, "BTCUSDT", "4242-risk_sell-abc")
    probe = FakeProcessProbe(alive={4242}, starts={4242: time.time() + 60})

    report = await _report(path, service_pid=SERVICE_PID, probe=probe)

    assert _status(report)["position_quarantine"] == BLOCKED
    assert "then quarantines the position" in _detail(report, "position_quarantine")


@pytest.mark.parametrize(
    ("owner", "service_pid", "text"),
    [
        ("4242-risk_sell-abc", None, "will either treat it as busy or quarantine"),
        ("manual-operator", SERVICE_PID, "busy indefinitely"),
    ],
    ids=["namespace-unverified", "non-pid-owner"],
)
async def test_ambiguous_position_guard_is_unknown(db, owner, service_pid, text):
    store, path = db
    _hold_guard(store, "BTCUSDT", owner)

    report = await _report(path, service_pid=service_pid, probe=FakeProcessProbe())

    assert _status(report)["position_quarantine"] == UNKNOWN
    assert text in _detail(report, "position_quarantine")
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize(
    "record",
    [
        {"owner": "4242-x", "expires": "soon", "quarantined": False},
        {"owner": "4242-x", "expires": "inf", "quarantined": False},
        {"owner": "", "expires": 9e9, "quarantined": False},
        {"expires": 9e9, "quarantined": False},
    ],
)
async def test_malformed_position_guard_metadata_is_unknown(monkeypatch, db, record):
    store, path = db
    store.kv_set(f"lock:{managed_position_lock_name('BTCUSDT')}", record)

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    assert _status(report)["position_quarantine"] == UNKNOWN
    assert "fails closed" in _detail(report, "position_quarantine")
    assert _runtime_acquire(monkeypatch, store, managed_position_lock_name("BTCUSDT"), alive=False) is False


async def test_multiple_lock_conditions_are_all_reported(db):
    store, path = db
    _hold_recon_lock(store, f"{SERVICE_PID}-live-buy-abc")
    _hold_guard(store, "BTCUSDT", "4242-risk_sell-abc")
    _hold_guard(store, "ETHUSDT", f"{SERVICE_PID}-stop-abc", operation="protective_stop")
    _hold_guard(store, "SOLUSDT", "manual-operator")
    name = managed_position_lock_name("ADAUSDT")
    assert store.try_acquire_lock(name, ttl_seconds=60, owner="5151-sell-x")
    store.quarantine_managed_position(name, "5151-sell-x", reason="sell outcome unknown")

    report = await _report(path, service_pid=SERVICE_PID, probe=FakeProcessProbe())

    detail = _detail(report, "position_quarantine")
    assert _status(report)["reconciliation_lock"] == BLOCKED
    assert _status(report)["position_quarantine"] == BLOCKED
    for text in ("ADAUSDT quarantined", "BTCUSDT orphaned guard",
                 "ETHUSDT operation in progress (protective_stop)", "SOLUSDT guard"):
        assert text in detail
    assert report.authorization == BLOCKED


async def test_lock_diagnostics_do_not_mutate_state_and_only_probe_read_only(tmp_path):
    path = tmp_path / "trading.db"
    store = Storage(path)
    _seed_clean(store)
    _hold_recon_lock(store, "4242-live-buy-abc")
    _hold_guard(store, "BTCUSDT", "4343-risk_sell-abc")
    _hold_guard(store, "ETHUSDT", f"{SERVICE_PID}-risk_sell-abc")
    _integrity_backup(tmp_path)
    before = _tree_digest(tmp_path)
    probe = FakeProcessProbe()

    for service_pid in (SERVICE_PID, None):
        report = await _report(path, service_pid=service_pid, probe=probe)
        assert report.authorization != READY

    assert _tree_digest(tmp_path) == before
    assert {call[0] for call in probe.calls} <= {"liveness", "pid_namespace", "cmdline", "start_time"}


async def test_no_lock_records_need_no_process_evidence(db):
    _store, path = db
    probe = FakeProcessProbe()

    report = await _report(path, probe=probe)

    assert _status(report)["reconciliation_lock"] == READY
    assert _status(report)["position_quarantine"] == READY
    assert probe.calls == []


def test_host_process_probe_reads_own_process_without_signalling_others():
    import os

    probe = readiness.HostProcessProbe()
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()

    assert probe.liveness(os.getpid()) == "alive"
    assert probe.liveness(child.pid) == "absent"
    assert probe.liveness(0) == "error" and probe.liveness(-1) == "error"
    assert probe.pid_namespace(None) == probe.pid_namespace(os.getpid())
    started = probe.start_time(os.getpid())
    assert started is not None and started <= time.time() + 1
    assert b"python" in (probe.cmdline(os.getpid()) or b"")


# ── Position-cap and dust accounting ─────────────────────────────────────

_FILTERS = {
    "BTCUSDT": ("0.00001", "0.00001", "10"),
    "ETHUSDT": ("0.0001", "0.0001", "10"),
    "SOLUSDT": ("0.01", "0.01", "10"),
}


def _exchange(balances: dict[str, str], prices: dict[str, str], open_orders=None) -> FakeClient:
    return FakeClient(
        balances=[{"asset": asset, "free": qty, "locked": "0"} for asset, qty in balances.items()],
        prices={symbol: Decimal(price) for symbol, price in prices.items()},
        open_orders=open_orders,
    )


def _open(store: Storage, *symbols: str) -> None:
    for symbol in symbols:
        store.open_position(symbol=symbol, mode="live", qty=1.0, entry_price=10.0, agents=["a"])


_PRICES = {"BTCUSDT": "50000", "ETHUSDT": "2000", "SOLUSDT": "100"}


@pytest.mark.parametrize(
    ("extra", "expected", "text"),
    [
        ((), READY, "1 countable live position(s), below cap 2"),
        (("ETHUSDT",), BLOCKED, "2 non-dust live position(s) reach the position cap (2)"),
        (("ETHUSDT", "SOLUSDT"), BLOCKED, "3 non-dust live position(s) reach the position cap (2)"),
    ],
    ids=["below", "at-limit", "over-limit"],
)
async def test_position_count_against_configured_cap(db, extra, expected, text):
    store, path = db
    _open(store, *extra)
    held = {"ETHUSDT": ("ETH", "1"), "SOLUSDT": ("SOL", "10")}
    client = _exchange(
        {"USDT": "5000", "BTC": "0.01", **dict(held[symbol] for symbol in extra)}, _PRICES
    )

    report = await _report(
        path, settings=_settings(max_open_positions=2), client=client,
        symbol_filters=_symbol_filters(**_FILTERS),
    )

    assert _status(report)["position_limits"] == expected
    assert text in _detail(report, "position_limits")
    assert report.authorization == expected


@pytest.mark.parametrize(
    ("eth_qty", "expected", "dust"),
    [
        ("0.005", BLOCKED, False),   # 0.005 * 2000 = 10.00 == min notional -> counts
        ("0.0049", READY, True),     # 9.80 < min notional -> dust
        ("0.00009", READY, True),    # rounds to 0 at LOT_SIZE step 0.0001 -> dust
        ("0.00019", READY, True),    # rounds down to 0.0001 -> 0.20 USDT -> dust
    ],
    ids=["at-min-notional", "below-min-notional", "below-step", "rounds-down"],
)
async def test_dust_uses_runtime_lot_size_and_min_notional_boundaries(db, eth_qty, expected, dust):
    store, path = db
    _open(store, "ETHUSDT")
    client = _exchange({"USDT": "5000", "BTC": "0.01", "ETH": eth_qty}, _PRICES)

    report = await _report(
        path, settings=_settings(max_open_positions=2), client=client,
        symbol_filters=_symbol_filters(**_FILTERS),
    )

    assert _status(report)["position_limits"] == expected
    assert ("dust (below LOT_SIZE/minimum notional, not counted): ETHUSDT" in _detail(report, "position_limits")) is dust


async def test_holding_without_exchange_filter_is_not_dismissed_as_dust(db):
    store, path = db
    _open(store, "ETHUSDT")
    client = _exchange({"USDT": "5000", "BTC": "0.01", "ETH": "1"}, _PRICES)

    report = await _report(
        path, settings=_settings(max_open_positions=2), client=client,
        symbol_filters=_symbol_filters(BTCUSDT=_FILTERS["BTCUSDT"]),
    )

    detail = _detail(report, "position_limits")
    assert _status(report)["position_limits"] == UNKNOWN
    assert "ETHUSDT (no exchange filter entry; the runtime would treat it as dust)" in detail
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize("filters_state", ["absent", "unloaded", "load-error"])
async def test_unverified_dust_never_reports_capacity_at_or_over_cap(db, filters_state):
    store, path = db
    _open(store, "ETHUSDT")
    client = _exchange({"USDT": "5000", "BTC": "0.01", "ETH": "0.0001"}, _PRICES)

    class Unloadable:
        loaded = False

        async def load(self):
            if filters_state == "load-error":
                raise RuntimeError("exchangeInfo failed")

    symbol_filters = None if filters_state == "absent" else Unloadable()
    report = await _report(
        path, settings=_settings(max_open_positions=2), client=client, symbol_filters=symbol_filters,
    )

    assert _status(report)["position_limits"] == UNKNOWN
    assert "dust exclusion not verified" in _detail(report, "position_limits")
    assert report.authorization == UNKNOWN


async def test_upper_bound_below_cap_is_ready_without_dust_evidence(db):
    _store, path = db

    without_filters = await _report(path, symbol_filters=None)
    without_exchange = await _report(path, exchange=False)

    assert _status(without_filters)["position_limits"] == READY
    assert _status(without_exchange)["position_limits"] == READY
    assert without_exchange.authorization == UNKNOWN


@pytest.mark.parametrize("status", ["SUBMITTING", "UNKNOWN", "NEW", "PARTIALLY_FILLED", "FILLED"])
async def test_pending_or_partially_filled_buy_entry_counts_toward_capacity(db, status):
    store, path = db
    store.record_order_intent({
        "client_order_id": "ctm-eth-1", "mode": "live", "symbol": "ETHUSDT", "side": "BUY", "qty": "1",
    })
    store.update_order_intent("ctm-eth-1", status, {}, recorded=False)

    report = await _report(path, settings=_settings(max_open_positions=2))

    detail = _detail(report, "position_limits")
    assert _status(report)["position_limits"] == UNKNOWN
    assert "1-2 countable" in detail and "pending BUY entries not yet recorded as positions: ETHUSDT" in detail
    assert _status(report)["order_intents"] == BLOCKED
    assert report.authorization == BLOCKED


async def test_open_buy_order_for_new_symbol_counts_and_pyramid_buy_does_not(db):
    _store, path = db
    order = {"symbol": "ETHUSDT", "clientOrderId": "m1", "side": "BUY", "type": "LIMIT",
             "status": "NEW", "origQty": "1"}
    new_symbol = await _report(
        path, settings=_settings(max_open_positions=2),
        client=FakeClient(open_orders=[order]),
    )
    pyramid = await _report(
        path, settings=_settings(max_open_positions=2),
        client=FakeClient(open_orders=[{**order, "symbol": "BTCUSDT"}]),
    )

    assert _status(new_symbol)["position_limits"] == UNKNOWN
    assert _status(pyramid)["position_limits"] == READY
    assert _status(pyramid)["open_orders"] == BLOCKED


async def test_closing_position_still_counts_until_exit_is_recorded(db):
    store, path = db
    store.record_order_intent({
        "client_order_id": "ctm-btc-exit", "mode": "live", "symbol": "BTCUSDT", "side": "SELL", "qty": "0.01",
    })
    store.update_order_intent("ctm-btc-exit", "PARTIALLY_FILLED", {})

    report = await _report(path, settings=_settings(max_open_positions=1))

    assert _status(report)["position_limits"] == BLOCKED
    assert "1 non-dust live position(s)" in _detail(report, "position_limits")
    assert _status(report)["order_intents"] == BLOCKED


async def test_duplicate_position_records_are_unknown(db):
    _store, path = db
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO positions(symbol,mode,qty,entry_price,entry_ts,agents) "
            "VALUES('btcusdt','live',0.01,40000,'2026-01-01T00:00:00+00:00','[]')"
        )

    report = await _report(path)

    assert _status(report)["position_limits"] == UNKNOWN
    assert "duplicate live position records" in _detail(report, "position_limits")
    assert report.authorization != READY


async def test_invalid_local_position_record_is_unknown(db):
    _store, path = db
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE positions SET qty=-1 WHERE symbol='BTCUSDT'")

    report = await _report(path)

    assert _status(report)["position_limits"] == UNKNOWN
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize(
    ("balances", "prices"),
    [
        ({"USDT": "5000", "BTC": "0.01", "ETH": "1"}, {"BTCUSDT": "50000"}),           # unpriceable
        ({"USDT": "5000", "BTC": "0.01", "ETH": "NaN"}, _PRICES),                      # non-finite
        ({"USDT": "5000", "BTC": "0.01", "ETH": "1"}, {**_PRICES, "ETHUSDT": "inf"}),  # non-finite price
        ({"USDT": "5000", "BTC": "0.01", "ETH": "1"}, {**_PRICES, "ETHUSDT": "0"}),    # zero price
    ],
    ids=["missing-price", "nan-balance", "inf-price", "zero-price"],
)
async def test_unverifiable_valuation_never_yields_capacity(db, balances, prices):
    store, path = db
    _open(store, "ETHUSDT")

    report = await _report(
        path, settings=_settings(max_open_positions=2), client=_exchange(balances, prices),
        symbol_filters=_symbol_filters(**_FILTERS),
    )

    assert _status(report)["position_limits"] == UNKNOWN
    assert _status(report)["financial_snapshot"] == UNKNOWN
    assert report.authorization == UNKNOWN


async def test_portfolio_that_contradicts_account_is_not_used_for_dust(db):
    store, path = db
    _open(store, "ETHUSDT")
    evidence = await collect_exchange_evidence(
        _exchange({"USDT": "5000", "BTC": "0.01", "ETH": "0.0001"}, _PRICES), _symbol_filters(**_FILTERS)
    )
    evidence.account = {**evidence.account, "balances": [
        {"asset": "USDT", "free": "5000", "locked": "0"},
        {"asset": "BTC", "free": "0.01", "locked": "0"},
        {"asset": "ETH", "free": "5", "locked": "0"},
    ]}
    snapshot, _ = read_only_state_snapshot(path)

    report = evaluate_readiness(
        _settings(max_open_positions=2), snapshot, service_state="active",
        operator_control="allowed", exchange=evidence,
    )

    assert _status(report)["position_limits"] == UNKNOWN
    assert "dust exclusion not verified" in _detail(report, "position_limits")


@pytest.mark.parametrize(
    "update",
    [{"max_open_positions": 0}, {"rollback_max_open_positions": None},
     {"aggressive_max_open_positions": "12"}, {"max_open_positions": True}],
)
async def test_missing_or_invalid_cap_configuration_is_unknown(db, update):
    _store, path = db

    report = await _report(path, settings=_settings().model_copy(update=update))

    assert _status(report)["position_limits"] == UNKNOWN
    assert "configuration is missing or invalid" in _detail(report, "position_limits")
    assert report.authorization == UNKNOWN


@pytest.mark.parametrize(
    ("asset", "qty", "price", "expected"),
    [("ETH", "0.0025", "2000", BLOCKED),   # 5.00 USDT: reconciliation flags it
     ("ETH", "0.00249", "2000", READY),    # 4.98 USDT: reconciliation ignores it
     ("USDC", "900", "1", READY)],         # stablecoin: reconciliation ignores it
    ids=["untracked-at-threshold", "untracked-below-threshold", "stablecoin"],
)
async def test_untracked_exchange_holdings_follow_reconciliation_rule(db, asset, qty, price, expected):
    _store, path = db
    client = _exchange(
        {"USDT": "5000", "BTC": "0.01", asset: qty}, {"BTCUSDT": "50000", f"{asset}USDT": price}
    )

    report = await _report(path, client=client)

    assert _status(report)["exchange_position_balances"] == expected
    if expected == BLOCKED:
        assert f"{asset}USDT" in _detail(report, "exchange_position_balances")


def test_untracked_threshold_matches_reconciliation():
    from app.trading.reconcile import UNTRACKED_MIN_VALUE_USDT

    assert readiness._UNTRACKED_MIN_VALUE_USDT == UNTRACKED_MIN_VALUE_USDT


async def test_multiple_capacity_uncertainties_never_report_ready(db):
    store, path = db
    _open(store, "ETHUSDT", "SOLUSDT")
    store.record_order_intent({
        "client_order_id": "ctm-ada", "mode": "live", "symbol": "ADAUSDT", "side": "BUY", "qty": "1",
    })
    client = _exchange({"USDT": "5000", "BTC": "0.01", "ETH": "0.0001", "SOL": "10"}, _PRICES)

    report = await _report(
        path, settings=_settings(rollback_max_open_positions=2, aggressive_max_open_positions=4),
        client=client,
        symbol_filters=_symbol_filters(BTCUSDT=_FILTERS["BTCUSDT"], ETHUSDT=_FILTERS["ETHUSDT"]),
    )

    detail = _detail(report, "position_limits")
    assert _status(report)["position_limits"] == UNKNOWN
    for text in ("dust", "ETHUSDT", "SOLUSDT (no exchange filter entry", "ADAUSDT", "aggressive mode"):
        assert text in detail
    assert report.authorization != READY


async def test_position_accounting_does_not_mutate_state(tmp_path):
    path = tmp_path / "trading.db"
    store = Storage(path)
    _seed_clean(store)
    _open(store, "ETHUSDT", "SOLUSDT")
    store.record_order_intent({
        "client_order_id": "ctm-ada", "mode": "live", "symbol": "ADAUSDT", "side": "BUY", "qty": "1",
    })
    _integrity_backup(tmp_path)
    before = _tree_digest(tmp_path)
    client = _exchange({"USDT": "5000", "BTC": "0.01", "ETH": "0.0001", "SOL": "10", "XRP": "100"},
                       {**_PRICES, "XRPUSDT": "1"})

    for settings in (_settings(max_open_positions=1), _settings(max_open_positions=12)):
        await _report(path, settings=settings, client=client, symbol_filters=_symbol_filters(**_FILTERS))

    assert _tree_digest(tmp_path) == before
    assert set(client.calls) <= {"account", "open_orders"} | {f"ticker_price:{s}" for s in (*_PRICES, "XRPUSDT")}
