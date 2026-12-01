from __future__ import annotations

import json
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.exchange.models import Order, OrderSide, OrderStatus, OrderType
from app.exchange.client import BinanceUSClient
from app.storage.db import managed_position_lock_name
from app.trading import autopilot as autopilot_module
from app.trading.autopilot import Autopilot


_CONFIRMATION = "LIQUIDATE MANAGED POSITIONS"


def _position(symbol="BTCUSDT", qty="2", agents=("profitstream_strategy",), strategy="dip_buy"):
    return {
        "symbol": symbol,
        "mode": "live",
        "qty": qty,
        "entry_price": "100",
        "entry_ts": "2026-01-01T00:00:00+00:00",
        "agents": json.dumps(list(agents)),
        "entry_strategy": strategy,
    }


def _buy_order(symbol="BTCUSDT", qty="2", agents=("profitstream_strategy",)):
    return {
        "symbol": symbol,
        "mode": "live",
        "side": "BUY",
        "status": "FILLED",
        "filled_qty": qty,
        "agents": json.dumps(list(agents)),
        "ts": "2026-01-01T00:00:01+00:00",
    }


class _FakeStore:
    def __init__(self, positions=(), orders=(), intents=(), current_positions=None):
        self.positions = list(positions)
        self.orders = list(orders)
        self.intents = list(intents)
        self.current_positions = current_positions
        self.kv = {}
        self.released = []
        self.locks = {}

    def kv_get(self, key, default=None):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        self.kv[key] = value

    def all_positions(self):
        return list(self.positions)

    def recent_orders(self, *, limit, mode):
        assert mode == "live"
        return self.orders[:limit]

    def get_position(self, symbol, *, mode):
        assert mode == "live"
        if self.current_positions is not None:
            return self.current_positions.get(symbol)
        return next((p for p in self.positions if p["symbol"] == symbol), None)

    def apply_fill(self, symbol, qty):
        position = self.get_position(symbol, mode="live")
        if position is None:
            return
        remaining = Decimal(str(position["qty"])) - qty
        if remaining <= 0:
            if self.current_positions is not None:
                self.current_positions.pop(symbol, None)
            else:
                self.positions.remove(position)
        else:
            position["qty"] = str(remaining)

    def pending_order_intents(self, mode):
        assert mode == "live"
        return list(self.intents)

    def try_acquire_lock(self, name, *, ttl_seconds, owner):
        if name in self.locks:
            return False
        self.locks[name] = owner
        return True

    def release_lock(self, name, *, owner):
        if self.locks.get(name) == owner:
            self.locks.pop(name, None)
        self.released.append((name, owner))

    def quarantine_managed_position(self, name, owner, *, reason, client_order_id=None):
        assert self.locks.get(name) == owner

    def note_managed_position_operation(self, name, owner, *, operation, client_order_id):
        assert self.locks.get(name) == owner


class _FakeClient:
    def __init__(self, balances, open_orders=()):
        self.balances = balances
        self.orders = list(open_orders)
        self.account_calls = 0
        self.open_order_calls = 0

    async def account(self):
        self.account_calls += 1
        return {"canTrade": True, "balances": self.balances}

    async def open_orders(self, symbol=None):
        self.open_order_calls += 1
        return [o for o in self.orders if symbol is None or o.get("symbol") == symbol]


class _FakeFilters:
    loaded = True

    async def load(self):
        return None

    def is_listed(self, symbol):
        return True

    def round_qty(self, symbol, qty):
        return qty

    def meets_min(self, symbol, qty, price):
        return qty >= Decimal("0.1") and price > 0


def _make_autopilot(monkeypatch, *, positions=(), orders=None, intents=(), balances=None,
                    open_orders=(), current_positions=None, submit=None):
    store = _FakeStore(positions, orders or [_buy_order()], intents, current_positions)
    client = _FakeClient(balances or [{"asset": "BTC", "free": "2", "locked": "0"}], open_orders)
    filters = _FakeFilters()
    monkeypatch.setattr(autopilot_module, "storage", store)
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: SimpleNamespace(
        ledger_mode="live", paper_trading=False,
    ))
    monkeypatch.setattr(autopilot_module, "filters", filters)
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: client)
    monkeypatch.setattr(Autopilot, "_price", AsyncMock(return_value=Decimal("100")))

    async def default_submit(self, symbol, side, qty, agents, **kwargs):
        store.apply_fill(symbol, qty)
        return Order(
            symbol=symbol,
            side=side,
            type=OrderType.MARKET,
            quantity=qty,
            filled_quantity=qty,
            client_order_id=f"fake-{symbol}",
            status=OrderStatus.FILLED,
        )

    monkeypatch.setattr(Autopilot, "_submit_locked", submit or default_submit)
    return Autopilot(), store, client


