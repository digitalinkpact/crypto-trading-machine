"""Tests for the watchdog engine (app/trading/watchdog.py) — the emergency-halt
escalation ladder consulted by Autopilot.tick(), and the public
trigger_emergency_halt() entry point other modules (e.g. Autopilot's
order-outcome-unknown protocol) use to escalate into the same halt mechanism.
"""
from __future__ import annotations

import pytest
from types import SimpleNamespace

import app.trading.watchdog as watchdog


def setup_function(_fn) -> None:
    # Each test starts from a clean streak state so tests don't leak into
    # each other via the module-level counters.
    watchdog._FAIL_STREAKS.clear()
    watchdog._HEALTHY_STREAK = 0


def test_emergency_halt_trigger_and_clear_roundtrip(monkeypatch):
    kv_state: dict = {}
    monkeypatch.setattr(watchdog.storage, "kv_get", lambda key, default=None: kv_state.get(key, default))
    monkeypatch.setattr(watchdog.storage, "kv_set", lambda key, value: kv_state.__setitem__(key, value))

    assert not kv_state.get("emergency_halt", {}).get("active")

    watchdog.trigger_emergency_halt("binance_alive unhealthy for 3 consecutive checks")
    assert kv_state["emergency_halt"]["active"] is True
    assert "binance_alive" in kv_state["emergency_halt"]["reason"]
    assert kv_state["emergency_halt"]["level"] == "new_entries_blocked"

    # Triggering again while already active must not overwrite the reason/since.
    first_since = kv_state["emergency_halt"]["since"]
    watchdog.trigger_emergency_halt("a different reason")
    assert kv_state["emergency_halt"]["since"] == first_since
    watchdog._maybe_clear_emergency_halt()
    assert kv_state["emergency_halt"]["active"] is False
    assert "cleared_at" in kv_state["emergency_halt"]


def test_watchdog_restarts_dead_inprocess_risk_worker(monkeypatch):
    from app.trading import risk_loop

    running_task = SimpleNamespace(done=lambda: False)
    starts = []
    monkeypatch.setattr(watchdog, "get_settings", lambda: SimpleNamespace(risk_loop_in_process_enabled=True))
    monkeypatch.setattr(risk_loop, "_task", None)

    def start():
        starts.append(True)
        monkeypatch.setattr(risk_loop, "_task", running_task)

    monkeypatch.setattr(risk_loop, "start", start)

    assert watchdog._restart_stopped_risk_loop() is True
    assert starts == [True]


def test_watchdog_does_not_start_inprocess_risk_worker_in_standalone_mode(monkeypatch):
    from app.trading import risk_loop

    starts = []
    monkeypatch.setattr(watchdog, "get_settings", lambda: SimpleNamespace(risk_loop_in_process_enabled=False))
    monkeypatch.setattr(risk_loop, "start", lambda: starts.append(True))

    assert watchdog._restart_stopped_risk_loop() is False
    assert starts == []


def test_emergency_halt_trigger_with_order_outcome_unknown_level(monkeypatch):
    kv_state: dict = {}
    monkeypatch.setattr(watchdog.storage, "kv_get", lambda key, default=None: kv_state.get(key, default))
    monkeypatch.setattr(watchdog.storage, "kv_set", lambda key, value: kv_state.__setitem__(key, value))

    watchdog.trigger_emergency_halt(
        "order outcome unknown for BTCUSDT BUY coid=abc123", level="order_outcome_unknown",
    )
    assert kv_state["emergency_halt"]["level"] == "order_outcome_unknown"

    watchdog._maybe_clear_emergency_halt()
    assert kv_state["emergency_halt"]["active"] is True


def test_maybe_clear_emergency_halt_noop_when_not_active(monkeypatch):
    kv_state: dict = {"emergency_halt": {"active": False}}
    monkeypatch.setattr(watchdog.storage, "kv_get", lambda key, default=None: kv_state.get(key, default))
    set_calls = []
    monkeypatch.setattr(watchdog.storage, "kv_set", lambda key, value: set_calls.append((key, value)))

    watchdog._maybe_clear_emergency_halt()
    assert set_calls == []  # nothing to clear — must not write


