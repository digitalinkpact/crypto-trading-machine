from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.trading.autopilot as autopilot_module
import app.trading.reconcile as reconcile_module
from app.trading import risk_loop
from app.exchange import Order, OrderSide, OrderStatus, OrderType
from app.signals import EntryStatus
from app.trading.autopilot import Autopilot


def _ready_live_autopilot(monkeypatch) -> Autopilot:
    autopilot = Autopilot()
    autopilot.state.mode = "live"
    autopilot.state.running = True
    autopilot.state.starting_balance_usdt = Decimal("1000")

    values = {
        "drawdown_halt": {"active": False},
        "emergency_halt": {"active": False},
        "tick_protection": {"active": False},
        "entry_status": {"entry_halted": False},
        "risk_loop_status": {"success": True},
        "risk_loop_last_run": time.time(),
    }

    class Settings:
        live_buys_enabled = True
        emergency_halt_enabled = False
        risk_manager_loop_seconds = 15
        autopilot_tick_timeout_seconds = 50

    class RiskManager:
        def evaluate_entry(self, **_kwargs):
            return SimpleNamespace(
                allow=True, reason="ok", notional_usdt=Decimal("1000")
            )

    async def snapshot(**_kwargs):
        return {
            "usdt_cash": Decimal("1000"),
            "total_usdt": Decimal("1000"),
            "all_balances": {"USDT": Decimal("1000")},
            "free_balances": {"USDT": Decimal("1000")},
            "holdings": [],
            "can_trade": True,
            "account_type": "SPOT",
        }

    async def count_positions(**_kwargs):
        return 0, set()

    async def price(_symbol):
        return Decimal("100")

    monkeypatch.setattr(autopilot_module, "get_settings", lambda: Settings())
    monkeypatch.setattr(risk_loop, "_task", SimpleNamespace(done=lambda: False))
    monkeypatch.setattr(autopilot_module, "RiskManager", RiskManager)
    monkeypatch.setattr(autopilot_module.storage, "kv_get", lambda key: values.get(key))
    monkeypatch.setattr(autopilot_module.filters, "_loaded", True)
    monkeypatch.setattr(autopilot_module.filters, "is_listed", lambda _symbol: True)
    monkeypatch.setattr(autopilot_module.filters, "meets_min", lambda *_args: True)
    monkeypatch.setattr(autopilot_module, "portfolio_snapshot", snapshot)
    monkeypatch.setattr(autopilot, "_price", price)
    monkeypatch.setattr(autopilot, "_count_non_dust_positions", count_positions)
    monkeypatch.setattr(autopilot, "_aggressive_mode_active", lambda: (False, ""))
    return autopilot


@pytest.mark.parametrize("emergency_halt_enabled", [True, False])
async def test_unresolved_reconciliation_blocks_buy_independent_of_emergency_halt(
    monkeypatch, emergency_halt_enabled,
):
    autopilot = _ready_live_autopilot(monkeypatch)

    settings = SimpleNamespace(
        live_buys_enabled=True,
        emergency_halt_enabled=emergency_halt_enabled,
        risk_manager_loop_seconds=15,
        autopilot_tick_timeout_seconds=50,
    )
    monkeypatch.setattr(autopilot_module, "get_settings", lambda: settings)
    autopilot_module.storage.mark_reconciliation_unresolved(
        mode="live", symbol="BTCUSDT", reason="test_unresolved"
    )

    allowed, reason, detail = await autopilot._final_live_buy_safety_check(
        symbol="ETHUSDT", qty=Decimal("1")
    )

    assert not allowed
    assert reason == "reconciliation_unresolved"
    assert detail["reconciliation_states"][0]["symbol"] == "BTCUSDT"