@pytest.mark.asyncio
async def test_stop_only_stops_strategy_ticks(monkeypatch):
    autopilot, store, client = _make_autopilot(monkeypatch)
    autopilot.state.running = True

    await autopilot.stop()

    assert autopilot.state.running is False
    assert "remain under risk management" in autopilot.state.last_action
    assert client.account_calls == 0
    assert store.kv["autopilot_state"]["running"] is False


@pytest.mark.asyncio
async def test_untracked_balances_are_never_considered_for_liquidation(monkeypatch):
    autopilot, _store, client = _make_autopilot(
        monkeypatch, positions=[],
        balances=[{"asset": "BTC", "free": "2", "locked": "0"},
                  {"asset": "ADA", "free": "100", "locked": "0"}],
    )

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "no_managed_positions"
    assert result["liquidated"] == []
    assert client.account_calls == 0


@pytest.mark.asyncio
async def test_liquidation_is_blocked_while_an_in_process_tick_is_active(monkeypatch):
    autopilot, store, client = _make_autopilot(monkeypatch, positions=[_position()])

    async with autopilot._lock:
        result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "blocked"
    assert "in-process autopilot tick" in result["failures"][0]["reason"]
    assert client.account_calls == 0
    assert [name for name, _owner in store.released] == ["autopilot_tick"]


@pytest.mark.asyncio
async def test_liquidation_is_blocked_when_another_process_owns_tick_lock(monkeypatch):
    autopilot, store, client = _make_autopilot(monkeypatch, positions=[_position()])
    acquire = store.try_acquire_lock

    def try_acquire(name, *, ttl_seconds, owner):
        if name == "autopilot_tick":
            return False
        return acquire(name, ttl_seconds=ttl_seconds, owner=owner)

    monkeypatch.setattr(store, "try_acquire_lock", try_acquire)

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "blocked"
    assert "another process" in result["failures"][0]["reason"]
    assert client.account_calls == 0
    assert store.released == []


@pytest.mark.asyncio
async def test_liquidation_is_blocked_while_protective_stop_owns_position_lock(monkeypatch):
    autopilot, store, client = _make_autopilot(monkeypatch, positions=[_position()])
    lock_name = managed_position_lock_name("BTCUSDT")
    store.locks[lock_name] = "other-protective-stop-owner"

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "failed"
    assert "protective-stop or risk operation is active" in result["failures"][0]["reason"]
    assert client.account_calls == 0


@pytest.mark.asyncio
async def test_protective_stop_placement_is_blocked_while_liquidation_owns_position_lock(
    monkeypatch,
):
    autopilot, store, client = _make_autopilot(monkeypatch, positions=[_position()])
    account_started = asyncio.Event()
    finish_account = asyncio.Event()
    manager_calls = []

    async def delayed_account():
        client.account_calls += 1
        account_started.set()
        await finish_account.wait()
        return {
            "canTrade": True,
            "balances": [{"asset": "BTC", "free": "2", "locked": "0"}],
        }

    class StopManager:
        async def inspect(self, _symbol, _entry_ts):
            return "absent", None

        async def place(self, _plan):
            manager_calls.append("placed")

    stop_manager = StopManager()
    monkeypatch.setattr(client, "account", delayed_account)
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: SimpleNamespace(
        ledger_mode="live", paper_trading=False,
        exchange_native_stops_enabled=True,
        exchange_native_stops_canary_symbols="all",
    ))
    monkeypatch.setattr(
        Autopilot, "_protective_stop_manager",
        lambda _self: stop_manager,
    )
    from app.trading import watchdog
    monkeypatch.setattr(watchdog, "trigger_emergency_halt", lambda *_a, **_kw: None)

    task = asyncio.create_task(
        autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)
    )
    await account_started.wait()
    assert store.locks[managed_position_lock_name("BTCUSDT")]

    assert not await autopilot._place_protective_stop(
        "BTCUSDT", Decimal("2"), Decimal("100"), "entry"
    )
    assert manager_calls == []

    finish_account.set()
    result = await task
    assert result["status"] == "completed"
    assert client.account_calls == 1


