"""LIVE protective exits are isolated from unrelated whole-account valuation failures.

A holding that cannot be valued (or a single invalid position record) must not
suppress stop-loss/take-profit/trailing exits for other, independently verified
positions — while BUY authorization and account-level decisions still require
the complete, strictly validated portfolio snapshot.
"""
from __future__ import annotations

import logging
import os
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.exchange import Order, OrderSide, OrderStatus, OrderType
from app.financial import exchange_asset_balance
from app.storage.db import managed_position_lock_name
from app.trading import autopilot as autopilot_module
from app.trading import risk
from app.trading import risk_loop
from app.trading.autopilot import Autopilot
from app.trading.execution_context import position_guards
from app.trading.portfolio import portfolio_snapshot as real_portfolio_snapshot

_SECRET = "test-secret-not-real"


def _settings(**overrides):
    values = dict(
        _env_file=None, live_mode=True, paper_trading=False, dry_run=False,
        live_buys_enabled=True, binance_api_key="test-key-not-real",
        binance_api_secret=_SECRET, live_price_enabled=True,
    )
    values.update(overrides)
    return Settings(**values)


class FakeExchange:
    """Read-only account/price double; no order placement is possible through it."""

    def __init__(self, balances: dict[str, str], prices: dict[str, object], *, raw_rows=None,
                 account_error: Exception | None = None):
        self.balances = balances
        self.prices = prices
        self.raw_rows = raw_rows or []
        self.account_error = account_error
        self.calls: list[str] = []

    async def account(self):
        self.calls.append("account")
        if self.account_error:
            raise self.account_error
        rows = [{"asset": a, "free": q, "locked": "0"} for a, q in self.balances.items()]
        return {"canTrade": True, "accountType": "SPOT", "balances": rows + self.raw_rows}

    async def ticker_price(self, symbol):
        self.calls.append(f"ticker_price:{symbol}")
        price = self.prices.get(symbol)
        if price is None:
            raise RuntimeError(f"no market for {symbol}")
        if isinstance(price, Exception):
            raise price
        return Decimal(str(price))

    async def open_orders(self, symbol=None):
        self.calls.append("open_orders")
        return []


@pytest.fixture
def live(monkeypatch):
    """Autopilot in LIVE mode over isolated storage with a simulated exchange."""
    storage = autopilot_module.storage
    settings = _settings()
    monkeypatch.setattr(risk_loop, "_task", SimpleNamespace(done=lambda: False))
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: settings)
    ap = Autopilot()
    ap.state.mode = "live"
    env = {"exchange": FakeExchange({"USDT": "1000"}, {}), "sells": [], "guards_at_submit": []}

    monkeypatch.setattr(autopilot_module, "BinanceUSClient", lambda *a, **k: env["exchange"])

    async def snapshot(*, mode):
        return await real_portfolio_snapshot(client=env["exchange"], mode=mode)

    monkeypatch.setattr(autopilot_module, "portfolio_snapshot", snapshot)

    async def no_atr(self, symbol):
        return None

    async def no_stop_reconcile(self):
        return None

    monkeypatch.setattr(Autopilot, "_atr_pct", no_atr)
    monkeypatch.setattr(Autopilot, "reconcile_protective_stops", no_stop_reconcile)
    monkeypatch.setattr(autopilot_module.filters, "round_qty", lambda symbol, qty: qty)
    monkeypatch.setattr(autopilot_module.filters, "meets_min", lambda symbol, qty, price: True)

    async def submit_locked(self, symbol, side, qty, agents, **_kwargs):
        name = managed_position_lock_name(symbol)
        guard = (position_guards.get() or {}).get(symbol.upper())
        env["guards_at_submit"].append(
            (symbol, guard is not None and guard.name == name
             and storage.kv_get(f"lock:{name}")["owner"] == guard.owner)
        )
        env["sells"].append((symbol, side, qty, tuple(agents)))
        return Order(symbol=symbol, side=side, type=OrderType.MARKET, quantity=qty,
                     client_order_id=f"ctm-{symbol}", status=OrderStatus.FILLED,
                     filled_quantity=qty, avg_fill_price=Decimal("1"))

    monkeypatch.setattr(Autopilot, "_submit_locked", submit_locked)
    env.update(ap=ap, storage=storage)
    return env