@pytest.mark.parametrize("state", ["UNKNOWN", "FILLS_PENDING"])
async def test_unresolved_order_or_fill_evidence_blocks_all_live_buys(monkeypatch, state):
    autopilot = _ready_live_autopilot(monkeypatch)
    monkeypatch.setattr(autopilot_module.storage, "reconciliation_states", lambda: [])
    client_order_id = f"ctm-unresolved-{uuid4().hex}"
    autopilot_module.storage.record_order_intent({
        "client_order_id": client_order_id, "mode": "live", "symbol": "BTCUSDT",
        "side": "BUY", "qty": "1",
    })
    if state == "UNKNOWN":
        autopilot_module.storage.update_order_intent(client_order_id, state, {})
    else:
        autopilot_module.storage.update_order_intent(
            client_order_id, "FILLED", {}, recorded=True
        )
        autopilot_module.storage.upsert_fill_reconciliation({
            "client_order_id": client_order_id, "mode": "live", "symbol": "BTCUSDT",
            "side": "BUY", "stage": state,
        })

    allowed, reason, _detail = await autopilot._final_live_buy_safety_check(
        symbol="ETHUSDT", qty=Decimal("1")
    )

    assert not allowed
    assert reason == "unresolved_order_intents"


async def test_dead_inprocess_risk_worker_blocks_live_buy(monkeypatch):
    autopilot = _ready_live_autopilot(monkeypatch)
    monkeypatch.setattr(risk_loop, "_task", SimpleNamespace(done=lambda: True))

    allowed, reason, _detail = await autopilot._final_live_buy_safety_check(
        symbol="ETHUSDT", qty=Decimal("1")
    )

    assert not allowed
    assert reason == "risk_loop_worker_unavailable"


async def test_multiple_reconciliation_states_block_if_any_are_unresolved(monkeypatch):
    autopilot = _ready_live_autopilot(monkeypatch)
    autopilot_module.storage.mark_reconciliation_unresolved(
        mode="live", symbol="BTCUSDT", reason="first_issue"
    )
    autopilot_module.storage.mark_reconciliation_unresolved(
        mode="paper", symbol="ETHUSDT", reason="second_issue"
    )

    allowed, reason, detail = await autopilot._final_live_buy_safety_check(
        symbol="SOLUSDT", qty=Decimal("1")
    )

    assert not allowed
    assert reason == "reconciliation_unresolved"
    assert {state["symbol"] for state in detail["reconciliation_states"]} == {
        "BTCUSDT", "ETHUSDT"
    }


async def test_verified_cleared_reconciliation_allows_buy_when_other_gates_pass(monkeypatch):
    autopilot = _ready_live_autopilot(monkeypatch)
    autopilot_module.storage.mark_reconciliation_unresolved(
        mode="live", symbol="BTCUSDT", reason="test_issue"
    )
    autopilot_module.storage.clear_reconciliation_unresolved("live", "BTCUSDT")

    allowed, reason, _detail = await autopilot._final_live_buy_safety_check(
        symbol="ETHUSDT", qty=Decimal("1")
    )

    assert allowed
    assert reason == "ok"


@pytest.mark.parametrize(
    "state_value",
    [None, "invalid", [None], [{"mode": "live", "symbol": "BTCUSDT"}]],
)
async def test_missing_or_malformed_reconciliation_state_fails_closed(
    monkeypatch, state_value,
):
    autopilot = _ready_live_autopilot(monkeypatch)
    monkeypatch.setattr(
        autopilot_module.storage, "reconciliation_states", lambda: state_value
    )

    allowed, reason, _detail = await autopilot._final_live_buy_safety_check(
        symbol="BTCUSDT", qty=Decimal("1")
    )

    assert not allowed
    assert reason in {
        "reconciliation_state_unavailable",
        "reconciliation_unresolved",
    }


async def test_reconciliation_database_read_failure_fails_closed(monkeypatch):
    autopilot = _ready_live_autopilot(monkeypatch)

    def fail_read():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        autopilot_module.storage, "reconciliation_states", fail_read
    )
    allowed, reason, detail = await autopilot._final_live_buy_safety_check(
        symbol="BTCUSDT", qty=Decimal("1")
    )

    assert not allowed
    assert reason == "reconciliation_state_unavailable"
    assert detail["reconciliation_state_error"] == "RuntimeError"


