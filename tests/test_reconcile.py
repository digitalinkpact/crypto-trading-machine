"""Tests for app/trading/reconcile.py — keeping local `positions` rows aligned
with real exchange/paper holdings in BOTH drift directions: a stale DB row the
exchange no longer backs, and (the more dangerous case) a real exchange
holding the DB has never heard of and is therefore not protecting with any
stop-loss/take-profit/trailing logic.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

import app.trading.reconcile as reconcile_module
from app.trading.reconcile import reconcile_positions


@pytest.fixture(autouse=True)
def _disable_persistent_watchdog_halt(monkeypatch):
    import app.trading.watchdog as watchdog_module

    monkeypatch.setattr(watchdog_module, "trigger_emergency_halt", lambda *args, **kwargs: None)


async def _fake_snapshot(**_kwargs):
    return {
        "all_balances": {"ZEC": Decimal("0.5"), "USDT": Decimal("10")},
        "holdings": [
            {"asset": "ZEC", "qty": Decimal("0.5"), "price_usdt": Decimal("40"), "value_usdt": Decimal("20")},
        ],
    }


async def test_reconcile_preserves_stale_db_position_with_no_real_balance(monkeypatch):
    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _fake_snapshot)
    position = {"symbol": "SOLUSDT", "mode": "live", "qty": 1.0, "entry_price": 100.0}
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(reconcile_module.storage, "get_position", lambda *_a, **_k: position)
    closed_calls = []
    monkeypatch.setattr(
        reconcile_module.storage, "close_position",
        lambda **kw: (closed_calls.append(kw) or {"symbol": kw["symbol"]}),
    )
    monkeypatch.setattr(reconcile_module.storage, "open_position", lambda **kw: None)
    import app.trading.risk as risk_module
    for name in ("clear_hwm", "clear_tp1", "clear_tp2"):
        monkeypatch.setattr(risk_module, name, lambda *_a, **_k: None)

    result = await reconcile_positions(mode="live")

    assert result["closed"] == 0
    assert result["adopted"] == 0
    assert result["mismatched"] == 2
    assert result["unresolved"] >= 2
    assert closed_calls == []


async def test_reconcile_adopts_untracked_exchange_holding(monkeypatch):
    """The exact 2026-08-03 incident class: exchange holds a real position the
    DB has no row for at all. Must be auto-adopted so risk gates see it."""
    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _fake_snapshot)
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [])
    opened_calls = []
    monkeypatch.setattr(
        reconcile_module.storage, "open_position",
        lambda **kw: opened_calls.append(kw),
    )

    result = await reconcile_positions(mode="live")

    assert result["adopted"] == 0
    assert result["mismatched"] == 1
    assert opened_calls == []


async def test_reconcile_ignores_dust_below_threshold(monkeypatch):
    async def _dust_snapshot(**_kwargs):
        return {
            "all_balances": {"SHIB": Decimal("100")},
            "holdings": [
                {"asset": "SHIB", "qty": Decimal("100"), "price_usdt": Decimal("0.001"), "value_usdt": Decimal("0.10")},
            ],
        }

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _dust_snapshot)
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [])
    opened_calls = []
    monkeypatch.setattr(
        reconcile_module.storage, "open_position",
        lambda **kw: opened_calls.append(kw),
    )

    result = await reconcile_positions(mode="live")

    assert result["adopted"] == 0
    assert opened_calls == []


async def test_reconcile_ignores_stablecoin_holdings(monkeypatch):
    async def _stable_snapshot(**_kwargs):
        return {
            "all_balances": {"USDC": Decimal("50")},
            "holdings": [
                {"asset": "USDC", "qty": Decimal("50"), "price_usdt": Decimal("1"), "value_usdt": Decimal("50")},
            ],
        }

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _stable_snapshot)
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [])
    opened_calls = []
    monkeypatch.setattr(
        reconcile_module.storage, "open_position",
        lambda **kw: opened_calls.append(kw),
    )

    result = await reconcile_positions(mode="live")

    assert result["adopted"] == 0
    assert opened_calls == []


async def test_reconcile_untracked_position_triggers_emergency_halt(monkeypatch):
    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _fake_snapshot)
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [])

    monkeypatch.setattr(reconcile_module.storage, "open_position", lambda **_kw: None)

    import app.trading.watchdog as watchdog_module
    halt_calls = []
    monkeypatch.setattr(
        watchdog_module, "trigger_emergency_halt",
        lambda reason, level="new_entries_blocked": halt_calls.append((reason, level)),
    )

    result = await reconcile_positions(mode="live")

    assert result["adopted"] == 0
    assert result["mismatched"] == 1
    assert len(halt_calls) == 1
    assert halt_calls[0][1] == "new_entries_blocked"


async def test_reconcile_tolerates_exchange_surplus_dust(monkeypatch):
    """Exchange holds slightly MORE than the book (pre-existing dust / fee
    rounding) — the position is fully coverable, so this must NOT count as a
    mismatch and must never halt trading on startup."""
    async def _surplus_snapshot(**_kwargs):
        return {
            "all_balances": {"TRX": Decimal("30.0249"), "USDT": Decimal("10")},
            "holdings": [
                {"asset": "TRX", "qty": Decimal("30.0249"),
                 "price_usdt": Decimal("0.34"), "value_usdt": Decimal("10.2")},
            ],
        }

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _surplus_snapshot)
    position = {"symbol": "TRXUSDT", "mode": "live", "qty": 30.0, "entry_price": 0.34}
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(reconcile_module.storage, "get_position", lambda *_a, **_k: position)

    result = await reconcile_positions(mode="live")

    assert result["mismatched"] == 0
    assert result["kept"] == 1


async def test_reconcile_race_lock_preserves_position(monkeypatch):
    position = {"symbol": "SOLUSDT", "mode": "live", "qty": 10.0, "entry_price": 100.0, "entry_ts": "2026-01-01T00:00:00+00:00"}

    async def _snapshot(**_kwargs):
        return {"all_balances": {"SOL": Decimal("0"), "USDT": Decimal("10")}, "holdings": []}

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _snapshot)
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(reconcile_module.storage, "get_position", lambda *_a, **_k: position)
    monkeypatch.setattr(
        reconcile_module.storage, "try_acquire_lock",
        lambda name, *_a, **_k: not name.startswith("reconcile-"),
    )

    result = await reconcile_positions(mode="live")

    assert result["closed"] == 0
    assert result["unresolved"] == 1


async def test_reconcile_api_error_preserves_position_and_records_unresolved(monkeypatch):
    async def _failed_snapshot(**_kwargs):
        raise RuntimeError("account unavailable")

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _failed_snapshot)

    result = await reconcile_positions(mode="live")

    assert result == {"closed": 0, "kept": 0, "adopted": 0, "mismatched": 1, "unresolved": 1}


async def test_reconcile_missing_balance_data_preserves_position(monkeypatch):
    async def _missing_snapshot(**_kwargs):
        return {"holdings": []}

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _missing_snapshot)

    result = await reconcile_positions(mode="live")

    assert result["closed"] == 0
    assert result["unresolved"] == 1
    assert result["mismatched"] == 1


async def test_reconcile_ignores_sell_before_position_entry(monkeypatch):
    position = {"symbol": "SOLUSDT", "mode": "live", "qty": 10.0, "entry_price": 100.0, "entry_ts": "2026-02-01T00:00:00+00:00"}

    async def _zero_snapshot(**_kwargs):
        return {"all_balances": {"SOL": Decimal("0"), "USDT": Decimal("10")}, "holdings": []}

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _zero_snapshot)
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(reconcile_module.storage, "get_position", lambda *_args, **_kwargs: position)
    monkeypatch.setattr(
        reconcile_module.storage, "verified_unrecorded_sell_intents_after",
        lambda **_kw: [{
            "updated_at": "2026-01-01T00:00:00+00:00",
            "client_order_id": "old-sell",
            "trade_qty": "10",
            "trade_quote_qty": "1200",
            "stage": "FILLED_VERIFIED",
            "exchange_status": "FILLED",
            "exchange_order_id": "42",
            "commission": {"USDT": "1.20"},
        }],
    )

    result = await reconcile_positions(mode="live")

    assert result["closed"] == 0
    assert result["unresolved"] == 1


async def test_reconcile_books_unrecorded_verified_complete_sell(monkeypatch):
    position = {"symbol": "SOLUSDT", "mode": "live", "qty": 10.0, "entry_price": 100.0, "entry_ts": "2026-01-01T00:00:00+00:00"}
    async def _zero_snapshot(**_kwargs):
        return {"all_balances": {"SOL": Decimal("0"), "USDT": Decimal("10")}, "holdings": []}

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _zero_snapshot)
    current = {"position": position}
    monkeypatch.setattr(
        reconcile_module.storage, "all_positions",
        lambda: [current["position"]] if current["position"] else [],
    )
    monkeypatch.setattr(
        reconcile_module.storage, "get_position",
        lambda *_args, **_kwargs: current["position"],
    )
    fill = {
        "client_order_id": "sell-1",
        "updated_at": "2026-01-01T00:01:00+00:00",
        "trade_qty": "10",
        "trade_quote_qty": "1200",
        "exchange_order_id": "42",
        "exchange_status": "FILLED",
        "stage": "FILLED_VERIFIED",
        "commission": {"USDT": "1.20"},
    }
    monkeypatch.setattr(
        reconcile_module.storage, "verified_unrecorded_sell_intents_after",
        lambda **_kw: [fill],
    )
    recorded = []

    def record_live_fill(**kwargs):
        recorded.append(kwargs)
        current["position"] = None
        return True

    monkeypatch.setattr(reconcile_module.storage, "record_live_fill", record_live_fill)
    monkeypatch.setattr(reconcile_module.storage, "fill_reconciliation", lambda _coid: dict(fill))
    monkeypatch.setattr(reconcile_module.storage, "upsert_fill_reconciliation", lambda _row: None)
    monkeypatch.setattr(reconcile_module.storage, "clear_reconciliation_unresolved", lambda *_a: None)

    import app.trading.risk as risk_module
    monkeypatch.setattr(risk_module, "clear_hwm", lambda *_a: None)
    monkeypatch.setattr(risk_module, "clear_tp1", lambda *_a: None)
    monkeypatch.setattr(risk_module, "clear_tp2", lambda *_a: None)

    result = await reconcile_positions(mode="live")

    assert result["closed"] == 1
    assert recorded[0]["qty"] == Decimal("10")
    assert recorded[0]["price"] == Decimal("120")
    assert recorded[0]["exit_fee_usdt"] == 1.20
    assert recorded[0]["client_order_id"] == "sell-1"


@pytest.mark.parametrize("commission", [None, {}, {"BNB": "0.01"}, {"USD": "0.01"}])
async def test_reconcile_preserves_sell_with_unverifiable_fee(monkeypatch, commission):
    position = {"symbol": "SOLUSDT", "mode": "live", "qty": 10.0,
                "entry_price": 100.0, "entry_ts": "2026-01-01T00:00:00+00:00"}

    async def snapshot(**_kwargs):
        return {"all_balances": {"SOL": Decimal("0"), "USDT": Decimal("10")}, "holdings": []}

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", snapshot)
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(reconcile_module.storage, "get_position", lambda *_a, **_kw: position)
    monkeypatch.setattr(reconcile_module.storage, "verified_unrecorded_sell_intents_after", lambda **_kw: [{
        "client_order_id": "sell-no-fee", "updated_at": "2026-01-01T00:01:00+00:00",
        "trade_qty": "10", "trade_quote_qty": "1200", "commission": commission,
    }])
    recorded = []
    monkeypatch.setattr(reconcile_module.storage, "record_live_fill", lambda **kwargs: recorded.append(kwargs))

    result = await reconcile_positions(mode="live")

    assert result["unresolved"] == 1
    assert recorded == []
    assert reconcile_module.storage.reconciliation_states("live")[0]["reason"] == "verified_sell_fill_recovery_failed"


async def test_reconcile_books_verified_partial_sell_once_and_keeps_mismatch_unresolved(monkeypatch):
    position = {"symbol": "SOLUSDT", "mode": "live", "qty": 10.0, "entry_price": 100.0, "entry_ts": "2026-01-01T00:00:00+00:00"}
    async def _zero_snapshot(**_kwargs):
        return {"all_balances": {"SOL": Decimal("0"), "USDT": Decimal("10")}, "holdings": []}

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _zero_snapshot)
    current = {"position": dict(position)}
    monkeypatch.setattr(
        reconcile_module.storage, "all_positions",
        lambda: [current["position"]] if current["position"] else [],
    )
    monkeypatch.setattr(
        reconcile_module.storage, "get_position",
        lambda *_args, **_kwargs: current["position"],
    )
    fill = {
        "client_order_id": "sell-1",
        "updated_at": "2026-01-01T00:01:00+00:00",
        "trade_qty": "4",
        "trade_quote_qty": "480",
        "exchange_order_id": "43",
        "exchange_status": "CANCELED",
        "stage": "PARTIAL_TERMINAL_VERIFIED",
        "commission": {"USDT": "0.48"},
    }
    available = {"fill": True}
    monkeypatch.setattr(
        reconcile_module.storage, "verified_unrecorded_sell_intents_after",
        lambda **_kw: [fill] if available["fill"] else [],
    )
    recorded = []

    def record_live_fill(**kwargs):
        recorded.append(kwargs)
        current["position"]["qty"] -= float(kwargs["qty"])
        available["fill"] = False
        return True

    monkeypatch.setattr(reconcile_module.storage, "record_live_fill", record_live_fill)
    monkeypatch.setattr(reconcile_module.storage, "fill_reconciliation", lambda _coid: dict(fill))
    monkeypatch.setattr(reconcile_module.storage, "upsert_fill_reconciliation", lambda _row: None)

    result = await reconcile_positions(mode="live")

    assert result["closed"] == 0
    assert result["unresolved"] == 1
    assert recorded[0]["qty"] == Decimal("4")
    assert recorded[0]["price"] == Decimal("120")
    assert current["position"]["qty"] == 6.0

    second = await reconcile_positions(mode="live")

    assert second["closed"] == 0
    assert second["unresolved"] == 1
    assert len(recorded) == 1
    assert current["position"]["qty"] == 6.0


async def test_reconcile_recovers_partial_sell_before_comparing_exchange_balance(monkeypatch):
    position = {
        "symbol": "SOLUSDT", "mode": "live", "qty": 10.0,
        "entry_price": 100.0, "entry_ts": "2026-01-01T00:00:00+00:00",
    }

    async def _partial_snapshot(**_kwargs):
        return {
            "all_balances": {"SOL": Decimal("6"), "USDT": Decimal("10")},
            "holdings": [{"asset": "SOL", "qty": Decimal("6"), "value_usdt": Decimal("720")}],
        }

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _partial_snapshot)
    current = {"position": dict(position)}
    monkeypatch.setattr(
        reconcile_module.storage, "all_positions",
        lambda: [current["position"]] if current["position"] else [],
    )
    monkeypatch.setattr(
        reconcile_module.storage, "get_position",
        lambda *_args, **_kwargs: current["position"],
    )
    fill = {
        "client_order_id": "partial-sell",
        "updated_at": "2026-01-01T00:01:00+00:00",
        "trade_qty": "4",
        "trade_quote_qty": "480",
        "exchange_order_id": "44",
        "exchange_status": "CANCELED",
        "stage": "PARTIAL_TERMINAL_VERIFIED",
        "commission": {"USDT": "0.48"},
    }
    monkeypatch.setattr(
        reconcile_module.storage, "verified_unrecorded_sell_intents_after",
        lambda **_kwargs: [fill],
    )
    applied = []

    def record_live_fill(**kwargs):
        applied.append(kwargs)
        current["position"]["qty"] -= float(kwargs["qty"])
        return True

    monkeypatch.setattr(reconcile_module.storage, "record_live_fill", record_live_fill)
    monkeypatch.setattr(
        reconcile_module.storage, "fill_reconciliation", lambda _coid: dict(fill)
    )
    monkeypatch.setattr(reconcile_module.storage, "upsert_fill_reconciliation", lambda _row: None)
    monkeypatch.setattr(reconcile_module.storage, "clear_reconciliation_unresolved", lambda *_a: None)

    result = await reconcile_positions(mode="live")

    assert len(applied) == 1
    assert current["position"]["qty"] == 6.0
    assert result["kept"] == 1
    assert result["mismatched"] == 0
    assert result["unresolved"] == 0


async def test_reconcile_flags_material_shortfall(monkeypatch):
    """Exchange holds materially LESS than the book (can't fully exit) — a real
    problem that must still be flagged."""
    async def _shortfall_snapshot(**_kwargs):
        return {
            "all_balances": {"TRX": Decimal("20.0"), "USDT": Decimal("10")},
            "holdings": [
                {"asset": "TRX", "qty": Decimal("20.0"),
                 "price_usdt": Decimal("0.34"), "value_usdt": Decimal("6.8")},
            ],
        }

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _shortfall_snapshot)
    position = {"symbol": "TRXUSDT", "mode": "live", "qty": 30.0, "entry_price": 0.34}
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(reconcile_module.storage, "get_position", lambda *_a, **_k: position)

    result = await reconcile_positions(mode="live")

    assert result["mismatched"] == 1
    assert result["kept"] == 0


async def test_reconcile_flags_material_surplus_for_tracked_asset(monkeypatch):
    async def _surplus_snapshot(**_kwargs):
        return {
            "all_balances": {"TRX": Decimal("31.0"), "USDT": Decimal("10")},
            "holdings": [
                {"asset": "TRX", "qty": Decimal("31.0"),
                 "price_usdt": Decimal("0.34"), "value_usdt": Decimal("10.54")},
            ],
        }

    monkeypatch.setattr(reconcile_module, "portfolio_snapshot", _surplus_snapshot)
    position = {"symbol": "TRXUSDT", "mode": "live", "qty": 30.0, "entry_price": 0.34}
    monkeypatch.setattr(reconcile_module.storage, "all_positions", lambda: [position])
    monkeypatch.setattr(reconcile_module.storage, "get_position", lambda *_a, **_k: position)

    result = await reconcile_positions(mode="live")

    assert result["mismatched"] == 1
    assert result["kept"] == 0
    assert result["unresolved"] == 1