def _open(storage, symbol, qty, entry="100"):
    storage.open_position(symbol=symbol, mode="live", qty=float(qty), entry_price=float(entry), agents=["a"])


def _sold(env):
    return {symbol: qty for symbol, _side, qty, _agents in env["sells"]}


def _halt_active(storage) -> bool:
    halt = storage.kv_get("emergency_halt")
    return isinstance(halt, dict) and halt.get("active") is True


# ── per-asset balance validation ─────────────────────────────────────────


def _account(rows, **extra):
    return {"canTrade": True, "accountType": "SPOT", "balances": rows, **extra}


def test_asset_balance_ignores_unrelated_bad_rows_but_rejects_its_own():
    rows = [
        {"asset": "BTC", "free": "0.4", "locked": "0.1"},
        {"asset": "JUNK", "free": "NaN", "locked": "0"},
        "not-a-row",
        {"asset": "eth", "free": "1", "locked": "0"},
    ]
    assert exchange_asset_balance(_account(rows), "BTC") == (Decimal("0.5"), Decimal("0.4"))
    for asset in ("JUNK", "ETH", "SOL"):
        with pytest.raises(ValueError):
            exchange_asset_balance(_account(rows), asset)


@pytest.mark.parametrize(
    "account",
    [
        _account([{"asset": "BTC", "free": "1", "locked": "0"}] * 2),
        _account([{"asset": "BTC", "free": "inf", "locked": "0"}]),
        _account([{"asset": "BTC", "free": "1", "locked": "-1"}]),
        _account([{"asset": "BTC", "free": None, "locked": "0"}]),
        {"canTrade": True, "accountType": "MARGIN", "balances": [{"asset": "BTC", "free": "1", "locked": "0"}]},
        {"canTrade": "yes", "accountType": "SPOT", "balances": [{"asset": "BTC", "free": "1", "locked": "0"}]},
        {"canTrade": True, "accountType": "SPOT", "balances": "BTC=1"},
    ],
    ids=["duplicate", "non-finite", "negative", "missing", "not-spot", "bad-cantrade", "bad-structure"],
)
def test_asset_balance_rejects_unverifiable_own_balance(account):
    with pytest.raises(ValueError):
        exchange_asset_balance(account, "BTC")


# ── risk-loop isolation ──────────────────────────────────────────────────


