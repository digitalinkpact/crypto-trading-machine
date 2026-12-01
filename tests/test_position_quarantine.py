from __future__ import annotations

import asyncio
import os
import sys
import threading
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.config import Settings, TradingMode
from app.exchange.client import BinanceUSClient, _guarded_tasks, _inflight_guarded_calls
from app.exchange.models import OrderSide, OrderType
from app.storage.db import LIVE_BUY_RECONCILIATION_LOCK, managed_position_lock_name
from app.trading import autopilot as ap_module
from app.trading.autopilot import Autopilot
from app.trading.execution_context import quarantine_position
from app.trading.protective_stops import ProtectiveStopManager
from tests.fakes import FakeExchange


@pytest.mark.parametrize("operation", ["stop_place", "stop_cancel", "market_sell", "verify"])
@pytest.mark.asyncio
async def test_cancellation_quarantines_while_exchange_worker_is_active(operation, monkeypatch):
    started = threading.Event()
    finish = threading.Event()

    def worker(**kwargs):
        started.set()
        if not finish.wait(10):
            raise RuntimeError("test worker timed out")
        return {"status": "CANCELED", "orderId": 5, "executedQty": "0"}

    settings = Settings(_env_file=None, trading_mode=TradingMode.LIVE)
    assert not settings.live_buys_enabled
    monkeypatch.setattr(ap_module, "get_settings", lambda: settings)
    client = BinanceUSClient(settings=settings)
    client._spot = SimpleNamespace(
        new_order=worker, cancel_order=worker, get_order=worker,
    )
    ap = Autopilot()
    ap.state.mode = "live"
    lock_name = managed_position_lock_name("BTCUSDT")

    async def run():
        acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", operation)
        assert acquired
        try:
            if operation == "stop_place":
                await client.place_stop_loss("BTCUSDT", Decimal("1"), Decimal("90"), "test-stop")
            elif operation == "stop_cancel":
                await client.cancel_order("BTCUSDT", "test-stop")
            elif operation == "market_sell":
                await client.place_order(
                    "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("1"),
                    client_order_id="test-sell",
                )
            else:
                await client.get_order_by_client_id("BTCUSDT", "test-stop")
        finally:
            ap._release_managed_position_guard(name, owner)

    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        assert await ap._submit(
            "BTCUSDT", OrderSide.SELL, Decimal("1"), ["risk:stop_loss"]
        ) is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        state = ap_module.storage.kv_get(f"lock:{lock_name}")
        assert state["quarantined"] is True
        assert state["client_order_id"] in {"test-stop", "test-sell"}
        assert len(_inflight_guarded_calls) >= 1
        assert not ap._acquire_managed_position_guard("BTCUSDT", "another-sell")[0]
        assert ap._acquire_managed_position_guard("ETHUSDT", "other-position")[0]
        other = (ap_module.position_guards.get() or {})["ETHUSDT"]
        ap._release_managed_position_guard(other.name, other.owner)

        probe = (
            "import os,sys; from pathlib import Path; from app.storage.db import Storage; "
            "s=Storage(Path(sys.argv[1])); "
            "sys.exit(1 if s.try_acquire_lock(sys.argv[2],300,f'{os.getpid()}-other') else 0)"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", probe, str(ap_module.storage._path), lock_name,
        )
        assert await process.wait() == 0
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    for _ in range(100):
        if not _inflight_guarded_calls:
            break
        await asyncio.sleep(0.01)
    assert not _inflight_guarded_calls
    assert not ap._acquire_managed_position_guard("BTCUSDT", "after-worker")[0]


