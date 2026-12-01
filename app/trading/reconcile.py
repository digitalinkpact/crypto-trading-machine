"""Portfolio reconciliation helpers to keep local positions aligned with exchange balances."""
from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from app.exchange.symbols import _is_stable_pair
from app.financial import balance_map, financial_decimal, live_position_values
from app.logging_setup import get_logger
from app.storage import storage
from app.exchange.telemetry import exchange_telemetry
from app.storage.db import LIVE_BUY_RECONCILIATION_LOCK, managed_position_lock_name
from app.trading.portfolio import portfolio_snapshot

log = get_logger(__name__)

# Ignore exchange dust below this USDT value when looking for untracked
# holdings — a few cents of residue isn't a position that needs protecting.
UNTRACKED_MIN_VALUE_USDT = Decimal("5")

# Snapshot-level records that a later, fully clean reconciliation pass proves resolved.
_RECOVERABLE_PORTFOLIO_REASONS = frozenset({
    "balance_snapshot_failed", "missing_or_invalid_balance_snapshot", "invalid_financial_snapshot",
})
# Position-level records that are resolved once the referenced position was closed
# through the ledger and the exchange no longer holds a meaningful balance.
# `verified_sell_fill_recovery_failed` is deliberately absent: it needs operator review.
_RECOVERABLE_CLOSED_POSITION_REASONS = frozenset({
    "exchange_balance_zero_without_verified_unrecorded_sell", "missing_asset_balance",
    "material_exchange_quantity_mismatch", "reconciliation_race_lock_busy",
    "reconciliation_deferred_by_active_operation",
})
# Consecutive runs a position may be deferred because a managed operation holds
# its guard before the deferral itself becomes a blocking record.
_DEFERRAL_ESCALATION_RUNS = 3
_DEFERRALS_KEY = "reconciliation_deferrals:{mode}"


def _guarded_positions(mode: str, positions: list[dict], run_started: str, deferred: dict[str, str]):
    """Yield positions that can be reconciled against this run's snapshot.

    LIVE positions are evaluated only while holding their managed-position guard,
    so no exit, BUY or liquidation can run or record fills concurrently. A
    position is deferred (and left exactly as it is) when the guard is busy or
    quarantined, when it changed after the snapshot was read, or when any of its
    order intents changed since the snapshot. The guard is released when the
    caller moves on, including on `continue` and exceptions (use `closing`).
    """
    for pos in positions:
        if mode != "live":
            yield pos
            continue
        symbol = str(pos["symbol"])
        name = managed_position_lock_name(symbol, mode)
        owner = f"{os.getpid()}-reconcile-{uuid.uuid4().hex}"
        try:
            acquired = storage.try_acquire_lock(name, ttl_seconds=300.0, owner=owner)
        except Exception as exc:  # noqa: BLE001
            log.warning("reconciliation could not take the %s guard: %s", symbol, type(exc).__name__)
            acquired = False
        if not acquired:
            deferred[symbol] = "managed-position guard is busy or quarantined"
            continue
        try:
            current = storage.get_position(symbol, mode=mode)
            if (
                not current
                or str(current.get("entry_ts") or "") != str(pos.get("entry_ts") or "")
                or Decimal(str(current.get("qty") or 0)) != Decimal(str(pos.get("qty") or 0))
            ):
                deferred[symbol] = "position changed after the balance snapshot"
                continue
            if storage.order_intent_activity_since(mode=mode, symbol=symbol, since=run_started):
                deferred[symbol] = "order activity since the balance snapshot"
                continue
            yield pos
        finally:
            storage.release_lock(name, owner=owner)


def _record_deferrals(mode: str, deferred: dict[str, str], snap: dict) -> int:
    """Track consecutive deferrals; escalate persistent ones to a blocking record."""
    key = _DEFERRALS_KEY.format(mode=mode)
    previous = storage.kv_get(key) or {}
    if not isinstance(previous, dict):
        previous = {}
    now = datetime.now(timezone.utc).isoformat()
    current: dict[str, dict] = {}
    escalated = 0
    for symbol, why in deferred.items():
        entry = previous.get(symbol) if isinstance(previous.get(symbol), dict) else {}
        runs = int(entry.get("runs", 0)) + 1 if str(entry.get("runs", "0")).isdigit() else 1
        current[symbol] = {"runs": runs, "first_deferred_at": entry.get("first_deferred_at") or now, "reason": why}
        log.info("reconciliation deferred for %s (%s), run %d", symbol, why, runs)
        if runs >= _DEFERRAL_ESCALATION_RUNS:
            escalated += 1
            storage.mark_reconciliation_unresolved(
                mode=mode, symbol=symbol, reason="reconciliation_deferred_by_active_operation",
                snapshot=snap, evidence=current[symbol],
            )
            _halt_live_for_uncertainty(mode, f"reconciliation for {symbol} deferred {runs} runs: {why}")
    storage.kv_set(key, current)
    return escalated


