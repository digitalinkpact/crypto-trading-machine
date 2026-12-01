"""P1-1: reconciliation records recover only on verified evidence, and in-flight
guarded exits are deferred instead of becoming permanent false discrepancies.

Uses the real reconciliation pass with the isolated per-test storage; only the
exchange balance snapshot is faked.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

import app.trading.reconcile as rec
from app.storage.db import LIVE_BUY_RECONCILIATION_LOCK, managed_position_lock_name


def _snap(**assets):
    """Valid LIVE snapshot: USDT plus any priced base-asset holdings (qty, value)."""
    balances = {"USDT": Decimal("1000")}
    holdings = []
    for asset, (qty, value) in assets.items():
        balances[asset] = Decimal(qty)
        if Decimal(qty) > 0:
            holdings.append({"asset": asset, "qty": Decimal(qty), "value_usdt": Decimal(value)})
    return {"all_balances": balances, "holdings": holdings}


def _feed(monkeypatch, *snapshots, before=None):
    queue = list(snapshots)

    async def snapshot(*, mode):
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if before is not None:
            before()
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(rec, "portfolio_snapshot", snapshot)


def _records():
    return {r["symbol"]: r["reason"] for r in rec.storage.reconciliation_states("live")}


def _audit_rows():
    with rec.storage._conn() as c:
        rows = c.execute("SELECT key FROM kv WHERE key LIKE 'reconciliation_recovery:%'").fetchall()
    return [row["key"] for row in rows]


def _open(symbol="BTCUSDT", qty=0.01, price=40000.0):
    rec.storage.open_position(symbol=symbol, mode="live", qty=qty, entry_price=price, agents=["a"])
    return rec.storage.get_position(symbol, mode="live")


def _hold_guard(symbol, owner="exit-in-progress"):
    assert rec.storage.try_acquire_lock(managed_position_lock_name(symbol, "live"), ttl_seconds=300, owner=owner)
    return owner


def _release_guard(symbol, owner="exit-in-progress"):
    rec.storage.release_lock(managed_position_lock_name(symbol, "live"), owner=owner)


# ── PORTFOLIO blocker recovery ───────────────────────────────────────────


async def test_portfolio_blocker_recovers_after_verified_clean_run_and_is_idempotent(monkeypatch):
    _feed(monkeypatch, RuntimeError("transient"), _snap())
    first = await rec.reconcile_positions(mode="live")
    assert first["unresolved"] == 1
    assert _records() == {"PORTFOLIO": "balance_snapshot_failed"}

    second = await rec.reconcile_positions(mode="live")
    assert second["recovered"] == 1 and second["unresolved"] == 0
    assert _records() == {}
    audits = _audit_rows()
    assert len(audits) == 1
    audit = rec.storage.kv_get(audits[0])
    assert audit["record"]["reason"] == "balance_snapshot_failed"
    assert "complete reconciliation pass" in audit["evidence"]["basis"]

    for _ in range(2):
        again = await rec.reconcile_positions(mode="live")
        assert again["recovered"] == 0
    assert _records() == {} and len(_audit_rows()) == 1


@pytest.mark.parametrize(
    "bad",
    [
        RuntimeError("still failing"),
        None,
        {"all_balances": "not-a-map", "holdings": []},
        {"all_balances": {"USDT": Decimal("1000"), "BTC": Decimal("1")}},  # partial: no holdings
        {"all_balances": {"USDT": Decimal("1000"), "BTC": Decimal("1")},
         "holdings": [{"asset": "BTC", "qty": Decimal("1"), "value_usdt": Decimal("0")}]},  # unpriceable
        {"all_balances": {"USDT": Decimal("1000"), "BTC": Decimal("1")},
         "holdings": [{"asset": "BTC", "qty": Decimal("2"), "value_usdt": Decimal("100")}]},  # contradictory
        {"all_balances": {"USDT": Decimal("1000")},
         "holdings": [{"asset": "ETH", "qty": Decimal("1"), "value_usdt": Decimal("100")}]},  # missing balance
    ],
    ids=["failed", "missing", "invalid", "partial", "unpriceable", "contradictory", "missing-asset"],
)
async def test_invalid_snapshot_never_clears_portfolio_blocker(monkeypatch, bad):
    rec.storage.mark_reconciliation_unresolved(mode="live", symbol="PORTFOLIO", reason="balance_snapshot_failed")
    _feed(monkeypatch, bad)
    result = await rec.reconcile_positions(mode="live")
    assert result.get("recovered", 0) == 0
    assert "PORTFOLIO" in _records()
    assert _audit_rows() == []


async def test_unresolved_discrepancy_keeps_portfolio_blocker(monkeypatch):
    rec.storage.mark_reconciliation_unresolved(mode="live", symbol="PORTFOLIO", reason="balance_snapshot_failed")
    _feed(monkeypatch, _snap(BTC=("1", "100")))  # untracked meaningful holding
    result = await rec.reconcile_positions(mode="live")
    assert result["unresolved"] == 1 and result["recovered"] == 0
    assert _records() == {"PORTFOLIO": "balance_snapshot_failed", "BTCUSDT": "untracked_exchange_holding"}


async def test_unrecognised_portfolio_reason_is_never_auto_recovered(monkeypatch):
    rec.storage.mark_reconciliation_unresolved(mode="live", symbol="PORTFOLIO", reason="operator_review_required")
    _feed(monkeypatch, _snap())
    assert (await rec.reconcile_positions(mode="live"))["recovered"] == 0
    assert _records() == {"PORTFOLIO": "operator_review_required"}


async def test_recovery_cannot_run_while_live_buy_or_another_reconciliation_holds_the_lock(monkeypatch):
    rec.storage.mark_reconciliation_unresolved(mode="live", symbol="PORTFOLIO", reason="balance_snapshot_failed")
    assert rec.storage.try_acquire_lock(LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=300, owner="other")
    _feed(monkeypatch, _snap())
    assert (await rec.reconcile_positions(mode="live"))["skipped"] == 1
    assert "PORTFOLIO" in _records()


def test_resolve_refuses_a_record_that_changed_after_verification():
    rec.storage.mark_reconciliation_unresolved(mode="live", symbol="PORTFOLIO", reason="balance_snapshot_failed")
    record = rec.storage.reconciliation_states("live")[0]
    assert not rec.storage.resolve_reconciliation_record(
        mode="live", symbol="PORTFOLIO", expected_reason="balance_snapshot_failed",
        expected_updated_at=record["updated_at"] + "x", evidence={}, require_symbol_idle=False,
    )
    assert not rec.storage.resolve_reconciliation_record(
        mode="live", symbol="PORTFOLIO", expected_reason="invalid_financial_snapshot",
        expected_updated_at=record["updated_at"], evidence={}, require_symbol_idle=False,
    )
    assert "PORTFOLIO" in _records() and _audit_rows() == []


# ── guarded exits racing reconciliation ──────────────────────────────────


async def test_full_exit_in_progress_is_deferred_not_flagged(monkeypatch):
    _open()
    owner = _hold_guard("BTCUSDT")  # risk exit holds the guard; SELL filled on exchange
    _feed(monkeypatch, _snap(BTC=("0", "0")))
    result = await rec.reconcile_positions(mode="live")
    assert result["deferred"] == 1 and result["unresolved"] == 0
    assert _records() == {}
    assert rec.storage.get_position("BTCUSDT", mode="live") is not None  # untouched

    # The exit records its fill and releases the guard; the next pass is clean.
    rec.storage.close_position(symbol="BTCUSDT", mode="live", exit_price=41000.0, exit_reason="stop_loss")
    _release_guard("BTCUSDT", owner)
    result = await rec.reconcile_positions(mode="live")
    assert result["deferred"] == 0 and result["unresolved"] == 0
    assert _records() == {}
    assert rec.storage.kv_get("reconciliation_deferrals:live") == {}


async def test_exit_completing_after_positions_are_read_is_deferred(monkeypatch):
    _open()
    read_positions = rec.storage.all_positions

    def stale_read():
        rows = read_positions()
        # The exit records its fill and closes the position right after this read.
        rec.storage.close_position(symbol="BTCUSDT", mode="live", exit_price=41000.0, exit_reason="stop_loss")
        return rows

    monkeypatch.setattr(rec.storage, "all_positions", stale_read)
    _feed(monkeypatch, _snap(BTC=("0", "0")))
    result = await rec.reconcile_positions(mode="live")
    assert result["deferred"] == 1 and result["unresolved"] == 0
    assert _records() == {}


async def test_order_activity_after_snapshot_is_deferred(monkeypatch):
    _open()

    def sell_submitted():
        rec.storage.record_order_intent({
            "client_order_id": "ctm-sell", "mode": "live", "symbol": "BTCUSDT", "side": "SELL", "qty": "0.01",
        })

    _feed(monkeypatch, _snap(BTC=("0", "0")), before=sell_submitted)
    result = await rec.reconcile_positions(mode="live")
    assert result["deferred"] == 1 and _records() == {}


async def test_partial_exit_reconciles_and_racing_partial_is_deferred(monkeypatch):
    _open(qty=0.01)
    owner = _hold_guard("BTCUSDT")  # half sold on exchange, ledger not yet reduced
    _feed(monkeypatch, _snap(BTC=("0.005", "200")))
    result = await rec.reconcile_positions(mode="live")
    assert result["deferred"] == 1 and _records() == {}

    with rec.storage._conn() as c:  # the exit records its partial fill
        c.execute("UPDATE positions SET qty=0.005 WHERE symbol='BTCUSDT' AND mode='live'")
    _release_guard("BTCUSDT", owner)
    result = await rec.reconcile_positions(mode="live")
    assert result["kept"] == 1 and result["unresolved"] == 0 and _records() == {}


async def test_persistently_blocked_exit_escalates_to_blocker(monkeypatch):
    _open()
    _hold_guard("BTCUSDT", owner="quarantined-sell")  # failed/ambiguous exit never releases
    _feed(monkeypatch, _snap(BTC=("0", "0")))
    for run in range(1, rec._DEFERRAL_ESCALATION_RUNS):
        result = await rec.reconcile_positions(mode="live")
        assert result["deferred"] == 1 and _records() == {}, run
    result = await rec.reconcile_positions(mode="live")
    assert result["unresolved"] == 1
    assert _records() == {"BTCUSDT": "reconciliation_deferred_by_active_operation"}
    assert rec.storage.kv_get("emergency_halt")["active"] is True
    # Still guarded: the escalated record is not recovered while the exit is unresolved.
    assert (await rec.reconcile_positions(mode="live"))["recovered"] == 0
    assert "BTCUSDT" in _records()


# ── closed-position record recovery ──────────────────────────────────────


def _legacy_race_record(reason="exchange_balance_zero_without_verified_unrecorded_sell"):
    position = _open()
    rec.storage.mark_reconciliation_unresolved(
        mode="live", symbol="BTCUSDT", reason=reason, position_qty=0.01, exchange_qty=0,
        entry_ts=position["entry_ts"],
    )
    rec.storage.close_position(symbol="BTCUSDT", mode="live", exit_price=41000.0, exit_reason="stop_loss")


async def test_false_race_record_recovers_with_closed_trade_evidence(monkeypatch):
    _legacy_race_record()
    _feed(monkeypatch, _snap())
    result = await rec.reconcile_positions(mode="live")
    assert result["recovered"] == 1 and _records() == {}
    audit = rec.storage.kv_get(_audit_rows()[0])
    assert audit["evidence"]["entry_ts"] == audit["record"]["entry_ts"]


async def test_closed_record_without_ledger_evidence_stays(monkeypatch):
    rec.storage.mark_reconciliation_unresolved(
        mode="live", symbol="BTCUSDT", reason="exchange_balance_zero_without_verified_unrecorded_sell",
        position_qty=0.01, exchange_qty=0, entry_ts="2020-01-01T00:00:00+00:00",
    )
    _feed(monkeypatch, _snap())
    assert (await rec.reconcile_positions(mode="live"))["recovered"] == 0
    assert "BTCUSDT" in _records()


async def test_failed_sell_recovery_record_needs_operator_review(monkeypatch):
    _legacy_race_record(reason="verified_sell_fill_recovery_failed")
    _feed(monkeypatch, _snap())
    assert (await rec.reconcile_positions(mode="live"))["recovered"] == 0
    assert _records() == {"BTCUSDT": "verified_sell_fill_recovery_failed"}


async def test_closed_record_stays_while_symbol_is_guarded_or_has_pending_intent(monkeypatch):
    _legacy_race_record()
    _feed(monkeypatch, _snap())
    owner = _hold_guard("BTCUSDT", owner="quarantined")
    assert (await rec.reconcile_positions(mode="live"))["recovered"] == 0
    _release_guard("BTCUSDT", owner)

    rec.storage.record_order_intent({
        "client_order_id": "ctm-buy", "mode": "live", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.01",
    })
    rec.storage.update_order_intent("ctm-buy", "UNKNOWN", {})
    assert (await rec.reconcile_positions(mode="live"))["recovered"] == 0
    assert "BTCUSDT" in _records() and _audit_rows() == []
