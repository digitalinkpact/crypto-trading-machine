"""Pure exchange-evidence checks shared by reconciliation and read-only audits."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from app.financial import financial_decimal

TERMINAL_STAGES = frozenset({
    "FILLED_VERIFIED", "PARTIAL_TERMINAL_VERIFIED", "CANCELED", "EXPIRED",
    "EXCHANGE_REJECTED", "NOT_ON_EXCHANGE",
})
_TERMINAL_EXCHANGE = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
ABSENT_GRACE = timedelta(minutes=5)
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
    """Sum unique trade records belonging to `order_id`."""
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
    return {
        "count": len(seen),
        "qty": qty,
        "quote": quote,
        "commission": {asset: str(amount) for asset, amount in commission.items()},
        "fills": verified_fills,
    }


async def verify_order_evidence(
    candidate: dict,
    client,
    local: dict | None,
    *,
    now: Optional[datetime] = None,
) -> dict:
    """Verify one order without reading or writing persistent application state."""
    now = now or datetime.now(timezone.utc)
    coid = candidate["client_order_id"]
    mode = candidate["mode"]
    symbol = candidate["symbol"]
    try:
        local_qty = (
            _dec(local.get("filled_qty") if local.get("filled_qty") is not None else local.get("qty"))
            if local else None
        )
    except ValueError:
        return {
            "client_order_id": coid, "mode": mode, "symbol": symbol, "side": candidate.get("side"),
            "stage": "UNVERIFIED", "discrepancy": "invalid_local_fill_quantity",
            "detail": {"reason": "invalid local fill quantity"},
        }

    row: dict[str, Any] = {
        "client_order_id": coid,
        "mode": mode,
        "symbol": symbol,
        "side": candidate.get("side"),
        "local_qty": str(local_qty) if local_qty is not None else None,
        "detail": {"intent_status": candidate.get("status"), "source": candidate.get("source")},
    }
    discrepancy: Optional[str] = None

    outcome, raw = await client.get_order_by_client_id(symbol, coid)
    if outcome == "inconclusive" or (outcome == "found" and not isinstance(raw, dict)):
        row.update(stage="UNVERIFIED", detail={**row["detail"], "reason": "order lookup inconclusive"})
        return row

    if outcome == "confirmed_absent":
        age = now - (_parse_ts(candidate.get("updated_at")) or now)
        if local is not None:
            discrepancy = "local_fill_without_exchange_order"
        if age < ABSENT_GRACE and discrepancy is None:
            row.update(stage="UNVERIFIED", detail={**row["detail"], "reason": "absent within grace window"})
        elif age > ABSENT_PROOF_MAX_AGE and discrepancy is None:
            row.update(
                stage="UNVERIFIED",
                detail={**row["detail"], "reason": "absent but older than order-history retention margin"},
            )
        else:
            row["stage"] = "NOT_ON_EXCHANGE"
        row["discrepancy"] = discrepancy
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
        return row
    if raw.get("orderId") is None:
        row.update(
            stage="UNVERIFIED",
            discrepancy="exchange_order_id_missing",
            detail={**row["detail"], "reason": "exchange order ID is missing"},
        )
        return row

    status = str(raw.get("status") or "").upper()
    order_id = raw.get("orderId")
    try:
        executed = _dec(raw.get("executedQty"))
        if status in {"FILLED", "PARTIALLY_FILLED"} and executed == 0:
            raise ValueError("filled order has no execution")
        if status == "REJECTED" and executed != 0:
            raise ValueError("rejected order has an execution")
        if "origQty" in raw and executed > _dec(raw["origQty"]):
            raise ValueError("execution exceeds original quantity")
    except ValueError:
        row.update(
            stage="UNVERIFIED",
            discrepancy="invalid_exchange_execution",
            detail={**row["detail"], "reason": "invalid exchange execution quantity"},
        )
        return row
    row.update(
        exchange_order_id=str(order_id),
        exchange_status=status,
        executed_qty=str(executed),
        exchange_quote_qty=raw.get("cummulativeQuoteQty"),
        detail={
            **row["detail"],
            "exchange_order_time": raw.get("time"),
            "exchange_update_time": raw.get("updateTime"),
        },
    )

    trades_ok = True
    if executed > 0:
        try:
            trades = await client.my_trades(symbol, order_id)
        except ValueError:
            row.update(
                stage="UNVERIFIED",
                discrepancy="invalid_exchange_trades",
                detail={**row["detail"], "reason": "invalid exchange trade response"},
            )
            return row
        except Exception as exc:  # noqa: BLE001 - a network failure is not proof of no fill
            trades, trades_ok = [], False
            row["detail"] = {**row["detail"], "trades_error": type(exc).__name__}
        try:
            summary = summarize_trades(trades, order_id)
        except ValueError:
            row.update(
                stage="UNVERIFIED",
                discrepancy="invalid_exchange_trades",
                detail={**row["detail"], "reason": "invalid exchange trade values"},
            )
            return row
        row.update(
            trade_qty=str(summary["qty"]),
            trade_quote_qty=str(summary["quote"]),
            trade_count=summary["count"],
            commission=summary["commission"],
            detail={**row["detail"], "exchange_trades": summary["fills"]},
        )
        trades_ok = trades_ok and abs(summary["qty"] - executed) <= QTY_TOLERANCE
        if "cummulativeQuoteQty" in raw:
            try:
                order_quote = financial_decimal(raw["cummulativeQuoteQty"], "order quote", positive=True)
            except ValueError:
                row.update(stage="UNVERIFIED", discrepancy="invalid_exchange_quote")
                return row
            if trades_ok and abs(summary["quote"] - order_quote) > QTY_TOLERANCE:
                row.update(stage="UNVERIFIED", discrepancy="exchange_quote_mismatch")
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

    if executed > 0 and stage != "UNVERIFIED":
        if local is None:
            discrepancy = "exchange_fill_not_recorded"
        elif abs(local_qty - executed) > QTY_TOLERANCE:
            discrepancy = f"qty_mismatch local={local_qty} exchange={executed}"
    elif stage in ("CANCELED", "EXPIRED", "EXCHANGE_REJECTED") and local is not None:
        discrepancy = "local_fill_without_exchange_execution"
    row["discrepancy"] = discrepancy
    return row