def test_tick_protection_engage_and_clear(monkeypatch):
    kv_state: dict = {}
    monkeypatch.setattr(watchdog.storage, "kv_get", lambda key, default=None: kv_state.get(key, default))
    monkeypatch.setattr(watchdog.storage, "kv_set", lambda key, value: kv_state.__setitem__(key, value))

    watchdog.engage_tick_protection("trade_loop_stale", detail="age=999s")
    assert kv_state["tick_protection"]["active"] is True
    assert kv_state["tick_protection"]["reason"] == "trade_loop_stale"
    assert kv_state["tick_protection"]["detail"] == "age=999s"

    watchdog._maybe_clear_tick_protection()
    assert kv_state["tick_protection"]["active"] is False
    assert "cleared_at" in kv_state["tick_protection"]


def test_record_component_heartbeats_writes_all_components(monkeypatch):
    calls: list[tuple[str, bool, dict]] = []

    def _record(*, component: str, healthy: bool, detail: dict):
        calls.append((component, healthy, detail))

    monkeypatch.setattr(watchdog.storage, "record_component_heartbeat", _record)
    status = {
        "timestamp": "2026-01-01T00:00:00+00:00",
        "scheduler_alive": True,
        "websocket_alive": True,
        "stale_price": False,
        "risk_loop_alive": True,
        "trade_loop_alive": False,
        "binance_alive": True,
        "actions": ["x"],
        "emergency_halt": True,
        "emergency_halt_level": "new_entries_blocked",
    }

    watchdog._record_component_heartbeats(status)

    names = {name for name, _healthy, _detail in calls}
    assert names == {
        "scheduler",
        "websocket",
        "watchdog",
        "risk_manager",
        "tick_execution",
        "api_connectivity",
    }
    tick = [c for c in calls if c[0] == "tick_execution"][0]
    assert tick[1] is False


async def test_verify_safe_to_resume_fails_when_open_orders_raises(monkeypatch):
    async def _bad_snapshot(mode):
        return {"usdt_cash": "10", "total_usdt": "10"}

    monkeypatch.setattr("app.trading.portfolio.portfolio_snapshot", _bad_snapshot)
    monkeypatch.setattr(watchdog.storage, "all_positions", lambda: [])

    class _BoomClient:
        async def open_orders(self):
            raise ConnectionError("still down")

    monkeypatch.setattr(watchdog, "BinanceUSClient", lambda: _BoomClient())

    safe, detail = await watchdog._verify_safe_to_resume("live")
    assert safe is False
    assert "open-order verification failed" in detail


@pytest.mark.parametrize("orders", [None, {"invalid": "response"}, ["invalid"], [{"symbol": "BTCUSDT"}]])
async def test_verify_safe_to_resume_rejects_malformed_or_unowned_orders(monkeypatch, orders):
    from types import SimpleNamespace

    async def snapshot(mode):
        return {"usdt_cash": "10", "total_usdt": "10"}

    class Client:
        async def open_orders(self):
            return orders

    monkeypatch.setattr("app.trading.portfolio.portfolio_snapshot", snapshot)
    monkeypatch.setattr(watchdog.storage, "all_positions", lambda: [])
    monkeypatch.setattr(watchdog, "BinanceUSClient", Client)
    monkeypatch.setattr(watchdog, "get_settings", lambda: SimpleNamespace(exchange_native_stops_enabled=False))
    safe, _detail = await watchdog._verify_safe_to_resume("live")
    assert safe is False


