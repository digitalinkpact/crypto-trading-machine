"""Tests for the Order Failure Protocol in Autopilot._submit /
Autopilot._resolve_order_after_exception (app/trading/autopilot.py).

Core rule under test: an exception raised by place_order() must NEVER be
treated as "the order failed" — the outcome must be proven via Binance's
authoritative order-by-client-id lookup before Autopilot does anything else,
and an inconclusive lookup must halt new entries rather than guess.
"""
from __future__ import annotations

from decimal import Decimal
import pytest

import app.trading.autopilot as autopilot_module
import app.trading.watchdog as watchdog_module
from app.exchange import Order, OrderSide, OrderStatus, OrderType
from app.exchange.client import BinanceUSClient
from app.trading.autopilot import Autopilot
from app.config import Settings
from app.signals import EntryStatus


@pytest.fixture(autouse=True)
def configured_live_executor(monkeypatch):
    settings = Settings(_env_file=None, trading_mode="live")
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: settings)


class _FakeClient:
    """Stand-in for BinanceUSClient in _resolve_order_after_exception tests."""

    def __init__(self, outcome: str, raw: dict | None = None):
        self._outcome = outcome
        self._raw = raw

    async def get_order_by_client_id(self, symbol: str, client_order_id: str):
        return self._outcome, self._raw

    # Reuse the real (pure, no-network) reconstruction helper.
    order_from_raw = staticmethod(BinanceUSClient.order_from_raw)


async def test_resolve_order_after_exception_confirmed_absent_returns_none(monkeypatch):
    ap = Autopilot()
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: _FakeClient("confirmed_absent"))

    order = await ap._resolve_order_after_exception(
        symbol="BTCUSDT", side=OrderSide.BUY, qty=Decimal("1"),
        coid="coid-1", exc=ConnectionError("dropped"),
    )
    assert order is None
    assert "confirmed not placed" in ap.state.last_error


async def test_resolve_order_after_exception_found_reconstructs_filled_order(monkeypatch):
    ap = Autopilot()
    raw = {
        "status": "FILLED", "orderId": "999", "executedQty": "1",
        "cummulativeQuoteQty": "100", "fills": [],
    }
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: _FakeClient("found", raw))

    order = await ap._resolve_order_after_exception(
        symbol="BTCUSDT", side=OrderSide.BUY, qty=Decimal("1"),
        coid="coid-2", exc=TimeoutError("no response"),
    )
    assert order is not None
    assert order.status == OrderStatus.FILLED
    assert order.filled_quantity == Decimal("1")
    assert order.client_order_id == "coid-2"


async def test_resolve_order_after_exception_found_but_not_filled(monkeypatch):
    ap = Autopilot()
    raw = {"status": "EXPIRED", "orderId": "1000", "executedQty": "0"}
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: _FakeClient("found", raw))

    order = await ap._resolve_order_after_exception(
        symbol="BTCUSDT", side=OrderSide.SELL, qty=Decimal("1"),
        coid="coid-3", exc=TimeoutError("no response"),
    )
    assert order is not None
    assert order.status == OrderStatus.EXPIRED
    assert order.filled_quantity == Decimal("0")


async def test_resolve_order_after_exception_inconclusive_halts_and_returns_none(monkeypatch):
    ap = Autopilot()
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: _FakeClient("inconclusive"))

    kv_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        autopilot_module.storage, "kv_set",
        lambda key, value: kv_calls.append((key, value)), raising=True,
    )

    halt_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        watchdog_module, "trigger_emergency_halt",
        lambda reason, *, level="new_entries_blocked": halt_calls.append((reason, level)),
        raising=True,
    )

    order = await ap._resolve_order_after_exception(
        symbol="BTCUSDT", side=OrderSide.BUY, qty=Decimal("1"),
        coid="coid-4", exc=ConnectionError("still down"),
    )

    assert order is None
    assert kv_calls and kv_calls[0][0] == "order_outcome_unknown"
    assert kv_calls[0][1]["client_order_id"] == "coid-4"
    assert halt_calls and halt_calls[0][1] == "order_outcome_unknown"
    assert "UNKNOWN" in ap.state.last_error


async def test_submit_live_order_exception_never_places_second_order(monkeypatch):
    """When place_order raises but Binance confirms the order landed, _submit
    must use the recovered order (no second place_order call)."""
    ap = Autopilot()
    ap.state.mode = "live"
    start_trades = ap.state.trades_executed

    place_order_calls: list[dict] = []

    class _FakeLiveClient:
        def generate_client_order_id(self) -> str:
            return "precomputed-coid"

        async def place_order(self, **kwargs):
            place_order_calls.append(kwargs)
            raise TimeoutError("connection dropped mid-request")

        async def get_order_by_client_id(self, symbol: str, client_order_id: str):
            raw = {
                "status": "FILLED", "orderId": "42", "executedQty": "1",
                "cummulativeQuoteQty": "100", "fills": [],
            }
            return "found", raw

        order_from_raw = staticmethod(BinanceUSClient.order_from_raw)

    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: _FakeLiveClient())
    monkeypatch.setattr(
        Autopilot, "_final_live_buy_safety_check",
        lambda *_a, **_k: _async_result((True, "ok", {})),
    )
    monkeypatch.setattr(autopilot_module.storage, "record_order", lambda **kwargs: None, raising=True)
    monkeypatch.setattr(autopilot_module.storage, "open_position", lambda **kwargs: None, raising=True)

    async def _fake_price(_self, _symbol: str) -> Decimal:
        return Decimal("100")

    monkeypatch.setattr(Autopilot, "_price", _fake_price, raising=True)

    order = await ap._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), ["test"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )

    assert len(place_order_calls) == 1  # only ever called once — no resubmission
    assert order is not None
    assert order.status == OrderStatus.FILLED
    assert ap.state.trades_executed == start_trades + 1


