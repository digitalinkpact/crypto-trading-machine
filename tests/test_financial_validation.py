from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.config import Settings
from app.exchange import BinanceUSClient, OrderSide, OrderType
from app.financial import financial_decimal, validate_live_snapshot
from app.trading.portfolio import portfolio_snapshot
from app.trading.risk_manager import RiskManager
import app.trading.reconcile as reconcile
import app.trading.autopilot as autopilot_module
from tests.test_reconciliation_buy_gate import _ready_live_autopilot


@pytest.mark.parametrize("value", [
    None, True, "", "invalid", "NaN", "Infinity", "-Infinity",
    "-1", "1e1000", "1e-1000",
])
def test_invalid_financial_numbers_are_rejected(value):
    with pytest.raises(ValueError):
        financial_decimal(value, "value")


def test_zero_balance_is_allowed_but_zero_quantity_is_not():
    assert financial_decimal("0", "balance") == 0
    with pytest.raises(ValueError):
        financial_decimal("0", "quantity", positive=True)


class FakeClient:
    def __init__(self, balances, price="100"):
        self.balances = balances
        self.price = price

    async def account(self):
        return {"canTrade": True, "accountType": "SPOT", "balances": self.balances}

    async def ticker_price(self, _symbol):
        return self.price


@pytest.mark.parametrize("row", [
    {"asset": "USDT", "free": "NaN", "locked": "0"},
    {"asset": "USDT", "free": "Infinity", "locked": "0"},
    {"asset": "USDT", "free": "-Infinity", "locked": "0"},
    {"asset": "USDT", "free": "-1", "locked": "0"},
    {"asset": "USDT", "free": "1"},
    {"asset": "USDT", "free": "1e999", "locked": "0"},
])
async def test_invalid_exchange_balance_rejects_entire_snapshot(row):
    with pytest.raises(ValueError):
        await portfolio_snapshot(FakeClient([row]), mode="live")


@pytest.mark.parametrize("price", ["0", "-1", "NaN", "Infinity", "bad", None, "1e999"])
async def test_invalid_holding_price_rejects_entire_snapshot(price):
    balances = [
        {"asset": "USDT", "free": "10", "locked": "0"},
        {"asset": "BTC", "free": "1", "locked": "0"},
    ]
    with pytest.raises(ValueError):
        await portfolio_snapshot(FakeClient(balances, price), mode="live")


async def test_snapshot_retains_zero_balances_and_validates_totals():
    snapshot = await portfolio_snapshot(FakeClient([
        {"asset": "USDT", "free": "0", "locked": "5"},
        {"asset": "BTC", "free": "0", "locked": "0"},
    ]), mode="live")
    assert snapshot["usdt_cash"] == 0
    assert snapshot["total_usdt"] == 5
    assert snapshot["free_balances"]["BTC"] == 0
    validate_live_snapshot(snapshot)


@pytest.mark.parametrize("mutation", [
    lambda s: s["free_balances"].update(USDT=Decimal("101")),
    lambda s: s.update(usdt_cash=Decimal("99")),
    lambda s: s.update(total_usdt=Decimal("101")),
    lambda s: s.update(holdings=[{"asset": "BTC", "qty": 1, "price_usdt": 1, "value_usdt": 1}]),
    lambda s: s.update(free_balances={}),
])
def test_contradictory_snapshot_is_rejected(mutation):
    snapshot = {
        "total_usdt": Decimal("100"), "usdt_cash": Decimal("100"),
        "all_balances": {"USDT": Decimal("100")},
        "free_balances": {"USDT": Decimal("100")},
        "holdings": [], "can_trade": True, "account_type": "SPOT",
    }
    mutation(snapshot)
    with pytest.raises(ValueError):
        validate_live_snapshot(snapshot)


@pytest.mark.parametrize("field,value", [
    ("total_equity_usdt", Decimal("NaN")),
    ("total_equity_usdt", Decimal("Infinity")),
    ("entry_price", Decimal("0")),
    ("entry_price", Decimal("-1")),
    ("long_exposure_pct", float("nan")),
    ("long_exposure_pct", float("inf")),
    ("long_exposure_pct", -0.1),
    ("open_positions", -1),
])
def test_invalid_entry_sizing_is_rejected(field, value):
    args = dict(
        mode="live", total_equity_usdt=Decimal("1000"), open_positions=0,
        long_exposure_pct=0.1, entry_price=Decimal("100"), aggressive_mode=False,
    )
    args[field] = value
    assert not RiskManager().evaluate_entry(**args).allow