@pytest.mark.parametrize("entry_path", ["_submit", "_submit_locked"])
async def test_all_live_buy_submission_paths_check_reconciliation_state(
    monkeypatch, entry_path,
):
    autopilot = _ready_live_autopilot(monkeypatch)
    autopilot_module.storage.mark_reconciliation_unresolved(
        mode="live", symbol="BTCUSDT", reason="test_issue"
    )
    client_constructions = []
    monkeypatch.setattr(
        autopilot_module,
        "BinanceUSClient",
        lambda: client_constructions.append("constructed"),
    )

    submit = getattr(autopilot, entry_path)
    result = await submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), ["test"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )

    assert result is None
    assert client_constructions == []


async def test_reconciliation_and_live_buy_submission_are_serialized(monkeypatch):
    autopilot = _ready_live_autopilot(monkeypatch)
    snapshot_started = asyncio.Event()
    finish_snapshot = asyncio.Event()
    client_constructions = []

    async def snapshot(**_kwargs):
        snapshot_started.set()
        await finish_snapshot.wait()
        return {
            "all_balances": {"DOGE": Decimal("100"), "USDT": Decimal("10")},
            "holdings": [
                {
                    "asset": "DOGE", "qty": Decimal("100"),
                    "value_usdt": Decimal("50"),
                },
            ],
        }

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", snapshot)
    monkeypatch.setattr(
        autopilot_module,
        "BinanceUSClient",
        lambda: client_constructions.append("constructed"),
    )
    monkeypatch.setattr(
        reconcile_module, "_halt_live_for_uncertainty",
        lambda *_args: None,
    )

    reconciliation = asyncio.create_task(
        reconcile_module.reconcile_positions(mode="live")
    )
    await snapshot_started.wait()

    during_reconciliation = await autopilot._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), ["test"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )
    assert during_reconciliation is None
    assert client_constructions == []

    finish_snapshot.set()
    result = await reconciliation
    assert result["unresolved"] == 1

    after_reconciliation = await autopilot._submit(
        "BTCUSDT", OrderSide.BUY, Decimal("1"), ["test"],
        entry_status=EntryStatus.BUY_CONFIRMED,
    )
    assert after_reconciliation is None
    assert client_constructions == []


async def test_protective_sell_does_not_use_reconciliation_buy_gate(monkeypatch):
    autopilot = _ready_live_autopilot(monkeypatch)
    client_calls = []
    position = {
        "symbol": "BTCUSDT", "mode": "live", "qty": Decimal("1"),
        "entry_price": Decimal("100"), "entry_ts": "2026-01-01T00:00:00+00:00",
    }

    class Client:
        def generate_client_order_id(self):
            return "protective-sell-test"

        async def place_order(self, **kwargs):
            client_calls.append(kwargs)
            return Order(
                symbol="BTCUSDT", side=OrderSide.SELL, type=OrderType.MARKET,
                quantity=Decimal("1"), client_order_id=kwargs["client_order_id"],
                status=OrderStatus.FILLED, filled_quantity=Decimal("1"),
                avg_fill_price=Decimal("100"),
            )

    monkeypatch.setattr(autopilot_module, "BinanceUSClient", Client)
    monkeypatch.setattr(
        autopilot_module.storage, "pending_order_intents", lambda _mode: []
    )
    monkeypatch.setattr(
        autopilot_module.storage, "get_position", lambda *_args, **_kwargs: position
    )
    monkeypatch.setattr(
        autopilot_module.storage, "all_positions", lambda: [position]
    )
    monkeypatch.setattr(
        autopilot_module.storage, "record_live_fill", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        autopilot_module.storage, "reconciliation_states",
        lambda: (_ for _ in ()).throw(AssertionError("SELL must not use BUY gate")),
    )
    monkeypatch.setattr(autopilot_module.risk, "mfe_mae_pct", lambda *_args: (0, 0))

    order = await autopilot._submit(
        "BTCUSDT", OrderSide.SELL, Decimal("1"), ["risk:stop_loss"]
    )

    assert order is not None
    assert order.status == OrderStatus.FILLED
    assert len(client_calls) == 1