async def test_submit_live_order_exception_inconclusive_returns_none_and_no_book_write(monkeypatch):
    ap = Autopilot()
    ap.state.mode = "live"

    class _FakeLiveClient:
        def generate_client_order_id(self) -> str:
            return "precomputed-coid-2"

        async def place_order(self, **kwargs):
            raise ConnectionError("network unreachable")

        async def get_order_by_client_id(self, symbol: str, client_order_id: str):
            return "inconclusive", None

    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: _FakeLiveClient())
    monkeypatch.setattr(
        Autopilot, "_final_live_buy_safety_check",
        lambda *_a, **_k: _async_result((True, "ok", {})),
    )

    record_calls: list = []
    monkeypatch.setattr(
        autopilot_module.storage, "record_order",
        lambda **kwargs: record_calls.append(kwargs), raising=True,
    )
    monkeypatch.setattr(autopilot_module.storage, "kv_set", lambda *a, **k: None, raising=True)
    monkeypatch.setattr(
        watchdog_module, "trigger_emergency_halt",
        lambda reason, *, level="new_entries_blocked": None,
        raising=True,
    )

    order = await ap._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), ["test"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )

    assert order is None
    assert record_calls == []  # never recorded — outcome unproven, no phantom position


async def test_submit_filled_order_persistence_failure_halts_new_entries(monkeypatch):
    ap = Autopilot()
    ap.state.mode = "live"

    class _FakeLiveClient:
        def generate_client_order_id(self) -> str:
            return "persistence-failure-coid"

        async def place_order(self, **kwargs):
            return Order(
                symbol="BTCUSDT", side=OrderSide.BUY, type=OrderType.MARKET,
                quantity=Decimal("1"), client_order_id=kwargs["client_order_id"],
                status=OrderStatus.FILLED, filled_quantity=Decimal("1"),
                avg_fill_price=Decimal("100"),
            )

    halt_calls = []
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: _FakeLiveClient())
    monkeypatch.setattr(
        Autopilot, "_final_live_buy_safety_check",
        lambda *_a, **_k: _async_result((True, "ok", {})),
    )
    monkeypatch.setattr(
        autopilot_module.storage, "record_order",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("database unavailable")),
        raising=True,
    )
    monkeypatch.setattr(
        watchdog_module, "trigger_emergency_halt",
        lambda reason, *, level="new_entries_blocked": halt_calls.append((reason, level)),
        raising=True,
    )

    order = await ap._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), ["test"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )

    assert order is not None
    assert halt_calls and halt_calls[0][1] == "new_entries_blocked"


async def test_final_live_buy_gate_blocks_drawdown_halt(monkeypatch):
    ap = Autopilot()
    ap.state.mode = "live"
    ap.state.running = True
    ap.state.starting_balance_usdt = Decimal("100")
    kv = {
        "drawdown_halt": {"active": True},
        "emergency_halt": {"active": False},
        "tick_protection": {"active": False},
        "entry_status": {"entry_halted": True},
    }

    class _Settings:
        live_buys_enabled = True

    monkeypatch.setattr(autopilot_module, "get_settings", lambda: _Settings())
    monkeypatch.setattr(autopilot_module.filters, "_loaded", True)
    monkeypatch.setattr(autopilot_module.storage, "kv_get", lambda key: kv.get(key))

    allowed, reason, _detail = await ap._final_live_buy_safety_check(
        symbol="BTCUSDT", qty=Decimal("1")
    )

    assert allowed is False
    assert reason == "drawdown_halt"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "risk_status,risk_heartbeat,expected_reason",
    [
        ({"success": False}, 1_800_000_000, "risk_loop_unhealthy"),
        ({"success": True}, None, "risk_loop_heartbeat_unavailable"),
        ({"success": True}, 1, "risk_loop_heartbeat_stale"),
    ],
)
async def test_final_live_buy_gate_blocks_unhealthy_or_stale_risk_loop(
    monkeypatch, risk_status, risk_heartbeat, expected_reason,
):
    import time

    ap = Autopilot()
    ap.state.mode = "live"
    ap.state.running = True
    ap.state.starting_balance_usdt = Decimal("100")
    values = {
        "drawdown_halt": {"active": False},
        "emergency_halt": {"active": False},
        "tick_protection": {"active": False},
        "entry_status": {"entry_halted": False},
        "risk_loop_status": risk_status,
        "risk_loop_last_run": risk_heartbeat or time.time(),
    }

    class _Settings:
        live_buys_enabled = True
        risk_manager_loop_seconds = 15

    if expected_reason == "risk_loop_heartbeat_unavailable":
        values["risk_loop_last_run"] = None
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: _Settings())
    monkeypatch.setattr(autopilot_module.filters, "_loaded", True)
    monkeypatch.setattr(autopilot_module.storage, "kv_get", lambda key: values.get(key))

    allowed, reason, _detail = await ap._final_live_buy_safety_check(
        symbol="BTCUSDT", qty=Decimal("1")
    )

    assert allowed is False
    assert reason == expected_reason