@pytest.mark.asyncio
async def test_worker_stays_tracked_if_inner_task_is_cancelled_during_shutdown():
    started = threading.Event()
    finish = threading.Event()

    def worker(**kwargs):
        started.set()
        assert finish.wait(10)
        return {"status": "CANCELED"}

    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    client._spot = SimpleNamespace(cancel_order=worker)
    ap = Autopilot()

    async def run():
        acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "shutdown")
        assert acquired
        try:
            await client.cancel_order("BTCUSDT", "test-stop")
        finally:
            ap._release_managed_position_guard(name, owner)

    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        assert len(_guarded_tasks) == 1
        next(iter(_guarded_tasks)).cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _inflight_guarded_calls
        assert not ap._acquire_managed_position_guard("BTCUSDT", "competitor")[0]
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    for _ in range(100):
        if not _inflight_guarded_calls:
            break
        await asyncio.sleep(0.01)
    assert not _inflight_guarded_calls
    assert not ap._acquire_managed_position_guard("BTCUSDT", "after-worker")[0]


@pytest.mark.asyncio
async def test_cancelled_buy_retains_reconciliation_guard_for_unresolved_worker(monkeypatch):
    started = threading.Event()
    finish = threading.Event()

    def worker(**kwargs):
        started.set()
        assert finish.wait(10)
        return {"status": "FILLED"}

    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    ap = Autopilot()
    ap.state.mode = "live"

    async def submit(*args, **kwargs):
        ap_module.storage.record_order_intent({
            "client_order_id": "test-buy", "mode": "live", "symbol": "BTCUSDT",
            "side": "BUY", "qty": "1",
        })
        return await client._api_call(
            "place_order", worker, symbol="BTCUSDT", newClientOrderId="test-buy"
        )

    monkeypatch.setattr(ap, "_submit_locked_impl", submit)
    task = asyncio.create_task(ap._submit_locked("BTCUSDT", OrderSide.BUY, Decimal("1"), []))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not ap_module.storage.try_acquire_lock(
            LIVE_BUY_RECONCILIATION_LOCK, 300, f"{os.getpid()}-reconcile"
        )
        acquired, name, owner = ap._acquire_managed_position_guard("ETHUSDT", "unrelated")
        assert acquired
        ap._release_managed_position_guard(name, owner)
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    for _ in range(100):
        if not _inflight_guarded_calls:
            break
        await asyncio.sleep(0.01)
    assert not _inflight_guarded_calls
    assert not ap_module.storage.try_acquire_lock(
        LIVE_BUY_RECONCILIATION_LOCK, 300, f"{os.getpid()}-reconcile"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {"symbol": "BTCUSDT", "status": "CANCELED"},
    {"symbol": "ETHUSDT", "status": "CANCELED", "executedQty": "0"},
])
async def test_malformed_stop_verification_quarantines_position(response):
    class Client:
        async def open_orders(self, symbol):
            return []

        async def get_order_by_client_id(self, symbol, client_order_id):
            return "found", {**response, "clientOrderId": client_order_id}

    ap = Autopilot()
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "verify")
    assert acquired
    try:
        state, _ = await ProtectiveStopManager(Client()).inspect("BTCUSDT", "entry")
        assert state == "ambiguous"
    finally:
        ap._release_managed_position_guard(name, owner)
    assert not ap._acquire_managed_position_guard("BTCUSDT", "competitor")[0]


@pytest.mark.asyncio
async def test_stop_fill_without_verified_quote_quarantines_position():
    class Client:
        async def open_orders(self, symbol):
            return []

        async def get_order_by_client_id(self, symbol, client_order_id):
            return "found", {
                "symbol": symbol, "clientOrderId": client_order_id,
                "status": "FILLED", "executedQty": "1",
            }

    ap = Autopilot()
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "fill")
    assert acquired
    try:
        assert await ProtectiveStopManager(Client()).detect_fill("BTCUSDT", "entry") is None
    finally:
        ap._release_managed_position_guard(name, owner)
    assert not ap._acquire_managed_position_guard("BTCUSDT", "competitor")[0]


