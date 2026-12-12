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
from decimal import Decimal
from typing import Any, Optional

from app.logging_setup import get_logger
from app.financial import financial_decimal
from app.storage import storage

log = get_logger(__name__)

TERMINAL_STAGES = frozenset({
    "FILLED_VERIFIED", "PARTIAL_TERMINAL_VERIFIED", "CANCELED", "EXPIRED",
    "EXCHANGE_REJECTED", "NOT_ON_EXCHANGE",
})
_TERMINAL_EXCHANGE = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
# Binance can briefly answer "unknown order" right after submission; only treat
# absence as final once the intent is older than this.
ABSENT_GRACE = timedelta(minutes=5)
# "Unknown order" is only proof the order never landed while it is well inside
# the exchange's order-history retention; older lookups stay UNVERIFIED.
ABSENT_PROOF_MAX_AGE = timedelta(days=30)
QTY_TOLERANCE = Decimal("1e-8")


def _dec(value: Any) -> Decimal:
    return financial_decimal(value, "fill reconciliation value")


def _parse_ts(value: Any) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def summarize_trades(trades: list[dict], order_id: Any) -> dict:
    """Sum unique trade records belonging to `order_id`.

    Duplicate records (same trade id, e.g. a retried or paginated response)
    are counted once; records for a different orderId are ignored.
    """
    seen: dict = {}
    qty = Decimal("0")
    quote = Decimal("0")
    commission: dict[str, Decimal] = {}
    verified_fills: list[dict[str, Any]] = []
    if not isinstance(trades, list):
        raise ValueError("invalid exchange trade list")
    for trade in trades:
        if not isinstance(trade, dict):
            raise ValueError("invalid exchange trade")
        if trade.get("orderId") is None:
            raise ValueError("exchange trade has no order ID")
        if str(trade.get("orderId")) != str(order_id):
            continue
        trade_id = trade.get("id")
        if trade_id is None and trade.get("time") is None:
            raise ValueError("exchange trade lacks trade ID and timestamp")
        key = trade_id if trade_id is not None else (trade.get("time"), trade.get("qty"), trade.get("price"))
        if key in seen:
            if seen[key] != trade:
                raise ValueError("conflicting duplicate exchange trade")
            continue
        seen[key] = trade
        trade_qty = financial_decimal(trade.get("qty"), "trade quantity", positive=True)
        price = financial_decimal(trade.get("price"), "trade price", positive=True)
        financial_decimal(trade_qty * price, "trade notional", positive=True)
        qty += trade_qty
        trade_quote = (
            financial_decimal(trade["quoteQty"], "trade quote", positive=True)
            if "quoteQty" in trade else financial_decimal(trade_qty * price, "trade quote", positive=True)
        )
        quote += trade_quote
        asset = trade.get("commissionAsset")
        if not isinstance(asset, str) or not asset or asset != asset.strip().upper():
            raise ValueError("exchange trade commission asset is missing or invalid")
        trade_commission = _dec(trade.get("commission"))
        commission[asset] = commission.get(asset, Decimal("0")) + trade_commission
        verified_fills.append({
            "trade_id": str(trade_id) if trade_id is not None else None,
            "order_id": str(order_id),
            "time": trade.get("time"),
            "qty": str(trade_qty),
            "price": str(price),
            "quote_qty": str(trade_quote),
            "commission": str(trade_commission),
            "commission_asset": asset,
        })
        financial_decimal(qty, "total trade quantity", positive=True)
        financial_decimal(quote, "total trade quote", positive=True)
        financial_decimal(commission[asset], "total trade commission")
    return {"count": len(seen), "qty": qty, "quote": quote,
            "commission": {asset: str(amount) for asset, amount in commission.items()},
            "fills": verified_fills}