@pytest.mark.asyncio
async def test_liquidation_handles_multiple_managed_positions(monkeypatch):
    positions = [_position("BTCUSDT", "2"), _position("ETHUSDT", "3")]
    orders = [_buy_order("BTCUSDT", "2"), _buy_order("ETHUSDT", "3")]
    balances = [
        {"asset": "BTC", "free": "2", "locked": "0"},
        {"asset": "ETH", "free": "3", "locked": "0"},
    ]
    autopilot, store, _client = _make_autopilot(
        monkeypatch, positions=positions, orders=orders, balances=balances
    )

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "completed"
    assert {item["symbol"] for item in result["liquidated"]} == {
        "BTCUSDT", "ETHUSDT"
    }
    assert store.positions == []


@pytest.mark.parametrize(
    "agents,order_agents",
    [
        (("manual",), ("manual",)),
        (("other_strategy",), ("other_strategy",)),
    ],
)
@pytest.mark.asyncio
async def test_non_profitstream_positions_are_not_sold(monkeypatch, agents, order_agents):
    autopilot, _store, client = _make_autopilot(
        monkeypatch,
        positions=[_position(agents=agents)],
        orders=[_buy_order(agents=order_agents)],
    )
    submit = AsyncMock()
    monkeypatch.setattr(Autopilot, "_submit_locked", submit)

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "failed"
    assert result["failures"][0]["reason"] == "ProfitStream position ownership is unverified"
    submit.assert_not_awaited()
    assert client.account_calls == 0


@pytest.mark.parametrize(
    "balances,open_orders,intents,expected_reason",
    [
        ([{"asset": "BTC", "free": "3", "locked": "0"}], [], [], "balance mismatch"),
        ([{"asset": "BTC", "free": "2", "locked": "1"}], [], [], "balance mismatch"),
        ([{"asset": "BTC", "free": "2", "locked": "0"}],
         [{"symbol": "BTCUSDT", "side": "SELL"}], [], "open exchange order"),
        ([{"asset": "BTC", "free": "2", "locked": "0"}], [],
         [{"symbol": "BTCUSDT", "side": "SELL", "status": "UNKNOWN"}],
         "unresolved local order intent"),
    ],
)
@pytest.mark.asyncio
async def test_reconciliation_blocks_mismatches_orders_and_dust(
    monkeypatch, balances, open_orders, intents, expected_reason,
):
    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=[_position()], balances=balances,
        open_orders=open_orders, intents=intents,
    )
    submit = AsyncMock()
    monkeypatch.setattr(Autopilot, "_submit_locked", submit)

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "failed"
    assert expected_reason in result["failures"][0]["reason"]
    submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_dust_position_is_not_submitted(monkeypatch):
    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=[_position(qty="0.05")],
        orders=[_buy_order(qty="0.05")],
        balances=[{"asset": "BTC", "free": "0.05", "locked": "0"}],
    )
    submit = AsyncMock()
    monkeypatch.setattr(Autopilot, "_submit_locked", submit)

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert "dust" in result["failures"][0]["reason"]
    submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_managed_position_is_not_sold(monkeypatch):
    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=[_position()], current_positions={},
    )
    submit = AsyncMock()
    monkeypatch.setattr(Autopilot, "_submit_locked", submit)

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["failures"][0]["reason"] == "managed position is missing"
    submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_liquidation_never_sells_more_than_the_reconciled_quantity(monkeypatch):
    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=[_position(qty="2")],
        balances=[{"asset": "BTC", "free": "3", "locked": "0"}],
    )
    submit = AsyncMock()
    monkeypatch.setattr(Autopilot, "_submit_locked", submit)

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["failures"]
    submit.assert_not_awaited()

    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=[_position(qty="2")],
        balances=[{"asset": "BTC", "free": "2", "locked": "0"}],
    )
    submitted_quantities = []

    async def record_submit(self, symbol, side, qty, agents, **kwargs):
        submitted_quantities.append(qty)
        _store.apply_fill(symbol, qty)
        return _filled_order(symbol, side, qty)

    monkeypatch.setattr(Autopilot, "_submit_locked", record_submit)
    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "completed"
    assert submitted_quantities == [Decimal("2")]