@pytest.mark.asyncio
async def test_malformed_stop_placement_response_quarantines_position():
    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    client._spot = SimpleNamespace(new_order=lambda **kwargs: {"status": "NEW"})
    ap = Autopilot()
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "place")
    assert acquired
    try:
        with pytest.raises(RuntimeError, match="response is ambiguous"):
            await client.place_stop_loss("BTCUSDT", Decimal("1"), Decimal("90"), "test-stop")
    finally:
        ap._release_managed_position_guard(name, owner)
    assert not ap._acquire_managed_position_guard("BTCUSDT", "competitor")[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["sell", "stop", "cancel"])
async def test_exchange_boundary_rejects_unguarded_conflicting_operations(operation):
    calls = []

    def worker(**kwargs):
        calls.append(kwargs)
        return {}

    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    client._spot = SimpleNamespace(new_order=worker, cancel_order=worker)
    ap = Autopilot()
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "test")
    assert acquired
    quarantine_position("BTCUSDT", "test quarantine")
    ap._release_managed_position_guard(name, owner)
    with pytest.raises(RuntimeError, match="require a position guard"):
        if operation == "sell":
            await client.place_order("BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("1"))
        elif operation == "stop":
            await client.place_stop_loss("BTCUSDT", Decimal("1"), Decimal("90"))
        else:
            await client.cancel_order("BTCUSDT", "test-stop")
    assert not calls


@pytest.mark.asyncio
async def test_verified_cancellation_releases_guard_after_worker_completion():
    started = threading.Event()
    finish = threading.Event()

    def cancel(**kwargs):
        started.set()
        assert finish.wait(10)
        return {"status": "CANCELED"}

    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    client._spot = SimpleNamespace(
        cancel_order=cancel,
        get_open_orders=lambda **kwargs: [],
        get_order=lambda **kwargs: {
            "symbol": kwargs["symbol"], "clientOrderId": kwargs["origClientOrderId"],
            "status": "CANCELED", "executedQty": "0",
        },
    )
    manager = ProtectiveStopManager(client)
    ap = Autopilot()

    async def run():
        acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "verified-cancel")
        assert acquired
        try:
            return await manager.cancel("BTCUSDT", "entry")
        finally:
            ap._release_managed_position_guard(name, owner)

    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        assert not ap._acquire_managed_position_guard("BTCUSDT", "competitor")[0]
    finally:
        finish.set()
    assert await task == "canceled"
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "competitor")
    assert acquired
    ap._release_managed_position_guard(name, owner)


@pytest.mark.asyncio
async def test_timeout_quarantines_and_successful_worker_does_not_clear():
    started = threading.Event()
    finish = threading.Event()

    def worker(**kwargs):
        started.set()
        assert finish.wait(10)
        return {"status": "CANCELED"}

    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    client._spot = SimpleNamespace(cancel_order=worker)
    ap = Autopilot()

    async def run():
        acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "timeout")
        assert acquired
        try:
            await client.cancel_order("BTCUSDT", "test-stop")
        finally:
            ap._release_managed_position_guard(name, owner)

    task = asyncio.create_task(asyncio.wait_for(run(), timeout=0.2))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        with pytest.raises(TimeoutError):
            await task
        assert not ap._acquire_managed_position_guard("BTCUSDT", "other")[0]
    finally:
        finish.set()
    for _ in range(100):
        if not _inflight_guarded_calls:
            break
        await asyncio.sleep(0.01)
    assert not _inflight_guarded_calls
    assert not ap._acquire_managed_position_guard("BTCUSDT", "after-completion")[0]