async def test_verify_safe_to_resume_rejects_negative_stop_execution(monkeypatch):
    from types import SimpleNamespace
    from app.trading.protective_stops import stop_coid

    async def snapshot(mode):
        return {"usdt_cash": "10", "total_usdt": "10", "all_balances": {"ADA": "1"}}

    position = {"symbol": "ADAUSDT", "mode": "live", "qty": "1", "entry_ts": "t1"}
    order = {
        "clientOrderId": stop_coid("pstop-", "ADAUSDT", "t1"), "symbol": "ADAUSDT",
        "side": "SELL", "type": "STOP_LOSS", "status": "NEW", "origQty": "0.5",
        "executedQty": "-0.5", "stopPrice": "1",
    }
    class Client:
        async def open_orders(self):
            return [order]

    monkeypatch.setattr("app.trading.portfolio.portfolio_snapshot", snapshot)
    monkeypatch.setattr(watchdog.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(watchdog, "BinanceUSClient", Client)
    monkeypatch.setattr(watchdog, "get_settings", lambda: SimpleNamespace(
        exchange_native_stops_enabled=True, exchange_stop_coid_prefix="pstop-",
        exchange_stop_allowed=lambda _symbol: True,
    ))
    safe, _detail = await watchdog._verify_safe_to_resume("live")
    assert safe is False


@pytest.mark.asyncio
async def test_verify_safe_to_resume_blocks_when_protective_stop_is_missing(monkeypatch):
    from types import SimpleNamespace

    async def _snapshot(mode):
        return {"usdt_cash": "10", "total_usdt": "10"}

    position = {
        "symbol": "APTUSDT", "mode": "live", "qty": "33.433312",
        "entry_ts": "2026-10-22T00:00:00+00:00",
    }
    monkeypatch.setattr("app.trading.portfolio.portfolio_snapshot", _snapshot)
    monkeypatch.setattr(watchdog.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(
        watchdog,
        "get_settings",
        lambda: SimpleNamespace(
            exchange_native_stops_enabled=True,
            exchange_stop_coid_prefix="pstop-",
            exchange_stop_allowed=lambda _symbol: True,
        ),
    )

    class _Client:
        async def open_orders(self):
            return []

    monkeypatch.setattr(watchdog, "BinanceUSClient", lambda: _Client())
    safe, detail = await watchdog._verify_safe_to_resume("live")

    assert safe is False
    assert "protective stop missing" in detail


@pytest.mark.asyncio
async def test_verify_safe_to_resume_requires_stop_to_cover_position(monkeypatch):
    from decimal import Decimal
    from types import SimpleNamespace

    from app.exchange.filters import filters
    from app.trading.protective_stops import stop_coid

    async def _snapshot(mode):
        return {"usdt_cash": "10", "total_usdt": "10", "all_balances": {"APT": "33.436378"}}

    position = {
        "symbol": "APTUSDT", "mode": "live", "qty": "33.433312",
        "entry_ts": "2026-10-22T00:00:00+00:00",
    }
    coid = stop_coid("pstop-", position["symbol"], position["entry_ts"])
    monkeypatch.setattr("app.trading.portfolio.portfolio_snapshot", _snapshot)
    monkeypatch.setattr(watchdog.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(filters, "_loaded", True)
    monkeypatch.setattr(filters, "round_qty", lambda _symbol, _qty: Decimal("33.43"))
    monkeypatch.setattr(
        watchdog,
        "get_settings",
        lambda: SimpleNamespace(
            exchange_native_stops_enabled=True,
            exchange_stop_coid_prefix="pstop-",
            exchange_stop_allowed=lambda _symbol: True,
        ),
    )

    class _Client:
        async def open_orders(self):
            return [{
                "clientOrderId": coid, "symbol": "APTUSDT", "side": "SELL",
                "type": "STOP_LOSS", "status": "NEW", "origQty": "33.43",
                "executedQty": "0", "stopPrice": "0.8",
            }]

    monkeypatch.setattr(watchdog, "BinanceUSClient", lambda: _Client())
    safe, detail = await watchdog._verify_safe_to_resume("live")

    assert safe is True
    assert "verified readable" in detail


@pytest.mark.asyncio
async def test_verify_safe_to_resume_rejects_stop_on_wrong_symbol(monkeypatch):
    from types import SimpleNamespace

    from app.exchange.filters import filters
    from app.trading.protective_stops import stop_coid

    async def _snapshot(mode):
        return {"usdt_cash": "10", "total_usdt": "10", "all_balances": {"ADA": "1"}}

    position = {"symbol": "ADAUSDT", "mode": "live", "qty": "1", "entry_ts": "t1"}
    coid = stop_coid("pstop-", position["symbol"], position["entry_ts"])
    monkeypatch.setattr("app.trading.portfolio.portfolio_snapshot", _snapshot)
    monkeypatch.setattr(watchdog.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(filters, "_loaded", True)
    monkeypatch.setattr(filters, "round_qty", lambda _symbol, quantity: quantity)
    monkeypatch.setattr(
        watchdog,
        "get_settings",
        lambda: SimpleNamespace(
            exchange_native_stops_enabled=True,
            exchange_stop_coid_prefix="pstop-",
            exchange_stop_allowed=lambda _symbol: True,
        ),
    )

    class _Client:
        async def open_orders(self):
            return [{
                "clientOrderId": coid, "symbol": "BTCUSDT", "side": "SELL",
                "type": "STOP_LOSS", "status": "NEW", "origQty": "1",
                "executedQty": "0", "stopPrice": "0.9",
            }]

    monkeypatch.setattr(watchdog, "BinanceUSClient", lambda: _Client())
    safe, detail = await watchdog._verify_safe_to_resume("live")

    assert safe is False
    assert "protective stop missing or inactive for ADAUSDT" in detail