async def test_unpriceable_unrelated_holding_no_longer_suppresses_exits(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    live["exchange"] = FakeExchange(
        {"USDT": "1000", "BTC": "0.5", "JUNK": "100"}, {"BTCUSDT": "90"}
    )

    outcome = await live["ap"]._run_risk_gates()

    assert _sold(live) == {"BTCUSDT": Decimal("0.5")}
    assert {"stage": "account_snapshot", "type": "ValueError"} in outcome["errors"]
    assert outcome["success"] is False  # keeps the final BUY gate's risk-loop check closed
    assert _halt_active(storage)


async def test_healthy_account_keeps_strict_snapshot_path_unchanged(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5"}, {"BTCUSDT": "90"})

    outcome = await live["ap"]._run_risk_gates()

    assert _sold(live) == {"BTCUSDT": Decimal("0.5")}
    assert outcome == {"success": True, "positions_evaluated": 1, "errors": []}
    assert not _halt_active(storage)
    assert live["exchange"].calls.count("account") == 1


async def test_live_risk_exit_never_sells_untracked_surplus(live):
    _open(live["storage"], "BTCUSDT", "0.5")
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.8"}, {"BTCUSDT": "90"})

    await live["ap"]._run_risk_gates()

    assert _sold(live) == {"BTCUSDT": Decimal("0.5")}


async def test_live_risk_exit_does_not_invent_dust_close(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    live["exchange"] = FakeExchange({"USDT": "1000"}, {"BTCUSDT": "90"})

    outcome = await live["ap"]._run_risk_gates()

    assert _sold(live) == {}
    assert storage.get_position("BTCUSDT", mode="live") is not None
    assert storage.closed_trades(mode="live") == []
    assert storage.reconciliation_states("live")[0]["reason"] == "risk_exit_balance_below_exchange_minimum"
    assert any(error["type"] == "UnresolvedDust" for error in outcome["errors"])
    assert _halt_active(storage)


@pytest.mark.parametrize("bad_price", [RuntimeError("ticker down"), "NaN", "inf", "0", "-5"])
async def test_invalid_or_non_finite_price_blocks_only_that_position(monkeypatch, live, bad_price):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    _open(storage, "ETHUSDT", "2")
    live["exchange"] = FakeExchange(
        {"USDT": "1000", "BTC": "0.5", "ETH": "2", "JUNK": "1"},
        {"BTCUSDT": bad_price, "ETHUSDT": "90"},
    )

    outcome = await live["ap"]._run_risk_gates()

    assert _sold(live) == {"ETHUSDT": Decimal("2")}
    assert any(e.get("stage") == "price" and e.get("symbol") == "BTCUSDT" for e in outcome["errors"])
    assert storage.get_position("BTCUSDT", mode="live") is not None


async def test_stale_websocket_price_is_not_used(monkeypatch, live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    monkeypatch.setitem(
        autopilot_module.live_prices._prices, "BTCUSDT", (Decimal("50"), time.time() - 3600)
    )
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5", "JUNK": "1"}, {"BTCUSDT": "101"})

    outcome = await live["ap"]._run_risk_gates()
    assert _sold(live) == {}  # the stale 50 would have been a stop-loss; fresh 101 is not

    live["exchange"].prices = {}
    outcome = await live["ap"]._run_risk_gates()
    assert _sold(live) == {}
    assert any(e.get("stage") == "price" and e.get("symbol") == "BTCUSDT" for e in outcome["errors"])


@pytest.mark.parametrize(
    ("balances", "raw_rows"),
    [
        ({"USDT": "1000", "JUNK": "1"}, []),                                           # missing
        ({"USDT": "1000", "JUNK": "1", "BTC": "0.5"}, [{"asset": "BTC", "free": "9", "locked": "0"}]),  # duplicate
        ({"USDT": "1000", "JUNK": "1", "BTC": "NaN"}, []),                             # non-finite
    ],
    ids=["missing", "duplicate", "non-finite"],
)
async def test_unverified_balance_never_produces_a_sell_or_stale_close(live, balances, raw_rows):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    live["exchange"] = FakeExchange(balances, {"BTCUSDT": "90"}, raw_rows=raw_rows)

    outcome = await live["ap"]._run_risk_gates()

    assert _sold(live) == {}
    assert {"stage": "balances", "symbol": "BTCUSDT", "type": "BalanceUnverified"} in outcome["errors"]
    position = storage.get_position("BTCUSDT", mode="live")
    assert position is not None and Decimal(str(position["qty"])) == Decimal("0.5")
    assert storage.kv_get(f"lock:{managed_position_lock_name('BTCUSDT')}") is None
    assert _halt_active(storage)


async def test_positions_are_evaluated_independently(monkeypatch, live, caplog):
    storage = live["storage"]
    for symbol, qty in (("BTCUSDT", "0.5"), ("ETHUSDT", "2"), ("SOLUSDT", "10"), ("ADAUSDT", "100")):
        _open(storage, symbol, qty)
    real_all_positions = storage.all_positions

    def with_invalid_record():
        rows = real_all_positions()
        return [{**row, "qty": float("nan")} if row["symbol"] == "ADAUSDT" else row for row in rows]

    monkeypatch.setattr(storage, "all_positions", with_invalid_record)
    live["exchange"] = FakeExchange(
        {"USDT": "1000", "BTC": "0.5", "ETH": "2", "JUNK": "1"},  # SOL row missing
        {"BTCUSDT": "90", "ETHUSDT": "90", "SOLUSDT": "90", "ADAUSDT": "90"},
    )
    caplog.set_level(logging.INFO)

    outcome = await live["ap"]._run_risk_gates()

    assert _sold(live) == {"BTCUSDT": Decimal("0.5"), "ETHUSDT": Decimal("2")}
    errors = outcome["errors"]
    assert {"stage": "position", "symbol": "ADAUSDT", "type": "InvalidPosition"} in errors
    assert {"stage": "balances", "symbol": "SOLUSDT", "type": "BalanceUnverified"} in errors
    assert {"stage": "account_snapshot", "type": "ValueError"} in errors
    assert not any(e.get("symbol") in {"BTCUSDT", "ETHUSDT"} for e in errors)
    log_text = caplog.text
    assert "ADAUSDT" in log_text and "SOLUSDT" in log_text and _SECRET not in log_text


async def test_stop_loss_take_profit_and_trailing_remain_intact_in_isolated_path(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "1")   # stop-loss: -10%
    _open(storage, "ETHUSDT", "2")   # TP1: +10% -> partial slice only
    _open(storage, "SOLUSDT", "4")   # trailing: HWM 130, now 125, TP1/TP2 taken
    risk.mark_tp1_taken("SOLUSDT")
    risk.mark_tp2_taken("SOLUSDT")
    risk.update_hwm("SOLUSDT", Decimal("130"))
    live["exchange"] = FakeExchange(
        {"USDT": "1000", "BTC": "1", "ETH": "2", "SOL": "4", "JUNK": "1"},
        {"BTCUSDT": "90", "ETHUSDT": "110", "SOLUSDT": "125"},
    )

    await live["ap"]._run_risk_gates()

    reasons = {symbol: agents for symbol, _side, _qty, agents in live["sells"]}
    assert _sold(live) == {"BTCUSDT": Decimal("1"), "ETHUSDT": Decimal("1.0"), "SOLUSDT": Decimal("4")}
    assert reasons == {
        "BTCUSDT": ("risk:stop_loss",),
        "ETHUSDT": ("risk:take_profit_1",),
        "SOLUSDT": ("risk:trailing_stop",),
    }
    assert all(side is OrderSide.SELL for _s, side, _q, _a in live["sells"])


async def test_partial_exit_never_exceeds_verified_free_balance(live):
    storage = live["storage"]
    _open(storage, "ETHUSDT", "2")
    live["exchange"] = FakeExchange({"USDT": "1000", "ETH": "0.6", "JUNK": "1"}, {"ETHUSDT": "110"})

    await live["ap"]._run_risk_gates()

    assert _sold(live) == {"ETHUSDT": Decimal("0.6")}  # TP1 slice is 1.0, but only 0.6 is free


async def test_unresolved_exit_intent_blocks_new_sell(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    storage.record_order_intent({
        "client_order_id": "ctm-prev", "mode": "live", "symbol": "BTCUSDT", "side": "SELL", "qty": "0.5",
    })
    storage.update_order_intent("ctm-prev", "UNKNOWN", {})
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5", "JUNK": "1"}, {"BTCUSDT": "90"})

    await live["ap"]._run_risk_gates()

    assert live["sells"] == []
    assert [i["client_order_id"] for i in storage.pending_order_intents("live")] == ["ctm-prev"]


async def test_quarantined_position_is_not_sold(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    name = managed_position_lock_name("BTCUSDT")
    assert storage.try_acquire_lock(name, ttl_seconds=60, owner="77777-prior")
    storage.quarantine_managed_position(name, "77777-prior", reason="prior SELL unresolved")
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5", "JUNK": "1"}, {"BTCUSDT": "90"})

    outcome = await live["ap"]._run_risk_gates()

    assert live["sells"] == []
    assert {"stage": "managed_position_lock", "symbol": "BTCUSDT", "type": "LockBusy"} in outcome["errors"]
    assert storage.kv_get(f"lock:{name}")["quarantine_reason"] == "prior SELL unresolved"


async def test_position_lock_held_by_live_owner_serializes_exit(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    name = managed_position_lock_name("BTCUSDT")
    owner = f"{os.getpid()}-other-operation"
    assert storage.try_acquire_lock(name, ttl_seconds=60, owner=owner)
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5", "JUNK": "1"}, {"BTCUSDT": "90"})

    outcome = await live["ap"]._run_risk_gates()

    assert live["sells"] == []
    assert {"stage": "managed_position_lock", "symbol": "BTCUSDT", "type": "LockBusy"} in outcome["errors"]
    guard = storage.kv_get(f"lock:{name}")
    assert guard["owner"] == owner and guard["quarantined"] is False


async def test_exit_is_submitted_only_under_the_risk_loops_own_position_guard(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5", "JUNK": "1"}, {"BTCUSDT": "90"})

    await live["ap"]._run_risk_gates()

    assert live["guards_at_submit"] == [("BTCUSDT", True)]
    assert storage.kv_get(f"lock:{managed_position_lock_name('BTCUSDT')}") is None  # released


async def test_concurrent_submission_lock_prevents_conflicting_exit(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    assert storage.try_acquire_lock("order:live:BTCUSDT:SELL", ttl_seconds=60, owner=f"{os.getpid()}-x")
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5", "JUNK": "1"}, {"BTCUSDT": "90"})

    await live["ap"]._run_risk_gates()

    assert live["sells"] == []


async def test_account_fetch_failure_still_evaluates_nothing(live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    live["exchange"] = FakeExchange({}, {"BTCUSDT": "90"}, account_error=RuntimeError("down"))

    outcome = await live["ap"]._run_risk_gates()

    assert live["sells"] == []
    assert outcome["positions_evaluated"] == 0 and outcome["success"] is False
    assert _halt_active(storage)


async def test_skipped_positions_and_unrelated_state_are_not_mutated(monkeypatch, live):
    storage = live["storage"]
    _open(storage, "BTCUSDT", "0.5")
    _open(storage, "SOLUSDT", "10")
    storage.kv_set("hwm:SOLUSDT", "111")
    before_sol = storage.get_position("SOLUSDT", mode="live")
    before_kv = {k: storage.kv_get(k) for k in ("hwm:SOLUSDT", "drawdown_halt", "entry_status")}
    live["exchange"] = FakeExchange({"USDT": "1000", "BTC": "0.5", "JUNK": "1"}, {"BTCUSDT": "90", "SOLUSDT": "90"})

    await live["ap"]._run_risk_gates()

    assert storage.get_position("SOLUSDT", mode="live") == before_sol
    assert {k: storage.kv_get(k) for k in before_kv} == before_kv
    assert storage.kv_get(f"lock:{managed_position_lock_name('SOLUSDT')}") is None
    assert storage.reconciliation_states() == []


# ── whole-account decisions stay strict ──────────────────────────────────


async def test_unpriceable_holding_still_blocks_buy_authorization(monkeypatch, live):
    storage, ap = live["storage"], live["ap"]
    ap.state.running, ap.state.starting_balance_usdt = True, Decimal("1000")
    monkeypatch.setattr(autopilot_module.filters, "_loaded", True)
    monkeypatch.setitem(autopilot_module.filters._info, "BTCUSDT", {
        "status": "TRADING", "step_size": Decimal("0.00001"),
        "min_qty": Decimal("0.00001"), "min_notional": Decimal("10"),
    })
    monkeypatch.setattr(autopilot_module.filters, "meets_min", lambda symbol, qty, price: True)
    for key in ("drawdown_halt", "emergency_halt", "tick_protection"):
        storage.kv_set(key, {"active": False})
    storage.kv_set("entry_status", {"entry_halted": False, "reasons": []})
    storage.kv_set("risk_loop_status", {"success": True, "errors": []})
    storage.kv_set("risk_loop_last_run", time.time())

    live["exchange"] = FakeExchange({"USDT": "1000", "JUNK": "1"}, {"BTCUSDT": "50000"})
    allowed, reason, detail = await ap._final_live_buy_safety_check(symbol="BTCUSDT", qty=Decimal("0.001"))
    assert (allowed, reason) == (False, "final_safety_check_failed")
    assert "JUNKUSDT" in detail["exception"]

    live["exchange"] = FakeExchange({"USDT": "1000"}, {"BTCUSDT": "50000"})
    _allowed, healthy_reason, _ = await ap._final_live_buy_safety_check(symbol="BTCUSDT", qty=Decimal("0.001"))
    assert healthy_reason != "final_safety_check_failed"


async def test_unpriceable_holding_still_trips_account_level_circuit_breaker(live):
    ap = live["ap"]
    ap.state.starting_balance_usdt = Decimal("1000")
    live["exchange"] = FakeExchange({"USDT": "1000", "JUNK": "1"}, {})

    assert await ap._check_circuit_breaker() is True
    assert "breaker portfolio fetch failed" in ap.state.last_error

    live["exchange"] = FakeExchange({"USDT": "1000"}, {})
    assert await ap._check_circuit_breaker() is False
