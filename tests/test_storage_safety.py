"""Tests for storage-level money-safety guards.

Covers the atomic non-negative paper debit and the cross-process tick mutex —
the fixes for the historical duplicate-order / negative-balance corruption.
"""
from __future__ import annotations

import multiprocessing
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from app.storage.db import (
    LIVE_BUY_RECONCILIATION_LOCK,
    Storage,
    managed_position_lock_name,
)


def _fresh_storage(tmp_path) -> Storage:
    return Storage(path=tmp_path / "t.db")


def _hold_position_lock_in_child(db_path, result_queue):
    store = Storage(path=db_path)
    lock_name = managed_position_lock_name("BTCUSDT")
    owner = f"{os.getpid()}-child"
    acquired = store.try_acquire_lock(lock_name, ttl_seconds=-1, owner=owner)
    result_queue.put((acquired, owner))
    if acquired:
        time.sleep(30)


def test_concurrent_storage_writes_survive_wal_contention(tmp_path):
    stores = [Storage(path=tmp_path / "stress.db") for _index in range(4)]

    def write_keys(index):
        for sequence in range(100):
            stores[index].kv_set(f"stress:{index}:{sequence}", sequence)

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(write_keys, range(4)))

    for index in range(4):
        for sequence in range(100):
            assert stores[0].kv_get(f"stress:{index}:{sequence}") == sequence
    with stores[0]._conn() as connection:
        assert connection.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"


def test_tick_audit_compact_json_preserves_evidence_after_update(tmp_path):
    store = _fresh_storage(tmp_path)
    indicators = {"nested": [1, {"label": "a, b: c", "amount": Decimal("1.25")}], "valid": True}
    filters = {"reason": "text with spaces", "values": [None, False, 2]}
    decision_id = store.record_tick_audit(
        mode="live", symbol="BTCUSDT", timeframe="1d", action="HOLD", score=4,
        executed=False, reason="test", indicators=indicators, filters=filters,
    )
    row = store.recent_tick_audit(1)[0]
    assert json.loads(row["indicators"]) == {"nested": [1, {"label": "a, b: c", "amount": "1.25"}], "valid": True}
    assert json.loads(row["filters"]) == filters
    assert len(row["indicators"]) < len(json.dumps(indicators, default=str))
    assert len(row["filters"]) < len(json.dumps(filters, default=str))

    store.update_tick_execution(decision_id, outcome="blocked", submitted=False)
    updated = store.recent_tick_audit(1)[0]
    assert json.loads(updated["filters"]) == {**filters, "final_outcome": "blocked", "submitted": False}
    assert len(updated["filters"]) < len(json.dumps(json.loads(updated["filters"])))


def test_reconciliation_state_persists_and_clears(tmp_path):
    s = _fresh_storage(tmp_path)
    s.mark_reconciliation_unresolved(
        mode="live",
        symbol="SOLUSDT",
        reason="exchange_balance_zero_without_verified_sell",
        position_qty=10,
        exchange_qty=0,
        entry_ts="2026-01-01T00:00:00+00:00",
        snapshot={"all_balances": {"SOL": 0}},
        evidence={"fills": []},
    )

    state = s.reconciliation_state("live", "SOLUSDT")
    assert state is not None
    assert state["status"] == "UNRESOLVED"
    assert state["reason"] == "exchange_balance_zero_without_verified_sell"
    assert state["snapshot"] == {"all_balances": {"SOL": 0}}
    assert s.reconciliation_states("live")[0]["symbol"] == "SOLUSDT"

    s.clear_reconciliation_unresolved("live", "SOLUSDT")
    assert s.reconciliation_state("live", "SOLUSDT") is None