async def test_final_live_buy_gate_exception_rejects(monkeypatch):
    ap = Autopilot()
    ap.state.mode = "live"
    ap.state.running = True
    ap.state.starting_balance_usdt = Decimal("100")

    class _Settings:
        live_buys_enabled = True

    monkeypatch.setattr(autopilot_module, "get_settings", lambda: _Settings())
    monkeypatch.setattr(autopilot_module.filters, "_loaded", True)
    monkeypatch.setattr(
        autopilot_module.storage, "kv_get",
        lambda _key: (_ for _ in ()).throw(RuntimeError("storage unavailable")),
    )

    allowed, reason, detail = await ap._final_live_buy_safety_check(
        symbol="BTCUSDT", qty=Decimal("1")
    )

    assert allowed is False
    assert reason == "final_safety_check_failed"
    assert "storage unavailable" in detail["exception"]


def _async_result(value):
    async def result():
        return value
    return result()


async def test_submit_skips_when_same_symbol_side_is_locked(monkeypatch):
    ap = Autopilot()
    ap.state.mode = "live"
    monkeypatch.setattr(
        autopilot_module.storage, "try_acquire_lock", lambda *args, **kwargs: False,
        raising=True,
    )
    order = await ap._submit("BTCUSDT", OrderSide.SELL, Decimal("1"), ["test"])
    assert order is None


async def test_cancelled_submission_retains_unknown_intent(monkeypatch):
    import asyncio
    import pytest
    from unittest.mock import AsyncMock

    autopilot = Autopilot()
    autopilot.state.mode = "live"
    started = asyncio.Event()
    waiting = asyncio.Event()

    class Client:
        def generate_client_order_id(self):
            return "cancelled-order"

        async def place_order(self, **kwargs):
            started.set()
            await waiting.wait()

    monkeypatch.setattr(autopilot_module, "BinanceUSClient", Client)
    monkeypatch.setattr(autopilot, "_final_live_buy_safety_check", AsyncMock(return_value=(True, "ok", {})))
    monkeypatch.setattr(watchdog_module, "trigger_emergency_halt", lambda *args, **kwargs: None)
    task = asyncio.create_task(autopilot._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), [],
        entry_status=EntryStatus.BUY_CONFIRMED,
    ))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    intents = autopilot_module.storage.pending_order_intents("live")
    assert len(intents) == 1 and intents[0]["status"] == "UNKNOWN"
    assert intents[0]["client_order_id"] == "cancelled-order"
    assert await autopilot._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), [],
        entry_status=EntryStatus.BUY_CONFIRMED,
    ) is None


async def test_direct_submission_rejects_mode_mismatch(monkeypatch):
    from unittest.mock import Mock

    autopilot = Autopilot()
    autopilot.state.mode = "paper"
    client = Mock()
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", client)
    assert await autopilot._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), [],
        entry_status=EntryStatus.BUY_CONFIRMED,
    ) is None
    client.assert_not_called()
    assert "mode mismatch" in autopilot.state.last_error


async def test_submit_rejects_high_confidence_setup_without_entry_confirmation(monkeypatch):
    autopilot = Autopilot()
    autopilot.state.mode = "live"
    exchange_calls = []
    audits = []

    monkeypatch.setattr(
        autopilot_module, "BinanceUSClient",
        lambda: exchange_calls.append("constructed"),
    )
    monkeypatch.setattr(
        autopilot_module.storage, "try_acquire_lock",
        lambda *args, **kwargs: exchange_calls.append("locked") or True,
    )
    monkeypatch.setattr(
        autopilot_module.trade_audit_logger, "log_event",
        lambda **kwargs: audits.append(kwargs),
    )

    order = await autopilot._submit(
        "BTCUSDT",
        OrderSide.BUY,
        Decimal("1"),
        ["test"],
        entry_confidence=0.99,
        entry_status=EntryStatus.BUY_SETUP,
    )

    assert order is None
    assert exchange_calls == []
    assert audits[-1]["final_outcome"] == "rejected: BUY entry confirmation missing"
    assert audits[-1]["detail"]["entry_status"] == EntryStatus.BUY_SETUP.value