@pytest.mark.asyncio
async def test_filled_exchange_order_is_not_reported_successful_without_position_reconciliation(monkeypatch):
    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=[_position(qty="2")],
    )
    async def submit(self, symbol, side, qty, agents, **kwargs):
        return _filled_order(symbol, side, qty)

    monkeypatch.setattr(Autopilot, "_submit_locked", submit)

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "failed"
    assert result["liquidated"] == []
    assert "not reconciled" in result["failures"][0]["reason"]


def _filled_order(symbol, side, qty):
    return Order(
        symbol=symbol, side=side, type=OrderType.MARKET, quantity=qty,
        filled_quantity=qty, client_order_id=f"fake-{symbol}", status=OrderStatus.FILLED,
    )


@pytest.mark.parametrize(
    "order,expected_text",
    [
        (None, "outcome unresolved or partial"),
        ("partial", "outcome unresolved or partial"),
    ],
)
@pytest.mark.asyncio
async def test_partial_or_ambiguous_sell_is_reported_without_retry(monkeypatch, order, expected_text):
    calls = []

    async def submit(self, symbol, side, qty, agents, **kwargs):
        calls.append(qty)
        if order is None:
            return None
        return Order(
            symbol=symbol, side=side, type=OrderType.MARKET,
            quantity=qty, filled_quantity=Decimal("1"),
            client_order_id=f"fake-{symbol}", status=OrderStatus.PARTIALLY_FILLED,
        )

    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=[_position()], submit=submit,
    )

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "failed"
    assert expected_text in result["failures"][0]["reason"]
    assert calls == [Decimal("2")]


@pytest.mark.asyncio
async def test_individual_sell_failure_prevents_overall_success(monkeypatch):
    positions = [
        _position("BTCUSDT", "2"),
        _position("ETHUSDT", "3"),
    ]
    orders = [_buy_order("BTCUSDT", "2"), _buy_order("ETHUSDT", "3")]
    balances = [
        {"asset": "BTC", "free": "2", "locked": "0"},
        {"asset": "ETH", "free": "3", "locked": "0"},
    ]
    calls = []

    async def submit(self, symbol, side, qty, agents, **kwargs):
        calls.append(symbol)
        if symbol == "BTCUSDT":
            raise RuntimeError("fake rejection")
        return Order(
            symbol=symbol, side=side, type=OrderType.MARKET, quantity=qty,
            filled_quantity=qty, client_order_id=f"fake-{symbol}", status=OrderStatus.FILLED,
        )

    autopilot, _store, _client = _make_autopilot(
        monkeypatch, positions=positions, orders=orders, balances=balances, submit=submit,
    )

    result = await autopilot.liquidate_managed_positions(confirmation=_CONFIRMATION)

    assert result["status"] == "failed"
    assert calls == ["BTCUSDT"]
    assert result["liquidated"] == []
    assert result["failures"][0]["symbol"] == "BTCUSDT"


@pytest.mark.asyncio
async def test_liquidation_requires_exact_confirmation(monkeypatch):
    autopilot, _store, client = _make_autopilot(monkeypatch, positions=[_position()])

    result = await autopilot.liquidate_managed_positions(confirmation="yes")

    assert result["status"] == "blocked"
    assert client.account_calls == 0


@pytest.mark.asyncio
async def test_exchange_client_arbitrary_balance_liquidation_is_disabled(monkeypatch):
    client = BinanceUSClient()
    api_call = AsyncMock()
    monkeypatch.setattr(client, "_api_call", api_call)

    with pytest.raises(RuntimeError, match="arbitrary-balance liquidation is disabled"):
        await client.liquidate_all()

    api_call.assert_not_awaited()