def test_verified_sell_orders_are_mode_and_entry_time_scoped(tmp_path):
    s = _fresh_storage(tmp_path)
    s.record_order(
        mode="live", symbol="SOLUSDT", side="SELL", qty=4,
        price=120, client_order_id="old-live-sell",
    )
    s.record_order(
        mode="paper", symbol="SOLUSDT", side="SELL", qty=4,
        price=120, client_order_id="paper-sell",
    )
    s.upsert_fill_reconciliation({
        "client_order_id": "old-live-sell", "mode": "live", "symbol": "SOLUSDT",
        "side": "SELL", "stage": "FILLED_VERIFIED", "trade_qty": "4",
    })

    live = s.verified_sell_orders_after(
        mode="live", symbol="SOLUSDT", entry_ts="2026-01-01T00:00:00+00:00"
    )
    assert all(row["mode"] == "live" for row in live)
    assert [row["client_order_id"] for row in live] == ["old-live-sell"]


def test_unrecorded_verified_sell_intents_are_selected_for_recovery(tmp_path):
    s = _fresh_storage(tmp_path)
    s.record_order_intent({
        "client_order_id": "unrecorded-sell",
        "mode": "live",
        "symbol": "SOLUSDT",
        "side": "SELL",
        "qty": "4",
    })
    s.update_order_intent("unrecorded-sell", "FILLED", {}, recorded=False)
    s.upsert_fill_reconciliation({
        "client_order_id": "unrecorded-sell",
        "mode": "live",
        "symbol": "SOLUSDT",
        "side": "SELL",
        "exchange_order_id": "42",
        "exchange_status": "FILLED",
        "stage": "FILLED_VERIFIED",
        "trade_qty": "4",
        "trade_quote_qty": "480",
        "trade_count": 1,
        "commission": {"USDT": "0.48"},
        "discrepancy": "exchange_fill_not_recorded",
    })

    rows = s.verified_unrecorded_sell_intents_after(
        mode="live", symbol="SOLUSDT",
    )

    assert [row["client_order_id"] for row in rows] == ["unrecorded-sell"]
    s.update_order_intent("unrecorded-sell", "FILLED", {}, recorded=True)
    assert s.verified_unrecorded_sell_intents_after(
        mode="live", symbol="SOLUSDT",
    ) == []


def test_order_reconciliation_batch_prefers_least_recently_checked_intents(tmp_path):
    s = _fresh_storage(tmp_path)
    for coid in ("checked-earlier", "checked-later"):
        s.record_order_intent({
            "client_order_id": coid, "mode": "live", "symbol": "BTCUSDT",
            "side": "BUY", "qty": "1",
        })
        s.update_order_intent(coid, "UNKNOWN", {})
    with s._lock, s._conn() as connection:
        connection.execute(
            "UPDATE order_intents SET updated_at=? WHERE client_order_id=?",
            ("2026-01-02T00:00:00+00:00", "checked-earlier"),
        )
        connection.execute(
            "UPDATE order_intents SET updated_at=? WHERE client_order_id=?",
            ("2026-01-01T00:00:00+00:00", "checked-later"),
        )
    for coid, checked_at in (
        ("checked-earlier", "2025-01-01T00:00:00+00:00"),
        ("checked-later", "2025-02-01T00:00:00+00:00"),
    ):
        s.upsert_fill_reconciliation({
            "client_order_id": coid, "mode": "live", "symbol": "BTCUSDT",
            "side": "BUY", "stage": "UNVERIFIED", "checked_at": checked_at,
        })

    rows = s.order_intents_for_reconciliation("live", limit=1)

    assert [row["client_order_id"] for row in rows] == ["checked-earlier"]