def _candidates(mode: str, *, orders_lookback: timedelta, limit: int) -> list[dict]:
    intents = storage.order_intents_for_reconciliation(mode, limit=limit)
    by_coid = {intent["client_order_id"]: dict(intent, source="intent") for intent in intents}
    # Orders booked before order_intents existed (or whose intent was resolved)
    # still deserve one independent check.
    cutoff = (datetime.now(timezone.utc) - orders_lookback).isoformat()
    for order in storage.recent_orders(limit=limit, mode=mode):
        coid = order.get("client_order_id")
        if not coid or coid in by_coid or str(order.get("ts") or "") < cutoff:
            continue
        existing = storage.fill_reconciliation(coid)
        if existing and existing["stage"] in TERMINAL_STAGES and not existing.get("discrepancy"):
            continue
        by_coid[coid] = {"client_order_id": coid, "mode": mode, "symbol": order["symbol"],
                         "side": order["side"], "status": "RECORDED", "updated_at": order["ts"],
                         "source": "orders"}
    return list(by_coid.values())


async def reconcile_order(candidate: dict, client, *, now: Optional[datetime] = None) -> dict:
    """Verify one client order id against Binance.US and persist the result."""
    now = now or datetime.now(timezone.utc)
    coid = candidate["client_order_id"]
    mode = candidate["mode"]
    symbol = candidate["symbol"]
    local = storage.order_by_client_id(mode, coid)
    try:
        local_qty = _dec(local.get("filled_qty") if local.get("filled_qty") is not None else local.get("qty")) if local else None
    except ValueError:
        row = {
            "client_order_id": coid, "mode": mode, "symbol": symbol, "side": candidate.get("side"),
            "stage": "UNVERIFIED", "discrepancy": "invalid_local_fill_quantity",
            "detail": {"reason": "invalid local fill quantity"},
        }
        storage.upsert_fill_reconciliation(row)
        return row
    row: dict[str, Any] = {
        "client_order_id": coid, "mode": mode, "symbol": symbol, "side": candidate.get("side"),
        "local_qty": str(local_qty) if local_qty is not None else None,
        "detail": {"intent_status": candidate.get("status"), "source": candidate.get("source")},
    }
    discrepancy: Optional[str] = None

    outcome, raw = await client.get_order_by_client_id(symbol, coid)
    if outcome == "inconclusive" or (outcome == "found" and not isinstance(raw, dict)):
        row.update(stage="UNVERIFIED", detail={**row["detail"], "reason": "order lookup inconclusive"})
        storage.upsert_fill_reconciliation(row)
        return row

    if outcome == "confirmed_absent":
        age = now - (_parse_ts(candidate.get("updated_at")) or now)
        if local is not None:
            discrepancy = "local_fill_without_exchange_order"
        if age < ABSENT_GRACE and discrepancy is None:
            row.update(stage="UNVERIFIED", detail={**row["detail"], "reason": "absent within grace window"})
        elif age > ABSENT_PROOF_MAX_AGE and discrepancy is None:
            row.update(stage="UNVERIFIED",
                       detail={**row["detail"], "reason": "absent but older than order-history retention margin"})
        else:
            row["stage"] = "NOT_ON_EXCHANGE"
            if discrepancy is None and candidate.get("source") == "intent":
                storage.resolve_order_intent(coid, "NOT_ON_EXCHANGE")
        row["discrepancy"] = discrepancy
        storage.upsert_fill_reconciliation(row)
        return row

    if (
        str(raw.get("symbol", "")).upper() != str(symbol).upper()
        or raw.get("clientOrderId") != coid
        or str(candidate.get("side") or "").upper() not in {"BUY", "SELL"}
        or str(raw.get("side") or "").upper() != str(candidate.get("side") or "").upper()
    ):
        row.update(
            stage="UNVERIFIED",
            discrepancy="order_identity_mismatch",
            detail={**row["detail"], "reason": "exchange order identity does not match intent"},
        )
        storage.upsert_fill_reconciliation(row)
        return row
    if raw.get("orderId") is None:
        row.update(
            stage="UNVERIFIED",
            discrepancy="exchange_order_id_missing",
            detail={**row["detail"], "reason": "exchange order ID is missing"},
        )
        storage.upsert_fill_reconciliation(row)
        return row

    status = str(raw.get("status") or "").upper()
    order_id = raw.get("orderId")
    try:
        executed = _dec(raw.get("executedQty"))
        if status in {"FILLED", "PARTIALLY_FILLED"} and executed == 0:
            raise ValueError("filled order has no execution")
        if status == "REJECTED" and executed != 0:
            raise ValueError("rejected order has an execution")
        if executed > 0 and order_id is None:
            raise ValueError("executed order has no exchange identifier")
        if "origQty" in raw and executed > _dec(raw["origQty"]):
            raise ValueError("execution exceeds original quantity")
    except ValueError:
        row.update(stage="UNVERIFIED", discrepancy="invalid_exchange_execution",
                   detail={**row["detail"], "reason": "invalid exchange execution quantity"})
        storage.upsert_fill_reconciliation(row)
        return row
    row.update(
        exchange_order_id=str(order_id), exchange_status=status, executed_qty=str(executed),
        detail={**row["detail"], "exchange_order_time": raw.get("time"),
                "exchange_update_time": raw.get("updateTime")},
    )

    trades_ok = True
    if executed > 0:
        try:
            trades = await client.my_trades(symbol, order_id)
        except ValueError:
            row.update(stage="UNVERIFIED", discrepancy="invalid_exchange_trades",
                       detail={**row["detail"], "reason": "invalid exchange trade response"})
            storage.upsert_fill_reconciliation(row)
            return row
        except Exception as exc:  # noqa: BLE001 - network failure must not be read as "no fill"
            trades, trades_ok = [], False
            row["detail"] = {**row["detail"], "trades_error": type(exc).__name__}
        try:
            summary = summarize_trades(trades, order_id)
        except ValueError:
            row.update(stage="UNVERIFIED", discrepancy="invalid_exchange_trades",
                       detail={**row["detail"], "reason": "invalid exchange trade values"})
            storage.upsert_fill_reconciliation(row)
            return row
        row.update(trade_qty=str(summary["qty"]), trade_quote_qty=str(summary["quote"]),
                   trade_count=summary["count"], commission=summary["commission"],
                   detail={**row["detail"], "exchange_trades": summary["fills"]})
        trades_ok = trades_ok and abs(summary["qty"] - executed) <= QTY_TOLERANCE
        if "cummulativeQuoteQty" in raw:
            try:
                order_quote = financial_decimal(raw["cummulativeQuoteQty"], "order quote", positive=True)
            except ValueError:
                row.update(stage="UNVERIFIED", discrepancy="invalid_exchange_quote")
                storage.upsert_fill_reconciliation(row)
                return row
            if trades_ok and abs(summary["quote"] - order_quote) > QTY_TOLERANCE:
                row.update(stage="UNVERIFIED", discrepancy="exchange_quote_mismatch")
                storage.upsert_fill_reconciliation(row)
                return row

    if status == "REJECTED":
        stage = "EXCHANGE_REJECTED"
    elif status == "NEW" and executed == 0:
        stage = "ACCEPTED"
    elif status == "PARTIALLY_FILLED" or (status == "NEW" and executed > 0):
        stage = "PARTIALLY_FILLED"
    elif status in _TERMINAL_EXCHANGE and executed > 0:
        if not trades_ok:
            stage = "FILLS_PENDING" if "trades_error" not in row["detail"] else "UNVERIFIED"
        else:
            stage = "FILLED_VERIFIED" if status == "FILLED" else "PARTIAL_TERMINAL_VERIFIED"
    elif status in ("CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"):
        stage = "EXPIRED" if status.startswith("EXPIRED") else "CANCELED"
    else:
        stage = "ACCEPTED"
    row["stage"] = stage

    # Any exchange-executed quantity (open partial, trades pending, or terminal)
    # must already be on our book; otherwise coins are untracked.
    if executed > 0 and stage != "UNVERIFIED":
        if local is None:
            discrepancy = "exchange_fill_not_recorded"
        elif abs(local_qty - executed) > QTY_TOLERANCE:
            discrepancy = f"qty_mismatch local={local_qty} exchange={executed}"
    elif stage in ("CANCELED", "EXPIRED", "EXCHANGE_REJECTED") and local is not None:
        discrepancy = "local_fill_without_exchange_execution"
    row["discrepancy"] = discrepancy

    if stage in TERMINAL_STAGES and discrepancy is None and candidate.get("source") == "intent":
        storage.resolve_order_intent(coid, "EXPIRED" if status == "EXPIRED_IN_MATCH" else status)
    storage.upsert_fill_reconciliation(row)
    return row


async def reconcile_fills(
    mode: str = "live",
    *,
    client=None,
    halt_on_discrepancy: bool = True,
    orders_lookback: timedelta = timedelta(days=7),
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
