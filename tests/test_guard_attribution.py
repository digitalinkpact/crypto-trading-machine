"""Read-only exchange failures never quarantine a position; order outcomes still do.

Uses the real BinanceUSClient._api_call with a fake Spot transport, real
managed-position guards and the isolated test storage, so quarantine is checked
on the persisted guard record rather than on mocks.
"""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from binance.error import ClientError

from app.config import Settings, TradingMode
from app.exchange.client import BinanceUSClient
from app.exchange.models import OrderSide, OrderType
from app.signals import EntryStatus
from app.storage.db import LIVE_BUY_RECONCILIATION_LOCK, managed_position_lock_name
from app.trading import risk_loop
from app.trading import autopilot as ap_module
from app.trading import portfolio as portfolio_module
from app.trading.autopilot import Autopilot
from app.trading.execution_context import position_guards
from app.trading.protective_stops import ProtectiveStopManager


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, trading_mode=TradingMode.LIVE, **overrides)


def _rate_limited(*_args, **_kwargs):
    raise ClientError(429, -1003, "Too many requests", {})


def _timeout(*_args, **_kwargs):
    raise TimeoutError("read timed out")


def _disconnect(*_args, **_kwargs):
    raise ConnectionError("connection reset")


READ_FAILURES = [_rate_limited, _timeout, _disconnect]


class Spot(SimpleNamespace):
    """Fake transport; records every method invoked."""

    def __init__(self, **methods):
        calls: list[str] = []

        def wrap(name, fn):
            def call(*args, **kwargs):
                calls.append(name)
                return fn(*args, **kwargs)
            return call

        super().__init__(**{name: wrap(name, fn) for name, fn in methods.items()}, calls=calls)


def _guard_row(symbol: str):
    return ap_module.storage.kv_get(f"lock:{managed_position_lock_name(symbol)}")


@pytest.fixture
def ap(monkeypatch):
    settings = _settings()
    monkeypatch.setattr(ap_module, "get_settings", lambda: settings)
    autopilot = Autopilot()
    autopilot.state.mode = "live"
    return autopilot


def _hold(ap, *symbols):
    owners = {}
    for symbol in symbols:
        acquired, name, owner = ap._acquire_managed_position_guard(symbol, "risk-loop")
        assert acquired
        owners[symbol] = (name, owner)
    return owners


def _release(ap, owners):
    for name, owner in owners.values():
        ap._release_managed_position_guard(name, owner)


# ── read-only calls under an active guard ────────────────────────────────


@pytest.mark.parametrize("failure", READ_FAILURES)
async def test_positional_ticker_failure_does_not_quarantine_held_position(ap, failure):
    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(ticker_price=failure)
    owners = _hold(ap, "BTCUSDT")
    try:
        with pytest.raises(Exception):
            await client.ticker_price("BTCUSDT")
        row = _guard_row("BTCUSDT")
        assert row["quarantined"] is False and "operation" not in row
    finally:
        _release(ap, owners)
    assert _guard_row("BTCUSDT") is None  # released normally, exits can take it


@pytest.mark.parametrize("failure", READ_FAILURES)
async def test_account_failure_does_not_quarantine_held_position(ap, failure):
    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(account=failure)
    owners = _hold(ap, "BTCUSDT")
    try:
        with pytest.raises(Exception):
            await client.account()
        assert _guard_row("BTCUSDT")["quarantined"] is False
    finally:
        _release(ap, owners)
    assert _guard_row("BTCUSDT") is None


@pytest.mark.parametrize("call", ["open_orders", "my_trades", "order_book", "klines", "trade_fees"])
async def test_other_read_only_failures_do_not_quarantine(ap, call):
    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(get_open_orders=_rate_limited, my_trades=_rate_limited, depth=_rate_limited,
                        klines=_rate_limited, account=_rate_limited)
    owners = _hold(ap, "BTCUSDT")
    try:
        with pytest.raises(Exception):
            if call == "open_orders":
                await client.open_orders("BTCUSDT")
            elif call == "my_trades":
                await client.my_trades("BTCUSDT", 7)
            elif call == "order_book":
                await client.order_book("BTCUSDT")
            elif call == "klines":
                await client._api_call("klines", client._spot.klines, "BTCUSDT", "1h", limit=5)
            else:
                await client._api_call("trade_fees", client._spot.account)
        assert _guard_row("BTCUSDT")["quarantined"] is False
    finally:
        _release(ap, owners)