@pytest.mark.parametrize("qty", [Decimal("NaN"), Decimal("Infinity"), Decimal("0"), Decimal("-1")])
async def test_invalid_quantity_fails_final_buy_gate(monkeypatch, qty):
    ap = _ready_live_autopilot(monkeypatch)
    allowed, _, _ = await ap._final_live_buy_safety_check(symbol="BTCUSDT", qty=qty)
    assert not allowed


async def test_invalid_snapshot_does_not_clear_reconciliation(monkeypatch):
    async def snapshot(**_kwargs):
        return {"all_balances": {"USDT": "NaN"}, "holdings": []}

    monkeypatch.setattr(reconcile, "portfolio_snapshot", snapshot)
    monkeypatch.setattr(reconcile, "_halt_live_for_uncertainty", lambda *_args: None)
    result = await reconcile.reconcile_positions(mode="live")
    assert result["unresolved"] == 1
    assert any(state["symbol"] == "PORTFOLIO" for state in reconcile.storage.reconciliation_states())
    ap = _ready_live_autopilot(monkeypatch)
    assert not (await ap._final_live_buy_safety_check(symbol="BTCUSDT", qty=Decimal("1")))[0]


async def test_invalid_sell_response_is_quarantined():
    from app.trading.autopilot import Autopilot

    settings = Settings(trading_mode="live")
    client = BinanceUSClient(settings=settings)
    client._spot = MagicMock()
    client._spot.new_order.return_value = {
        "status": "FILLED", "orderId": 10, "executedQty": "NaN",
    }
    ap = Autopilot()
    acquired, name, owner = ap._acquire_managed_position_guard("BTCUSDT", "test-invalid-fill")
    assert acquired
    try:
        with pytest.raises(ValueError):
            await client.place_order(
                "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("1"),
                client_order_id="test-invalid-fill",
            )
    finally:
        ap._release_managed_position_guard(name, owner)
    guard = autopilot_module.storage.managed_position_recovery_snapshot("BTCUSDT")["guard"]
    assert guard["quarantined"] is True
    assert client._spot.new_order.call_count == 1


async def test_invalid_submission_response_retains_unknown_intent(monkeypatch):
    import app.trading.watchdog as watchdog

    settings = Settings(trading_mode="live")
    client = BinanceUSClient(settings=settings)
    client._spot = MagicMock()
    client._spot.new_order.return_value = {
        "status": "FILLED", "orderId": 10, "executedQty": "NaN",
    }
    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda: client)
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: settings)
    monkeypatch.setattr(watchdog, "trigger_emergency_halt", lambda *_a, **_kw: None)
    autopilot_module.storage.open_position(
        symbol="BTCUSDT", mode="live", qty=Decimal("1"),
        entry_price=Decimal("100"), agents=[],
    )
    ap = autopilot_module.Autopilot()
    ap.state.mode = "live"
    result = await ap._submit("BTCUSDT", OrderSide.SELL, Decimal("1"), ["test"])
    assert result is None
    intents = autopilot_module.storage.pending_order_intents("live")
    assert len(intents) == 1 and intents[0]["status"] == "UNKNOWN"
    assert client._spot.new_order.call_count == 1
    assert autopilot_module.storage.managed_position_recovery_snapshot("BTCUSDT")["guard"]["quarantined"]


@pytest.mark.parametrize("field,value", [
    ("qty", "NaN"), ("position_qty", "0"), ("price", "Infinity"),
    ("price", "-1"), ("fee", "-1"), ("qty", "1e1000"),
])
def test_invalid_fill_is_not_persisted(field, value):
    args = dict(
        symbol="BTCUSDT", side="BUY", qty="1", position_qty="1", price="100",
        client_order_id="invalid-fill", agents=[], fee="0",
    )
    args[field] = value
    with pytest.raises(ValueError):
        autopilot_module.storage.record_live_fill(**args)
    assert autopilot_module.storage.orders_count("live") == 0
    assert autopilot_module.storage.get_position("BTCUSDT", mode="live") is None
