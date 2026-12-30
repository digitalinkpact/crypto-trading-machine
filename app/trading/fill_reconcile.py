"""Independent Binance.US fill reconciliation (read-only against the exchange).

The order path books a fill from the order-placement response. This module
re-verifies every live order afterwards from two separate exchange sources:

  1. the order itself, queried by our idempotency key (newClientOrderId), and
  2. the account trade list (`myTrades`) for that exchange orderId.

A fill counts as verified only when the trade records add up to the order's
executedQty. An API call that succeeded proves nothing about a fill. Exchange
calls are queries only: this module never places, cancels, or amends orders,
and never edits `orders` or `positions`. It writes to `fill_reconciliation`
and moves an `order_intents` row to an exchange-confirmed terminal status.

Stages written to fill_reconciliation.stage:
  UNVERIFIED                 lookup failed (network, rate limit, missing trades)
  NOT_ON_EXCHANGE            exchange confirms the client order id never landed
  ACCEPTED                   exchange holds the order, nothing executed yet
  PARTIALLY_FILLED           order live with partial execution
  FILLS_PENDING              executedQty > 0 but trade records don't add up yet
  FILLED_VERIFIED            FILLED and trade records sum to executedQty
  PARTIAL_TERMINAL_VERIFIED  CANCELED/EXPIRED after partial, trades verified
  CANCELED / EXPIRED         terminal with zero execution
  EXCHANGE_REJECTED          Binance.US rejected the order
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.logging_setup import get_logger
from app.storage import storage
from app.trading.order_evidence import (
    QTY_TOLERANCE,
    TERMINAL_STAGES,
    summarize_trades,
    verify_order_evidence,
)

log = get_logger(__name__)

def _candidates(mode: str, *, orders_lookback: timedelta | None, limit: int) -> list[dict]:
    intents = storage.order_intents_for_reconciliation(mode, limit=limit)
    by_coid = {intent["client_order_id"]: dict(intent, source="intent") for intent in intents}
    # Orders booked before order_intents existed (or whose intent was resolved)
    # still deserve one independent check.
    cutoff = (datetime.now(timezone.utc) - orders_lookback).isoformat() if orders_lookback is not None else None
    for order in storage.unverified_orders_for_reconciliation(mode, cutoff=cutoff, limit=limit):
        coid = order.get("client_order_id")
        if not coid or coid in by_coid:
            continue
        by_coid[coid] = {"client_order_id": coid, "mode": mode, "symbol": order["symbol"],
                         "side": order["side"], "status": "RECORDED", "updated_at": order["ts"],
                         "source": "orders"}
    return list(by_coid.values())


async def reconcile_order(candidate: dict, client, *, now: Optional[datetime] = None) -> dict:
    """Verify one client order id against Binance.US and persist the result."""
    coid = candidate["client_order_id"]
    local = storage.order_by_client_id(candidate["mode"], coid)
    row = await verify_order_evidence(candidate, client, local, now=now)
    if row.get("stage") in TERMINAL_STAGES and not row.get("discrepancy") and candidate.get("source") == "intent":
        status = "NOT_ON_EXCHANGE" if row["stage"] == "NOT_ON_EXCHANGE" else row.get("exchange_status")
        status = "EXPIRED" if status == "EXPIRED_IN_MATCH" else status
        if status:
            storage.resolve_order_intent(coid, status)
    storage.upsert_fill_reconciliation(row)
    return row


async def reconcile_fills(
    mode: str = "live",
    *,
    client=None,
    halt_on_discrepancy: bool = True,
    orders_lookback: timedelta | None = timedelta(days=7),
    limit: int = 200,
) -> dict:
    """Reconcile unresolved/unverified live orders. Paper mode has no exchange."""
    if mode != "live":
        return {"mode": mode, "skipped": "no exchange in paper mode", "checked": 0}
    if client is None:
        from app.exchange import BinanceUSClient

        client = BinanceUSClient()
    stages: dict[str, int] = {}
    discrepancies: list[dict] = []
    candidates = _candidates(mode, orders_lookback=orders_lookback, limit=limit)
    for candidate in candidates:
        try:
            result = await reconcile_order(candidate, client)
        except Exception as exc:  # noqa: BLE001 - one bad order must not hide the rest
            log.error("fill reconciliation failed for coid=%s: %s", candidate.get("client_order_id"), exc)
            stages["ERROR"] = stages.get("ERROR", 0) + 1
            discrepancies.append({
                "client_order_id": candidate.get("client_order_id"),
                "symbol": candidate.get("symbol"),
                "side": candidate.get("side"),
                "discrepancy": f"reconciliation_error:{type(exc).__name__}",
            })
            continue
        stages[result["stage"]] = stages.get(result["stage"], 0) + 1
        if result.get("discrepancy"):
            discrepancies.append({key: result.get(key) for key in (
                "client_order_id", "symbol", "side", "exchange_order_id", "exchange_status",
                "executed_qty", "local_qty", "discrepancy")})
    summary = {"mode": mode, "checked": len(candidates), "stages": stages,
               "discrepancies": discrepancies,
               "checked_at": datetime.now(timezone.utc).isoformat()}
    storage.kv_set("fill_reconciliation_last_run", summary)
    if discrepancies:
        log.critical("fill reconciliation discrepancies: %s", discrepancies)
        if halt_on_discrepancy:
            from app.trading import watchdog

            watchdog.trigger_emergency_halt(
                f"fill reconciliation found {len(discrepancies)} exchange/ledger discrepancies",
                level="new_entries_blocked",
            )
    return summary