async def test_multiple_guards_never_receive_arbitrary_attribution(ap):
    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(ticker_price=_rate_limited, account=_timeout, new_order=_disconnect)
    owners = _hold(ap, "BTCUSDT", "SOLUSDT")
    try:
        for read in (client.ticker_price("ETHUSDT"), client.ticker_price("BTCUSDT"), client.account()):
            with pytest.raises(Exception):
                await read
        with pytest.raises(RuntimeError, match="require a position guard"):
            await client.place_order("ETHUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("1"),
                                     client_order_id="ctm-eth")
        assert "new_order" not in client._spot.calls
        assert _guard_row("BTCUSDT")["quarantined"] is False
        assert _guard_row("SOLUSDT")["quarantined"] is False
    finally:
        _release(ap, owners)


# ── order-outcome operations keep fail-closed attribution ────────────────


async def test_sell_submission_failure_still_quarantines_its_position(ap):
    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(new_order=_disconnect)
    owners = _hold(ap, "BTCUSDT", "ETHUSDT")
    try:
        with pytest.raises(ConnectionError):
            await client.place_order("BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("1"),
                                     client_order_id="ctm-sell-1")
        row = _guard_row("BTCUSDT")
        assert row["quarantined"] is True and row["client_order_id"] == "ctm-sell-1"
        assert row["operation"] == "place_order"
        assert _guard_row("ETHUSDT")["quarantined"] is False
    finally:
        _release(ap, owners)
    assert _guard_row("BTCUSDT")["quarantined"] is True  # never released while quarantined


@pytest.mark.parametrize(
    "failure",
    [_rate_limited, _timeout, _disconnect,
     lambda **_k: {"status": "FILLED", "executedQty": "nan", "origQty": "1"}],
    ids=["429", "timeout", "disconnect", "invalid-response"],
)
async def test_completed_buy_submission_failure_does_not_quarantine_held_position(ap, failure):
    # P1-2: a finished-but-ambiguous BUY is protected by its unresolved intent and
    # order_outcome_unknown halt; it must not disable the held position's exits.
    client = BinanceUSClient(settings=_settings(live_buys_enabled=True))
    client._spot = Spot(new_order=failure)
    owners = _hold(ap, "BTCUSDT")
    try:
        with pytest.raises(Exception):
            await client.place_order("BTCUSDT", OrderSide.BUY, OrderType.MARKET, Decimal("1"),
                                     client_order_id="ctm-buy-1")
        assert _guard_row("BTCUSDT")["quarantined"] is False
    finally:
        _release(ap, owners)
    assert _guard_row("BTCUSDT") is None