@pytest.mark.asyncio
async def test_risk_loop_timeout_keeps_position_quarantined(monkeypatch):
    from app.trading import risk_loop

    started = threading.Event()
    finish = threading.Event()
    calls = []

    def worker(**kwargs):
        calls.append(kwargs)
        started.set()
        assert finish.wait(10)
        return {"status": "CANCELED"}

    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    client._spot = SimpleNamespace(cancel_order=worker)
    ap = Autopilot()

    async def risk_gates():
        acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "risk")
        if not acquired:
            return {"success": False, "errors": [{"type": "LockBusy"}]}
        try:
            await client.cancel_order("BTCUSDT", "test-stop")
            return {"success": True, "errors": []}
        finally:
            ap._release_managed_position_guard(name, owner)

    monkeypatch.setattr(risk_loop, "storage", ap_module.storage)
    monkeypatch.setattr(risk_loop, "autopilot", SimpleNamespace(_run_risk_gates=risk_gates))
    monkeypatch.setattr(
        risk_loop, "get_settings", lambda: SimpleNamespace(risk_manager_loop_timeout_seconds=1)
    )
    task = asyncio.create_task(risk_loop._run_once())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await task
        assert ap_module.storage.kv_get("risk_loop_status")["success"] is False
        await risk_loop._run_once()
        assert len(calls) == 1
    finally:
        finish.set()
    for _ in range(100):
        if not _inflight_guarded_calls:
            break
        await asyncio.sleep(0.01)
    assert not _inflight_guarded_calls
    assert not ap._acquire_managed_position_guard("BTCUSDT", "other")[0]


@pytest.mark.asyncio
async def test_worker_failure_quarantines_instead_of_retrying():
    calls = []

    def worker(**kwargs):
        calls.append(kwargs)
        raise OSError("fake exchange failure")

    client = BinanceUSClient(settings=Settings(_env_file=None, trading_mode=TradingMode.LIVE))
    client._spot = SimpleNamespace(cancel_order=worker)
    ap = Autopilot()
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "test")
    assert acquired
    try:
        with pytest.raises(OSError):
            await client.cancel_order("BTCUSDT", "test-stop")
    finally:
        ap._release_managed_position_guard(name, owner)
    assert len(calls) == 1
    assert ap_module.storage.kv_get(f"lock:{name}")["quarantined"] is True


@pytest.mark.asyncio
async def test_quarantined_position_does_not_block_other_stops_or_cancel_its_orphan(monkeypatch):
    settings = Settings(
        _env_file=None, trading_mode=TradingMode.LIVE,
        exchange_native_stops_enabled=True, exchange_native_stops_canary_symbols="all",
    )
    fake = FakeExchange()
    fake.seed_balance("ETH", "1")
    fake.inject_open("ADAUSDT", "pstop-ada-orphan")
    position = {
        "symbol": "ETHUSDT", "mode": "live", "qty": "1",
        "entry_price": "100", "entry_ts": "test-entry",
    }
    monkeypatch.setattr(ap_module, "get_settings", lambda: settings)
    monkeypatch.setattr(ap_module, "BinanceUSClient", lambda: fake)
    monkeypatch.setattr(ap_module.storage, "all_positions", lambda: [position])

    async def stop_price(_self, _symbol, price):
        return price * Decimal("0.96")

    monkeypatch.setattr(Autopilot, "_effective_software_stop_price", stop_price)
    ap = Autopilot()
    acquired, name, owner = ap._acquire_managed_position_guard("ADAUSDT", "test")
    assert acquired
    quarantine_position("ADAUSDT", "ambiguous test stop")
    ap._release_managed_position_guard(name, owner)
    result = await ap.reconcile_protective_stops()
    assert result["failed"] == ["ADAUSDT"]
    assert result["placed"] == ["ETHUSDT"]
    assert "pstop-ada-orphan" in fake.open
    assert "pstop-ada-orphan" not in fake.canceled


def _evidence(store, symbol):
    snapshot = store.managed_position_recovery_snapshot(symbol)
    return {
        "reviewed_by": "test reviewer",
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "verification_notes": "Fake exchange history and ledger independently reviewed",
        "independently_verified": True,
        "open_orders": [],
        "order_history": [
            {"symbol": symbol, "orderId": 5, "clientOrderId": "test-stop",
             "status": "CANCELED", "executedQty": "0"}
        ],
        "fills": [],
        "balance": {"asset": "BTC", "free": "0", "locked": "0"},
        "local_position": snapshot["local_position"],
        "local_intents": snapshot["local_intents"],
        "guard": snapshot["guard"],
    }