def test_closed_and_order_cursors_paginate_independently(tmp_path):
    s = _fresh_storage(tmp_path)
    for index in range(6):
        s.record_order(
            mode="live", symbol=f"O{index}USDT", side="BUY",
            qty=1, price=10 + index, client_order_id=f"order-{index}",
        )
    with s._conn() as c:
        for index in range(6):
            c.execute(
                "INSERT INTO closed_trades"
                "(mode,symbol,qty,entry_price,exit_price,pnl,pnl_pct,entry_ts,exit_ts,agents) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("live", f"C{index}USDT", 1, 10, 11, 1, 10,
                 f"2026-01-01T00:0{index}:00+00:00", f"2026-01-01T01:0{index}:00+00:00", "[]"),
            )

    closed_page = s.closed_trades(limit=2, mode="live")
    order_page = s.recent_orders(limit=2, mode="live")
    closed_cursor = closed_page[-1]["id"]
    order_cursor = order_page[-1]["id"]

    older_closed = s.closed_trades(limit=2, mode="live", before_id=closed_cursor)
    older_orders = s.recent_orders(limit=2, mode="live", before_id=order_cursor)

    assert all(row["id"] < closed_cursor for row in older_closed)
    assert all(row["id"] < order_cursor for row in older_orders)
    assert not set(row["id"] for row in older_closed).intersection(row["id"] for row in closed_page)
    assert not set(row["id"] for row in older_orders).intersection(row["id"] for row in order_page)


def test_history_pagination_is_mode_filtered_and_stable(tmp_path):
    s = _fresh_storage(tmp_path)
    for mode in ("live", "paper"):
        for index in range(3):
            s.record_order(
                mode=mode,
                symbol=f"SYM{index}USDT",
                side="BUY",
                qty=1,
                price=10 + index,
                client_order_id=f"{mode}-{index}",
            )

    live = s.recent_orders(limit=2, mode="live")
    assert [row["mode"] for row in live] == ["live", "live"]
    assert s.orders_count("live") == 3
    assert s.orders_count("paper") == 3

    first_id = live[0]["id"]
    older = s.recent_orders(limit=2, mode="live", before_id=first_id)
    assert older
    assert all(row["id"] < first_id for row in older)


def test_tick_summary_is_authoritative_and_reconciles(tmp_path):
    s = _fresh_storage(tmp_path)
    for index, status in enumerate(("EXECUTED", "EXECUTED", "BLOCKED", "FAILED", "SKIPPED", "MYSTERY")):
        s.record_tick_run({
            "tick_id": f"tick-{index}",
            "started_at": f"2026-01-01T00:0{index}:00+00:00",
            "completed_at": f"2026-01-01T00:0{index}:01+00:00",
            "mode": "live" if index < 5 else "paper",
            "source": "scheduled",
            "status": status,
            "payload": {"status": status},
        })

    summary = s.tick_summary(mode="live")
    assert summary["total"] == 5
    assert summary["executed"] == 2
    assert summary["blocked"] == 1
    assert summary["failed"] == 1
    assert summary["skipped"] == 1
    assert summary["unknown"] == 0
    assert summary["reconciles"] is True


def test_paper_debit_never_negative(tmp_path):
    s = _fresh_storage(tmp_path)
    s.paper_reset(starting_usdt=0.0)
    s.paper_balance_add("ARB", 100.0)

    debited = s.paper_balance_debit("ARB", 30.0)
    assert debited == 30.0
    assert s.paper_balance_get("ARB") == 70.0


def test_paper_debit_clamps_to_available(tmp_path):
    s = _fresh_storage(tmp_path)
    s.paper_reset(starting_usdt=0.0)
    s.paper_balance_add("ARB", 50.0)

    # Ask for more than we hold — should only debit what's there, never go below 0.
    debited = s.paper_balance_debit("ARB", 8211.0)
    assert debited == 50.0
    assert s.paper_balance_get("ARB") == 0.0


def test_paper_debit_missing_asset(tmp_path):
    s = _fresh_storage(tmp_path)
    s.paper_reset(starting_usdt=0.0)
    assert s.paper_balance_debit("NOPE", 10.0) == 0.0
    assert s.paper_balance_get("NOPE") == 0.0


def test_tick_lock_mutual_exclusion(tmp_path):
    s = _fresh_storage(tmp_path)
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=300, owner="proc-a") is True
    # A different owner cannot acquire while it's held.
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=300, owner="proc-b") is False
    # Releasing as the wrong owner is a no-op.
    s.release_lock("autopilot_tick", owner="proc-b")
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=300, owner="proc-b") is False
    # Correct owner releases; now another process can take it.
    s.release_lock("autopilot_tick", owner="proc-a")
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=300, owner="proc-b") is True