def _recover_resolved_records(
    mode: str, run_started: str, balances: dict, snap: dict, open_symbols: set[str],
) -> list[str]:
    """Clear records that this fully clean pass proves resolved; keep everything else."""
    values = {
        str(holding.get("asset")): Decimal(str(holding.get("value_usdt") or 0))
        for holding in snap.get("holdings", []) if isinstance(holding, dict)
    }
    recovered = []
    for record in storage.reconciliation_states(mode):
        symbol, reason = str(record.get("symbol")), str(record.get("reason"))
        updated_at = str(record.get("updated_at") or "")
        if not updated_at or updated_at >= run_started or symbol in open_symbols:
            continue  # concurrent record, or still handled by the per-position pass
        evidence = {"verified_at": run_started, "reason": reason}
        if symbol == "PORTFOLIO":
            if reason not in _RECOVERABLE_PORTFOLIO_REASONS:
                continue
            evidence["basis"] = "complete reconciliation pass: valid snapshot, no discrepancy, nothing deferred"
            idle = False
        else:
            base = symbol.removesuffix("USDT")
            meaningful = balances.get(base, Decimal("0")) > 0 and values.get(base, Decimal("0")) >= UNTRACKED_MIN_VALUE_USDT
            if meaningful:
                continue
            if reason == "untracked_exchange_holding":
                evidence["basis"] = "holding absent or below the untracked threshold"
            elif reason in _RECOVERABLE_CLOSED_POSITION_REASONS:
                entry_ts = str(record.get("entry_ts") or "")
                if not entry_ts or not storage.closed_trade_exists(mode=mode, symbol=symbol, entry_ts=entry_ts):
                    continue
                evidence["basis"] = "position closed through the ledger; no meaningful exchange balance"
                evidence["entry_ts"] = entry_ts
            else:
                continue
            evidence["exchange_qty"] = str(balances.get(base, Decimal("0")))
            idle = True
        if storage.resolve_reconciliation_record(
            mode=mode, symbol=symbol, expected_reason=reason, expected_updated_at=updated_at,
            evidence=evidence, require_symbol_idle=idle,
        ):
            recovered.append(symbol)
            log.warning("reconciliation record recovered: %s (%s) — %s", symbol, reason, evidence["basis"])
    return recovered