async def test_cancelled_buy_submission_still_quarantines_its_position(ap):
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_new_order(**_kwargs):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.3)
        return {"status": "NEW", "orderId": 1, "executedQty": "0", "origQty": "1"}

    client = BinanceUSClient(settings=_settings(live_buys_enabled=True))
    client._spot = Spot(new_order=slow_new_order)
    owners = _hold(ap, "BTCUSDT")
    try:
        task = asyncio.create_task(client.place_order(
            "BTCUSDT", OrderSide.BUY, OrderType.MARKET, Decimal("1"), client_order_id="ctm-bc"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _guard_row("BTCUSDT")["quarantined"] is True  # worker may still be in flight
    finally:
        _release(ap, owners)
        await asyncio.sleep(0.4)


async def test_stop_cancellation_failure_keeps_protective_stop_safety(ap):
    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(cancel_order=_timeout, get_open_orders=_timeout, get_order=_timeout)
    owners = _hold(ap, "BTCUSDT")
    try:
        state = await ProtectiveStopManager(client, settings=SimpleNamespace(
            exchange_stop_coid_prefix="pstop-", exchange_stop_buffer_pct=0.01,
        )).cancel("BTCUSDT", "2026-01-01T00:00:00+00:00")
        assert state == "ambiguous"
        row = _guard_row("BTCUSDT")
        assert row["quarantined"] is True
        assert "cancel_order" in row["quarantine_reason"]
    finally:
        _release(ap, owners)


@pytest.mark.parametrize(
    ("failure", "quarantined", "outcome"),
    [
        (_timeout, True, "inconclusive"),
        (_rate_limited, True, "inconclusive"),
        (lambda **_k: (_ for _ in ()).throw(ClientError(400, -2013, "Order does not exist.", {})),
         False, "confirmed_absent"),
    ],
    ids=["timeout", "rate-limited", "confirmed-absent"],
)
async def test_order_confirmation_ambiguity_still_quarantines(ap, failure, quarantined, outcome):
    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(get_order=failure)
    owners = _hold(ap, "BTCUSDT")
    try:
        assert (await client.get_order_by_client_id("BTCUSDT", "ctm-x"))[0] == outcome
        assert _guard_row("BTCUSDT")["quarantined"] is quarantined
    finally:
        _release(ap, owners)


async def test_cancelled_order_operation_still_quarantines(ap):
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_new_order(**_kwargs):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.3)
        return {"status": "NEW", "orderId": 1, "executedQty": "0", "origQty": "1"}

    client = BinanceUSClient(settings=_settings())
    client._spot = Spot(new_order=slow_new_order)
    owners = _hold(ap, "BTCUSDT")
    try:
        task = asyncio.create_task(client.place_order(
            "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("1"), client_order_id="ctm-c"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _guard_row("BTCUSDT")["quarantined"] is True
    finally:
        _release(ap, owners)
        await asyncio.sleep(0.4)


# ── final live-BUY gate inside a guarded pyramid BUY ─────────────────────


@pytest.fixture
def buy_ready(monkeypatch):
    settings = _settings(live_buys_enabled=True)
    monkeypatch.setattr(risk_loop, "_task", SimpleNamespace(done=lambda: False))
    monkeypatch.setattr(ap_module, "get_settings", lambda: settings)
    storage = ap_module.storage
    storage.open_position(symbol="BTCUSDT", mode="live", qty=0.01, entry_price=40000.0, agents=["a"])
    for key in ("drawdown_halt", "emergency_halt", "tick_protection"):
        storage.kv_set(key, {"active": False})
    storage.kv_set("entry_status", {"entry_halted": False, "reasons": []})
    storage.kv_set("risk_loop_status", {"success": True, "errors": []})
    storage.kv_set("risk_loop_last_run", time.time())
    monkeypatch.setattr(ap_module.filters, "_loaded", True)
    monkeypatch.setitem(ap_module.filters._info, "BTCUSDT", {
        "status": "TRADING", "step_size": Decimal("0.00001"),
        "min_qty": Decimal("0.00001"), "min_notional": Decimal("10"),
    })
    monkeypatch.setattr(ap_module.live_prices, "get_fresh", lambda *_a, **_k: None)  # force REST
    ap = Autopilot()
    ap.state.mode, ap.state.running, ap.state.starting_balance_usdt = "live", True, Decimal("1000")
    client = BinanceUSClient(settings=settings)
    monkeypatch.setattr(ap_module, "BinanceUSClient", lambda *a, **k: client)
    monkeypatch.setattr(portfolio_module, "BinanceUSClient", lambda *a, **k: client)
    return ap, client


@pytest.mark.parametrize(
    ("ticker", "account"),
    [
        (_rate_limited, None),
        (_timeout, None),
        (lambda symbol: {"price": "50000"}, _rate_limited),
        (lambda symbol: {"price": "50000"}, _timeout),
    ],
    ids=["ticker-429", "ticker-timeout", "account-429", "account-timeout"],
)
async def test_failed_final_buy_gate_rejects_buy_without_disabling_exits(buy_ready, ticker, account):
    ap, client = buy_ready
    client._spot = Spot(
        ticker_price=ticker,
        account=account or (lambda: pytest.fail("account must not be reached")),
        new_order=lambda **_k: pytest.fail("no BUY may be submitted"),
    )

    order = await ap._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("0.001"), ["profitstream_strategy"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )

    assert order is None
    assert "new_order" not in client._spot.calls
    assert "final_safety_check_failed" in ap.state.last_error
    assert _guard_row("BTCUSDT") is None  # released, not quarantined
    assert ap_module.storage.kv_get(f"lock:{LIVE_BUY_RECONCILIATION_LOCK}") is None
    assert ap_module.storage.pending_order_intents("live") == []
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "risk-loop")
    assert acquired  # the software exit path can still take the position
    ap._release_managed_position_guard(name, owner)
    assert (position_guards.get() or {}) == {}


def _allow_final_gate(monkeypatch):
    async def allow(self, *, symbol, qty):
        return True, "ok", {}

    monkeypatch.setattr(Autopilot, "_final_live_buy_safety_check", allow)


async def _pyramid_buy(ap):
    return await ap._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("0.001"), ["profitstream_strategy"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )


async def test_ambiguous_buy_submission_keeps_unknown_outcome_protections(monkeypatch, buy_ready):
    ap, client = buy_ready
    client._spot = Spot(new_order=_disconnect, get_order=_timeout)
    _allow_final_gate(monkeypatch)

    order = await _pyramid_buy(ap)

    storage = ap_module.storage
    assert order is None
    unknown = storage.kv_get("order_outcome_unknown")
    assert unknown["symbol"] == "BTCUSDT" and unknown["side"] == "BUY"
    assert storage.kv_get("emergency_halt")["active"] is True
    assert storage.kv_get("emergency_halt")["level"] == "order_outcome_unknown"
    intents = storage.pending_order_intents("live")
    assert [(i["side"], i["status"]) for i in intents] == [("BUY", "UNKNOWN")]
    # P1-2: the held position's guard is released (not quarantined), so its
    # software exits are not disabled by the unresolved BUY.
    assert _guard_row("BTCUSDT") is None
    assert storage.get_position("BTCUSDT", mode="live")["qty"] == pytest.approx(0.01)


async def test_ambiguous_pyramid_buy_blocks_duplicate_buy(monkeypatch, buy_ready):
    ap, client = buy_ready
    client._spot = Spot(new_order=_disconnect, get_order=_timeout)
    _allow_final_gate(monkeypatch)
    assert await _pyramid_buy(ap) is None
    assert client._spot.calls.count("new_order") == 1

    # Even with the final gate forced open, the unresolved intent refuses a retry.
    assert await _pyramid_buy(ap) is None
    assert client._spot.calls.count("new_order") == 1
    assert "unresolved order intent" in ap.state.last_error
    assert len(ap_module.storage.pending_order_intents("live")) == 1


async def test_ambiguous_pyramid_buy_does_not_disable_existing_position_exit(monkeypatch, buy_ready):
    ap, client = buy_ready

    def new_order(**kwargs):
        if kwargs["side"] == "BUY":
            raise ConnectionError("connection reset")
        return {
            "symbol": "BTCUSDT", "orderId": 9, "clientOrderId": kwargs["newClientOrderId"],
            "status": "FILLED", "side": "SELL", "type": "MARKET",
            "origQty": kwargs["quantity"], "executedQty": kwargs["quantity"],
            "cummulativeQuoteQty": "400", "price": "0",
            "transactTime": int(time.time() * 1000),
        }

    client._spot = Spot(new_order=new_order, get_order=_timeout)
    monkeypatch.setattr(Autopilot, "_stop_allowed", lambda self, symbol: False)
    _allow_final_gate(monkeypatch)
    assert await _pyramid_buy(ap) is None
    storage = ap_module.storage
    assert storage.kv_get("emergency_halt")["active"] is True

    # The software risk exit for the pre-existing position still executes while
    # the BUY intent stays UNKNOWN and the halt stays active.
    order = await ap._submit("BTCUSDT", OrderSide.SELL, Decimal("0.01"), ["risk:stop_loss"])

    assert order is not None and order.filled_quantity == Decimal("0.01")
    assert storage.get_position("BTCUSDT", mode="live") is None
    assert [i["side"] for i in storage.pending_order_intents("live")] == ["BUY"]
    assert storage.kv_get("emergency_halt")["active"] is True
    assert _guard_row("BTCUSDT") is None
    assert (position_guards.get() or {}) == {}


async def test_confirmed_pyramid_buy_after_exception_updates_position(monkeypatch, buy_ready):
    ap, client = buy_ready
    filled = {}

    def get_order(**kwargs):
        filled.update({
            "symbol": "BTCUSDT", "orderId": 7, "clientOrderId": kwargs["origClientOrderId"],
            "status": "FILLED", "side": "BUY", "type": "MARKET",
            "origQty": "0.001", "executedQty": "0.001", "cummulativeQuoteQty": "50",
            "price": "0", "transactTime": int(time.time() * 1000),
        })
        return filled

    client._spot = Spot(new_order=_disconnect, get_order=get_order)
    _allow_final_gate(monkeypatch)

    order = await _pyramid_buy(ap)

    storage = ap_module.storage
    assert order is not None and order.filled_quantity == Decimal("0.001")
    assert storage.get_position("BTCUSDT", mode="live")["qty"] == pytest.approx(0.011)
    assert storage.pending_order_intents("live") == []
    assert storage.kv_get("order_outcome_unknown") is None
    assert _guard_row("BTCUSDT") is None


async def test_confirmed_absent_pyramid_buy_leaves_position_protected(monkeypatch, buy_ready):
    ap, client = buy_ready

    def absent(**_k):
        raise ClientError(400, -2013, "Order does not exist.", {})

    client._spot = Spot(new_order=_rate_limited, get_order=absent)
    _allow_final_gate(monkeypatch)

    assert await _pyramid_buy(ap) is None

    storage = ap_module.storage
    assert storage.pending_order_intents("live") == []
    assert storage.kv_get("order_outcome_unknown") is None
    assert storage.get_position("BTCUSDT", mode="live")["qty"] == pytest.approx(0.01)
    assert _guard_row("BTCUSDT") is None
    assert storage.kv_get(f"lock:{LIVE_BUY_RECONCILIATION_LOCK}") is None


async def test_ambiguous_sell_outcome_still_quarantines(monkeypatch, buy_ready):
    ap, client = buy_ready
    client._spot = Spot(new_order=_disconnect, get_order=_timeout)
    monkeypatch.setattr(Autopilot, "_stop_allowed", lambda self, symbol: False)

    order = await ap._submit("BTCUSDT", OrderSide.SELL, Decimal("0.01"), ["risk:stop_loss"])

    assert order is None
    assert _guard_row("BTCUSDT")["quarantined"] is True