def test_tick_lock_expires(tmp_path):
    s = _fresh_storage(tmp_path)
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=-1, owner="proc-a") is True
    # Lease already expired → another owner can acquire.
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=300, owner="proc-b") is True


def test_reconciliation_buy_lock_is_not_stolen_from_live_owner_after_expiry(tmp_path):
    import os

    s = _fresh_storage(tmp_path)
    owner = f"{os.getpid()}-reconciliation"
    assert s.try_acquire_lock(
        LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=-1, owner=owner
    )
    assert not s.try_acquire_lock(
        LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=300, owner="other-process"
    )

    s.release_lock(LIVE_BUY_RECONCILIATION_LOCK, owner=owner)
    assert s.try_acquire_lock(
        LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=300, owner="other-process"
    )


def test_corrupt_reconciliation_buy_lock_fails_closed(tmp_path):
    s = _fresh_storage(tmp_path)
    s.kv_set(f"lock:{LIVE_BUY_RECONCILIATION_LOCK}", {"owner": "unknown", "expires": "bad"})

    assert not s.try_acquire_lock(
        LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=300, owner="other-process"
    )


def test_expired_autopilot_tick_lock_is_not_stolen_from_active_liquidation(tmp_path):
    s = _fresh_storage(tmp_path)
    owner = f"{os.getpid()}-liquidation"
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=-1, owner=owner)

    assert not s.try_acquire_lock(
        "autopilot_tick", ttl_seconds=300, owner=f"{os.getpid()}-other-tick"
    )


def test_expired_managed_position_lock_is_not_stolen_from_active_owner(tmp_path):
    s = _fresh_storage(tmp_path)
    lock_name = managed_position_lock_name("BTCUSDT")
    owner = f"{os.getpid()}-long-liquidation"
    assert s.try_acquire_lock(lock_name, ttl_seconds=-1, owner=owner)

    assert not s.try_acquire_lock(
        lock_name, ttl_seconds=300, owner=f"{os.getpid()}-protective-stop"
    )


def test_corrupt_managed_position_lock_cannot_be_cleared_on_release(tmp_path):
    s = _fresh_storage(tmp_path)
    lock_name = managed_position_lock_name("BTCUSDT")
    with s._conn() as connection:
        connection.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?)",
            (f"lock:{lock_name}", "{malformed"),
        )

    s.release_lock(lock_name, owner=f"{os.getpid()}-liquidation")

    with s._conn() as connection:
        row = connection.execute(
            "SELECT value FROM kv WHERE key=?", (f"lock:{lock_name}",)
        ).fetchone()
    assert row["value"] == "{malformed"
    assert not s.try_acquire_lock(
        lock_name, ttl_seconds=300, owner=f"{os.getpid()}-protective-stop"
    )


def test_managed_position_lock_is_cross_process_and_quarantines_after_owner_death(tmp_path):
    store = _fresh_storage(tmp_path)
    lock_name = managed_position_lock_name("BTCUSDT")
    context = multiprocessing.get_context("fork")
    result_queue = context.Queue()
    process = context.Process(
        target=_hold_position_lock_in_child,
        args=(store._path, result_queue),
    )
    process.start()
    try:
        acquired, _owner = result_queue.get(timeout=10)
        assert acquired
        assert not store.try_acquire_lock(
            lock_name, ttl_seconds=300, owner=f"{os.getpid()}-parent"
        )
    finally:
        process.terminate()
        process.join(timeout=10)
        result_queue.close()
        result_queue.join_thread()

    assert not process.is_alive()
    assert not store.try_acquire_lock(
        lock_name, ttl_seconds=300, owner=f"{os.getpid()}-recovered"
    )
    assert store.kv_get(f"lock:{lock_name}")["quarantined"] is True