def _parse_timestamp(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _verified_unrecorded_sell_fills(
    mode: str, symbol: str, entry_ts: str | None,
) -> list[dict]:
    """Return exchange-verified sell intents that have not yet changed the ledger."""
    entry_time = _parse_timestamp(entry_ts)
    rows = storage.verified_unrecorded_sell_intents_after(mode=mode, symbol=symbol)
    if entry_time is None:
        if rows:
            raise ValueError("position entry timestamp cannot identify verified fills")
        return []
    fills = []
    for row in rows:
        intent_time = _parse_timestamp(row.get("updated_at"))
        if intent_time is None:
            raise ValueError("verified fill timestamp is invalid")
        if intent_time < entry_time:
            continue
        qty = financial_decimal(row.get("trade_qty"), "verified fill quantity", positive=True)
        quote_qty = financial_decimal(row.get("trade_quote_qty"), "verified fill quote", positive=True)
        commission = row.get("commission")
        if isinstance(commission, str):
            try:
                commission = json.loads(commission)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid verified fill commission") from exc
        if commission is not None and not isinstance(commission, dict):
            raise ValueError("invalid verified fill commission")
        row["trade_qty"] = qty
        row["trade_quote_qty"] = quote_qty
        row["commission"] = commission if isinstance(commission, dict) else None
        fill_price = financial_decimal(quote_qty / qty, "verified fill price", positive=True)
        _exit_fee_usdt(row, symbol, fill_price)
        fills.append(row)
    return fills


def _exit_fee_usdt(fill: dict, symbol: str, fill_price: Decimal) -> float | None:
    commission = fill.get("commission")
    if not isinstance(commission, dict) or not commission:
        log.warning("verified SELL commission unavailable for %s; using modeled fee", symbol)
        return None
    fee = Decimal("0")
    base_asset = symbol.removesuffix("USDT")
    unpriced_asset = None
    for asset, amount in commission.items():
        quantity = financial_decimal(amount, "verified SELL commission")
        asset = str(asset).upper()
        if asset in {"USDT", "USD"}:
            fee += quantity
        elif asset == base_asset:
            fee += quantity * fill_price
        elif quantity:
            unpriced_asset = asset
    if unpriced_asset:
        log.warning(
            "verified SELL commission asset %s cannot be valued for %s; using modeled fee",
            unpriced_asset, symbol,
        )
        return None
    return float(financial_decimal(fee, "verified SELL fee"))


def _halt_live_for_uncertainty(mode: str, reason: str) -> None:
    if mode != "live":
        return
    try:
        from app.trading import watchdog
        watchdog.trigger_emergency_halt(reason, level="new_entries_blocked")
    except Exception as exc:  # noqa: BLE001
        log.error("failed to trigger reconciliation emergency halt: %s", exc)


async def reconcile_positions(mode: str) -> dict[str, int]:
    """Reconcile positions under the same cross-process guard used by live BUYs."""
    from app.config import get_settings

    owner = f"{os.getpid()}-reconciliation-{mode}-{time.time_ns()}"
    acquired = storage.try_acquire_lock(
        LIVE_BUY_RECONCILIATION_LOCK,
        ttl_seconds=max(
            300,
            int(getattr(get_settings(), "autopilot_tick_timeout_seconds", 50)) + 30,
        ),
        owner=owner,
    )
    if not acquired:
        log.info("position reconciliation skipped; live BUY authorization is active")
        return {
            "closed": 0, "kept": 0, "adopted": 0,
            "mismatched": 0, "unresolved": 0, "skipped": 1,
        }
    try:
        return await _reconcile_positions_locked(mode)
    finally:
        storage.release_lock(LIVE_BUY_RECONCILIATION_LOCK, owner=owner)


async def _reconcile_positions_locked(mode: str) -> dict[str, int]:
    """Reconcile positions only with verified evidence; never invent completed exits."""
    started = time.perf_counter()
    closed = 0
    kept = 0
    mismatched = 0
    unresolved = 0
    run_started = datetime.now(timezone.utc).isoformat()
    deferred: dict[str, str] = {}

    try:
        snap = await portfolio_snapshot(mode=mode)
    except Exception as exc:  # noqa: BLE001
        mismatched = 1
        unresolved = 1
        storage.mark_reconciliation_unresolved(
            mode=mode,
            symbol="PORTFOLIO",
            reason="balance_snapshot_failed",
            snapshot={"error": type(exc).__name__},
        )
        _halt_live_for_uncertainty(mode, f"portfolio balance snapshot failed: {exc}")
        exchange_telemetry.record_stage("reconciliation", time.perf_counter() - started)
        return {"closed": 0, "kept": 0, "adopted": 0, "mismatched": mismatched, "unresolved": unresolved}

    if not isinstance(snap, dict) or not isinstance(snap.get("all_balances"), dict):
        mismatched = 1
        unresolved = 1
        storage.mark_reconciliation_unresolved(
            mode=mode,
            symbol="PORTFOLIO",
            reason="missing_or_invalid_balance_snapshot",
            snapshot=snap if isinstance(snap, dict) else {"snapshot": str(snap)},
        )
        _halt_live_for_uncertainty(mode, "portfolio reconciliation received missing or invalid exchange balances")
        exchange_telemetry.record_stage("reconciliation", time.perf_counter() - started)
        return {"closed": 0, "kept": 0, "adopted": 0, "mismatched": mismatched, "unresolved": unresolved}

    try:
        balances = (
            balance_map(snap["all_balances"], "reconciliation balances")
            if mode == "live" else {k: Decimal(str(v)) for k, v in snap["all_balances"].items()}
        )
        open_positions = [p for p in storage.all_positions() if p["mode"] == mode]
        if mode == "live":
            for position in open_positions:
                live_position_values(position)
            holdings = snap.get("holdings")
            if not isinstance(holdings, list):
                raise ValueError("invalid reconciliation holdings")
            seen = set()
            for holding in holdings:
                if not isinstance(holding, dict):
                    raise ValueError("invalid reconciliation holding")
                asset = holding.get("asset")
                if not isinstance(asset, str) or asset in seen or asset not in balances:
                    raise ValueError("invalid reconciliation holding asset")
                qty = financial_decimal(holding.get("qty"), "holding quantity", positive=True)
                financial_decimal(holding.get("value_usdt"), "holding value", positive=True)
                if qty != balances[asset]:
                    raise ValueError("holding and exchange balance disagree")
                seen.add(asset)
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        storage.mark_reconciliation_unresolved(
            mode=mode, symbol="PORTFOLIO", reason="invalid_financial_snapshot",
            snapshot={"error": type(exc).__name__},
        )
        _halt_live_for_uncertainty(mode, "invalid reconciliation financial data")
        exchange_telemetry.record_stage("reconciliation", time.perf_counter() - started)
        return {"closed": 0, "kept": 0, "adopted": 0, "mismatched": 1, "unresolved": 1}

    from app.config import get_settings
    tol_pct = Decimal(str(getattr(get_settings(), "reconcile_qty_shortfall_tolerance_pct", 0.01)))

    with closing(_guarded_positions(mode, open_positions, run_started, deferred)) as evaluable:
        for pos in evaluable:
            symbol = str(pos["symbol"])
            base = symbol.removesuffix("USDT")
            have = balances.get(base)
            book_qty = Decimal(str(pos.get("qty") or 0))

            owner = f"reconcile-{mode}-{symbol}"
            owner_id = f"{owner}-{time.time_ns()}"
            if not storage.try_acquire_lock(owner, ttl_seconds=300.0, owner=owner_id):
                mismatched += 1
                unresolved += 1
                storage.mark_reconciliation_unresolved(
                    mode=mode, symbol=symbol, reason="reconciliation_race_lock_busy",
                    position_qty=book_qty, exchange_qty=have,
                    entry_ts=str(pos.get("entry_ts") or ""), snapshot=snap,
                )
                _halt_live_for_uncertainty(mode, f"reconciliation race unresolved for {symbol}")
                continue

            try:
                if have is None:
                    mismatched += 1
                    unresolved += 1
                    storage.mark_reconciliation_unresolved(
                        mode=mode, symbol=symbol, reason="missing_asset_balance",
                        position_qty=book_qty, exchange_qty=None,
                        entry_ts=str(pos.get("entry_ts") or ""), snapshot=snap,
                    )
                    _halt_live_for_uncertainty(mode, f"missing balance evidence for {symbol}")
                    continue

                applied_order_ids = []
                recovery_error = None
                if mode == "live":
                    try:
                        fills = _verified_unrecorded_sell_fills(
                            mode, symbol, str(pos.get("entry_ts") or "")
                        )
                    except (ValueError, ArithmeticError) as exc:
                        fills = []
                        recovery_error = f"invalid verified SELL fill: {type(exc).__name__}"
                    for index, fill in enumerate(fills):
                        current = storage.get_position(symbol, mode=mode)
                        if not current:
                            recovery_error = "managed position disappeared during fill recovery"
                            break
                        current_qty = Decimal(str(current.get("qty") or 0))
                        fill_qty = fill["trade_qty"]
                        if fill_qty > current_qty:
                            recovery_error = (
                                f"verified SELL exceeds managed position: fill={fill_qty} "
                                f"position={current_qty}"
                            )
                            log.critical("verified SELL exceeds managed position for %s: %s", symbol, recovery_error)
                            break
                        fill_price = fill["trade_quote_qty"] / fill_qty
                        actual_fee = _exit_fee_usdt(fill, symbol, fill_price)
                        client_order_id = str(fill["client_order_id"])
                        recorded = storage.record_live_fill(
                            symbol=symbol,
                            side="SELL",
                            qty=fill_qty,
                            position_qty=fill_qty,
                            price=fill_price,
                            fee=actual_fee or 0,
                            exit_fee_usdt=actual_fee,
                            client_order_id=client_order_id,
                            agents=["exit:reconciliation_verified"],
                            status=str(fill.get("exchange_status") or "FILLED"),
                            response={
                                "reconciled_from_exchange": True,
                                "exchange_order_id": fill.get("exchange_order_id"),
                                "trade_qty": str(fill_qty),
                            },
                        )
                        if not recorded:
                            recovery_error = (
                                f"verified SELL intent {client_order_id} was already recorded"
                            )
                            log.error("%s; refusing to apply it again", recovery_error)
                            break
                        reconciled = storage.fill_reconciliation(client_order_id)
                        if reconciled:
                            reconciled["local_qty"] = str(fill_qty)
                            reconciled["discrepancy"] = None
                            storage.upsert_fill_reconciliation(reconciled)
                        applied_order_ids.append(client_order_id)
                        if fill_qty == current_qty and index + 1 < len(fills):
                            recovery_error = "additional verified SELL fills exceed the closed managed position"
                            break

                if applied_order_ids:
                    current = storage.get_position(symbol, mode=mode)
                    if current:
                        book_qty = Decimal(str(current.get("qty") or 0))
                    elif not recovery_error and have <= 0:
                        closed += 1
                        storage.clear_reconciliation_unresolved(mode, symbol)
                        from app.trading import risk
                        risk.clear_hwm(symbol)
                        risk.clear_tp1(symbol)
                        risk.clear_tp2(symbol)
                        continue
                    else:
                        recovery_error = recovery_error or (
                            "managed position closed while exchange balance remains non-zero"
                        )
                elif recovery_error:
                    current = storage.get_position(symbol, mode=mode)
                    if current:
                        book_qty = Decimal(str(current.get("qty") or 0))

                if recovery_error:
                    mismatched += 1
                    unresolved += 1
                    storage.mark_reconciliation_unresolved(
                        mode=mode,
                        symbol=symbol,
                        reason="verified_sell_fill_recovery_failed",
                        position_qty=book_qty,
                        exchange_qty=have,
                        entry_ts=str(pos.get("entry_ts") or ""),
                        snapshot=snap,
                        evidence={
                            "applied_order_ids": applied_order_ids,
                            "recovery_error": recovery_error,
                        },
                    )
                    _halt_live_for_uncertainty(
                        mode, f"verified SELL fill recovery failed for {symbol}"
                    )
                    continue

                if have <= 0:
                    current = storage.get_position(symbol, mode=mode) if applied_order_ids else pos
                    if not current:
                        closed += 1
                        storage.clear_reconciliation_unresolved(mode, symbol)
                        from app.trading import risk
                        risk.clear_hwm(symbol)
                        risk.clear_tp1(symbol)
                        risk.clear_tp2(symbol)
                        continue

                    mismatched += 1
                    unresolved += 1
                    storage.mark_reconciliation_unresolved(
                        mode=mode,
                        symbol=symbol,
                        reason="exchange_balance_zero_without_verified_unrecorded_sell",
                        position_qty=Decimal(str(current.get("qty") or 0)),
                        exchange_qty=have,
                        entry_ts=str(current.get("entry_ts") or ""),
                        snapshot=snap,
                        evidence={"applied_order_ids": applied_order_ids},
                    )
                    _halt_live_for_uncertainty(
                        mode,
                        f"uncertain reconciliation for {symbol}: managed position remains without exchange balance",
                    )
                    continue

                discrepancy = book_qty - have
                if book_qty > 0 and abs(discrepancy) > book_qty * tol_pct:
                    mismatched += 1
                    unresolved += 1
                    storage.mark_reconciliation_unresolved(
                        mode=mode, symbol=symbol, reason="material_exchange_quantity_mismatch",
                        position_qty=book_qty, exchange_qty=have,
                        entry_ts=str(pos.get("entry_ts") or ""), snapshot=snap,
                    )
                    _halt_live_for_uncertainty(mode, f"material reconciliation mismatch for {symbol}")
                else:
                    kept += 1
                    storage.clear_reconciliation_unresolved(mode, symbol)
                    if book_qty != have:
                        log.info("reconcile benign qty delta: %s mode=%s local=%s exchange=%s", symbol, mode, book_qty, have)
            finally:
                storage.release_lock(owner, owner=owner_id)

    adopted = 0
    tracked_bases = {str(p["symbol"]).removesuffix("USDT") for p in open_positions}
    tracked_symbols = {str(p["symbol"]) for p in open_positions}
    for holding in snap.get("holdings", []):
        asset = holding.get("asset")
        if not asset or asset in tracked_bases:
            continue
        symbol = f"{asset}USDT"
        if _is_stable_pair(symbol):
            continue
        value = Decimal(str(holding.get("value_usdt") or 0))
        if value < UNTRACKED_MIN_VALUE_USDT:
            continue
        mismatched += 1
        unresolved += 1
        storage.mark_reconciliation_unresolved(
            mode=mode, symbol=symbol, reason="untracked_exchange_holding",
            exchange_qty=Decimal(str(holding.get("qty") or 0)), snapshot=snap,
        )
        _halt_live_for_uncertainty(mode, f"untracked {mode} position detected for {symbol}")

    escalated = _record_deferrals(mode, deferred, snap)
    mismatched += escalated
    unresolved += escalated
    recovered: list[str] = []
    if not mismatched and not unresolved and not deferred:
        recovered = _recover_resolved_records(mode, run_started, balances, snap, tracked_symbols)

    exchange_telemetry.record_stage("reconciliation", time.perf_counter() - started)
    return {"closed": closed, "kept": kept, "adopted": adopted, "mismatched": mismatched,
            "unresolved": unresolved, "deferred": len(deferred), "recovered": len(recovered)}