def test_recovery_requires_dead_owner_and_verified_complete_evidence():
    store = ap_module.storage
    name = managed_position_lock_name("BTCUSDT")
    owner = f"{os.getpid()}-active"
    assert store.try_acquire_lock(name, 300, owner)
    store.quarantine_managed_position(name, owner, reason="test", client_order_id="test-stop")
    evidence = _evidence(store, "BTCUSDT")
    with pytest.raises(RuntimeError, match="still alive"):
        store.recover_managed_position("BTCUSDT", evidence)


def test_dead_owner_quarantine_requires_evidence_and_records_recovery():
    store = ap_module.storage
    name = managed_position_lock_name("BTCUSDT")
    owner = "999999999-dead"
    assert store.try_acquire_lock(name, 300, owner)
    store.quarantine_managed_position(name, owner, reason="test", client_order_id="test-stop")
    evidence = _evidence(store, "BTCUSDT")
    incomplete = dict(evidence, order_history=[])
    with pytest.raises(ValueError, match="client order ID"):
        store.recover_managed_position("BTCUSDT", incomplete)
    assert not store.try_acquire_lock(name, 300, f"{os.getpid()}-other")

    mismatched = dict(evidence, fills=[{"symbol": "BTCUSDT", "orderId": 5, "qty": "1"}])
    with pytest.raises(ValueError, match="fills do not match"):
        store.recover_managed_position("BTCUSDT", mismatched)
    event_id = store.recover_managed_position("BTCUSDT", evidence)
    event = store.kv_get(f"managed_position_recovery:{event_id}")
    assert event["guard"]["quarantine_reason"] == "test"
    assert event["evidence"] == evidence
    assert store.try_acquire_lock(name, 300, f"{os.getpid()}-recovered")


def test_recovery_rejects_pending_intent_and_stale_evidence():
    store = ap_module.storage
    name = managed_position_lock_name("BTCUSDT")
    owner = "999999999-dead"
    assert store.try_acquire_lock(name, 300, owner)
    store.quarantine_managed_position(name, owner, reason="test", client_order_id="test-stop")
    evidence = _evidence(store, "BTCUSDT")
    store.record_order_intent({
        "client_order_id": "test-sell", "mode": "live", "symbol": "BTCUSDT",
        "side": "SELL", "qty": "1",
    })
    with pytest.raises(ValueError, match="evidence is stale"):
        store.recover_managed_position("BTCUSDT", evidence)
    evidence["local_intents"] = store.managed_position_recovery_snapshot("BTCUSDT")["local_intents"]
    with pytest.raises(ValueError, match="unresolved order intents"):
        store.recover_managed_position("BTCUSDT", evidence)
    store.update_order_intent("test-sell", "CORRUPT", {})
    evidence["local_intents"] = store.managed_position_recovery_snapshot("BTCUSDT")["local_intents"]
    with pytest.raises(ValueError, match="unresolved order intents"):
        store.recover_managed_position("BTCUSDT", evidence)


def test_recovery_rejects_quarantine_with_missing_reason():
    store = ap_module.storage
    name = managed_position_lock_name("BTCUSDT")
    owner = "999999999-dead"
    assert store.try_acquire_lock(name, 300, owner)
    store.quarantine_managed_position(name, owner, reason="test", client_order_id="test-stop")
    guard = store.kv_get(f"lock:{name}")
    guard.pop("quarantine_reason")
    store.kv_set(f"lock:{name}", guard)
    with pytest.raises(RuntimeError, match="corrupt"):
        store.recover_managed_position("BTCUSDT", _evidence(store, "BTCUSDT"))