def test_corrupt_managed_position_lock_fails_closed(tmp_path):
    s = _fresh_storage(tmp_path)
    lock_name = managed_position_lock_name("BTCUSDT")
    s.kv_set(f"lock:{lock_name}", {"owner": "unknown", "expires": "bad"})

    assert not s.try_acquire_lock(
        lock_name, ttl_seconds=300, owner=f"{os.getpid()}-other"
    )


def test_order_lock_rejects_same_owner_reentry(tmp_path):
    store = _fresh_storage(tmp_path)
    assert store.try_acquire_lock("order:paper:BTCUSDT:SELL", 300, "same-owner")
    assert not store.try_acquire_lock("order:paper:BTCUSDT:SELL", 300, "same-owner")


def test_restart_marks_dead_tick_failed_and_preserves_live_owner(tmp_path):
    import os

    store = _fresh_storage(tmp_path)
    for tick_id, pid in (("dead", 999999999), ("alive", os.getpid())):
        store.record_tick_run({"tick_id": tick_id, "pid": pid, "source": "scheduled", "mode": "paper",
                               "started_at": "2026-11-11T00:00:00+00:00", "status": "RUNNING"})
    store.recover_interrupted_ticks()
    statuses = {row["tick_id"]: row["status"] for row in store.recent_tick_runs()}
    assert statuses == {"dead": "FAILED", "alive": "RUNNING"}


def test_repeated_fill_is_recorded_once(tmp_path):
    store = _fresh_storage(tmp_path)
    payload = dict(symbol="BTCUSDT", side="BUY", qty=1, position_qty=1, price=100,
                   client_order_id="same-id", agents=[])
    assert store.record_live_fill(**payload)
    assert not store.record_live_fill(**payload)
    assert store.get_position("BTCUSDT", mode="live")["qty"] == 1
    assert len(store.recent_orders()) == 1


def test_legacy_risk_migration_preserves_existing_keys(tmp_path):
    store = _fresh_storage(tmp_path)
    store.open_position(symbol="BTCUSDT", mode="live", qty=1, entry_price=100, agents=[])
    store.kv_set("hwm:BTCUSDT", "120")
    store.migrate_risk_state("live")
    assert store.kv_get("hwm:live:BTCUSDT") == "120"
    assert store.kv_get("hwm:BTCUSDT") == "120"


def test_failed_close_rolls_back_position_and_trade(tmp_path):
    import sqlite3

    store = _fresh_storage(tmp_path)
    store.open_position(symbol="BTCUSDT", mode="paper", qty=1, entry_price=100, agents=[])
    with store._conn() as connection:
        connection.execute("CREATE TRIGGER reject_close BEFORE INSERT ON closed_trades BEGIN SELECT RAISE(ABORT, 'write failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="write failed"):
        store.close_position(symbol="BTCUSDT", mode="paper", exit_price=110)
    assert store.get_position("BTCUSDT")["qty"] == 1
    assert store.closed_trades() == []


def test_transaction_rolls_back_multiple_storage_methods(tmp_path):
    store = _fresh_storage(tmp_path)
    store.paper_reset(100)
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.paper_balance_debit("USDT", 20)
            store.open_position(symbol="BTCUSDT", mode="paper", qty=1, entry_price=20, agents=[])
            raise RuntimeError("write failed")
    assert store.paper_balance_get("USDT") == 100
    assert store.all_positions() == []


def test_tick_lock_releases_when_owner_process_is_dead(tmp_path):
    s = _fresh_storage(tmp_path)
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=300, owner="999999999-dead") is True
    # A lock left behind by a dead process should be treated as stale and
    # recoverable immediately.
    assert s.try_acquire_lock("autopilot_tick", ttl_seconds=300, owner="proc-b") is True


def test_positions_are_isolated_by_mode(tmp_path):
    s = _fresh_storage(tmp_path)

    s.open_position(symbol="BTCUSDT", mode="paper", qty=1.0, entry_price=100.0, agents=[])
    s.open_position(symbol="BTCUSDT", mode="live", qty=2.0, entry_price=200.0, agents=[])

    positions = sorted(s.all_positions(), key=lambda p: p["mode"])
    assert len(positions) == 2
    assert positions[0]["mode"] == "live"
    assert positions[0]["qty"] == 2.0
    assert positions[1]["mode"] == "paper"
    assert positions[1]["qty"] == 1.0

    closed = s.close_position(symbol="BTCUSDT", mode="live", exit_price=250.0)
    assert closed is not None
    remaining = s.all_positions()
    assert len(remaining) == 1
    assert remaining[0]["mode"] == "paper"


def test_closed_positions_groups_partial_exit_rows(tmp_path):
    s = _fresh_storage(tmp_path)

    def _ins(mode, symbol, entry_ts, pnl, exit_ts):
        with s._lock, s._conn() as c:
            c.execute(
                "INSERT INTO closed_trades(mode,symbol,qty,entry_price,exit_price,"
                "pnl,pnl_pct,entry_ts,exit_ts,agents) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (mode, symbol, 1.0, 100.0, 100.0, pnl, 0.0, entry_ts, exit_ts, "[]"),
            )

    # ONE winning position scaled out across 3 legs (TP1 + TP2 + trailing),
    # all sharing the same entry_ts — must count as a single winning position.
    _ins("live", "BTCUSDT", "2026-10-01T00:00:00+00:00", 5.0, "2026-10-01T05:00:00+00:00")
    _ins("live", "BTCUSDT", "2026-10-01T00:00:00+00:00", 3.0, "2026-10-01T06:00:00+00:00")
    _ins("live", "BTCUSDT", "2026-10-01T00:00:00+00:00", 2.0, "2026-10-01T07:00:00+00:00")
    # ONE losing position, single row.
    _ins("live", "ETHUSDT", "2026-10-02T00:00:00+00:00", -4.0, "2026-10-02T03:00:00+00:00")
    # A paper row that the mode filter must exclude.
    _ins("paper", "SOLUSDT", "2026-10-02T00:00:00+00:00", 9.0, "2026-10-02T04:00:00+00:00")

    positions = s.closed_positions(limit=10, mode="live")
    assert len(positions) == 2  # 4 live rows -> 2 live positions; paper excluded
    by_sym = {p["symbol"]: p for p in positions}
    assert by_sym["BTCUSDT"]["pnl"] == 10.0  # 3 partial-exit rows summed
    assert by_sym["BTCUSDT"]["rows"] == 3
    assert by_sym["ETHUSDT"]["pnl"] == -4.0
    # ONE winning position, not three winning rows.
    assert sum(1 for p in positions if p["pnl"] > 0) == 1
    # Most-recent-first by the last leg's id (ETH rows inserted after BTC).
    assert positions[0]["symbol"] == "ETHUSDT"


def test_component_heartbeat_upsert_and_readback(tmp_path):
    s = _fresh_storage(tmp_path)

    s.record_component_heartbeat(component="scheduler", healthy=True, detail={"a": 1})
    s.record_component_heartbeat(component="scheduler", healthy=False, detail={"a": 2})
    s.record_component_heartbeat(component="websocket", healthy=True, detail={"b": "ok"})

    heartbeats = s.get_component_heartbeats()
    by_name = {h["component"]: h for h in heartbeats}

    assert by_name["scheduler"]["healthy"] is False
    assert by_name["scheduler"]["detail"]["a"] == 2
    assert by_name["websocket"]["healthy"] is True


def test_sqlite_connection_closes_after_context_exit(tmp_path):
    s = _fresh_storage(tmp_path)
    with s._conn() as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    with pytest.raises(Exception):
        connection.execute("SELECT 1")


def test_test_storage_is_explicitly_separate_from_runtime_database(tmp_path):
    from app.storage import storage

    isolated = _fresh_storage(tmp_path)
    assert isolated._path != storage._path
