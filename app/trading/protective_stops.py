"""Exchange-native protective stop orders — a resting STOP_LOSS (market) backstop
that protects an open position even if the bot process dies or the risk loop
stalls. OFF by default (Settings.exchange_native_stops_enabled); the software
risk loop stays PRIMARY. The exchange stop sits exchange_stop_buffer_pct BEYOND
(below, for a long) the software stop, so the software stop fires first in
normal operation and this only catches a bot-down / stalled-loop catastrophe.

Bot stop orders carry a deterministic client-order-id with
exchange_stop_coid_prefix. A prefix alone does not establish ownership.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional

from app.config import get_settings
from app.exchange.models import Order, OrderSide, OrderStatus
from app.financial import financial_decimal
from app.logging_setup import get_logger
from app.trading.execution_context import (
    position_guards, position_is_quarantined, quarantine_position,
)

log = get_logger(__name__)
_STOP_QTY_TOLERANCE = Decimal("1e-8")


def stop_coid(prefix: str, symbol: str, entry_ts: str) -> str:
    """Deterministic client-order-id for a position's protective stop so retries
    never double-place and orphan cleanup can match by prefix. <=36 chars
    (Binance limit)."""
    h = hashlib.sha1(f"{symbol}|{entry_ts}".encode()).hexdigest()[:12]
    return f"{prefix}{symbol}-{h}"[:36]


def classify_open_orders(
    orders: list[dict], positions: list[dict], settings, *,
    exchange_balances: Optional[dict[str, Decimal]] = None,
    symbol_filters=None,
) -> tuple[dict[str, dict], list[dict], set[str]]:
    """Split exchange open orders into expected protective stops and conflicts.

    Returns ``(expected_stops, unexpected_orders, missing_stops)``. Shared by
    startup verification and the read-only readiness checker so both apply the
    same definition of an acceptable open order.
    """
    expected_stops: dict[str, dict] = {}
    if getattr(settings, "exchange_native_stops_enabled", False):
        for position in positions:
            symbol = str(position.get("symbol", "")).upper()
            if position.get("mode") != "live" or not settings.exchange_stop_allowed(symbol):
                continue
            coid = stop_coid(
                settings.exchange_stop_coid_prefix,
                symbol,
                str(position.get("entry_ts") or ""),
            )
            expected_stops[coid] = position

    active_stops: set[str] = set()
    unexpected_orders: list[dict] = []
    for order in orders:
        coid = str(order.get("clientOrderId", ""))
        position = expected_stops.get(coid)
        if position is None:
            unexpected_orders.append(order)
            continue
        position_symbol = str(position.get("symbol", "")).upper()
        try:
            order_qty = Decimal(str(order.get("origQty", "0")))
            executed_qty = Decimal(str(order.get("executedQty", "0")))
            stop_price = Decimal(str(order.get("stopPrice", "0")))
            position_qty = Decimal(str(position.get("qty", "0")))
            if not all(value.is_finite() for value in (order_qty, executed_qty, stop_price, position_qty)):
                raise ValueError("non-finite protective stop quantity")
            if order_qty <= 0 or executed_qty < 0 or position_qty <= 0:
                raise ValueError("invalid protective stop quantity")
            if stop_price <= 0:
                raise ValueError("protective stop price must be positive")
            required_qty = position_qty
            if exchange_balances is not None:
                base_asset = position_symbol.removesuffix("USDT")
                if base_asset not in exchange_balances:
                    raise ValueError("exchange balance missing for protective stop")
                exchange_qty = Decimal(str(exchange_balances[base_asset]))
                if not exchange_qty.is_finite() or exchange_qty < 0:
                    raise ValueError("invalid exchange quantity for protective stop")
                required_qty = min(position_qty, exchange_qty)
                if symbol_filters is not None and getattr(symbol_filters, "loaded", False):
                    required_qty = symbol_filters.round_qty(position_symbol, required_qty)
            remaining_qty = order_qty - executed_qty
            quantity_matches = (
                abs(remaining_qty - required_qty) <= Decimal("1e-8")
                if exchange_balances is not None
                else 0 < remaining_qty <= position_qty
            )
        except (TypeError, ValueError, ArithmeticError):
            unexpected_orders.append(order)
            continue
        if (
            str(order.get("symbol", "")).upper() == position_symbol
            and str(order.get("side", "")).upper() == "SELL"
            and str(order.get("type", "")).upper() == "STOP_LOSS"
            and str(order.get("status", "")).upper() in {"NEW", "PARTIALLY_FILLED"}
            and executed_qty <= order_qty
            and remaining_qty > 0
            and quantity_matches
        ):
            if coid in active_stops:
                unexpected_orders.append(order)
                continue
            active_stops.add(coid)
        else:
            unexpected_orders.append(order)

    return expected_stops, unexpected_orders, set(expected_stops) - active_stops


def backstop_price(software_stop_price: Decimal, buffer_pct: float) -> Decimal:
    """Exchange backstop sits buffer_pct BELOW the software stop (for a long),
    so the software risk loop exits first in normal operation."""
    return Decimal(str(software_stop_price)) * (Decimal("1") - Decimal(str(buffer_pct)))


@dataclass
class StopPlan:
    symbol: str
    qty: Decimal
    stop_price: Decimal
    coid: str


class ProtectiveStopManager:
    """Thin, fully-injectable orchestration over the exchange's stop orders.

    `client` must expose: place_stop_loss, cancel_order, open_orders (the
    BinanceUSClient subset; tests use tests.fakes.FakeExchange).
    """

    def __init__(self, client, *, settings=None) -> None:
        self._client = client
        self._s = settings or get_settings()

    # ── config ───────────────────────────────────────────────────────────
    @property
    def _prefix(self) -> str:
        return getattr(self._s, "exchange_stop_coid_prefix", "pstop-")

    @property
    def _buffer(self) -> float:
        return float(getattr(self._s, "exchange_stop_buffer_pct", 0.01))

    # ── planning / feasibility ───────────────────────────────────────────
    def plan(self, symbol: str, qty, software_stop_price, entry_ts: str) -> StopPlan:
        raw_stop = backstop_price(software_stop_price, self._buffer)
        try:
            from app.exchange.filters import filters as _filters
            stop_price = _filters.round_price(symbol, raw_stop) if _filters.loaded else raw_stop
        except Exception:  # noqa: BLE001
            stop_price = raw_stop
        return StopPlan(
            symbol=symbol,
            qty=Decimal(str(qty)),
            stop_price=stop_price,
            coid=stop_coid(self._prefix, symbol, entry_ts),
        )

    @staticmethod
    def feasible(plan: StopPlan, *, min_notional: Decimal) -> tuple[bool, str]:
        """Whether a protective stop CAN be placed — used to BLOCK a new entry
        before buying (never create a position we can't protect)."""
        if plan.qty <= 0:
            return False, "stop_qty_zero"
        if plan.stop_price <= 0:
            return False, "stop_price_invalid"
        if plan.qty * plan.stop_price < min_notional:
            return False, f"stop_below_min_notional({plan.qty * plan.stop_price:.4f}<{min_notional})"
        return True, "ok"

    # ── single-position operations ───────────────────────────────────────
    async def place(self, plan: StopPlan) -> Optional[Order]:
        try:
            order = await self._client.place_stop_loss(
                symbol=plan.symbol, quantity=plan.qty, stop_price=plan.stop_price,
                client_order_id=plan.coid, side=OrderSide.SELL,
            )
            if order.status is not OrderStatus.NEW:
                quarantine_position(plan.symbol, f"protective stop placement status: {order.status}", plan.coid)
                return None
            log.info("protective stop PLACED %s qty=%s stop=%s coid=%s",
                     plan.symbol, plan.qty, plan.stop_price, plan.coid)
            return order
        except Exception as exc:  # noqa: BLE001
            log.critical("protective stop PLACE FAILED %s qty=%s stop=%s: %s",
                         plan.symbol, plan.qty, plan.stop_price, exc)
            quarantine_position(plan.symbol, "protective stop placement failed", plan.coid)
            return None

    async def inspect(self, symbol: str, entry_ts: str) -> tuple[str, Optional[dict]]:
        """Verify whether this position's stop is open, terminal, filled or unknown."""
        coid = stop_coid(self._prefix, symbol, entry_ts)
        state, raw = await self.inspect_order(symbol, coid)
        if state in {"ambiguous", "partial"}:
            quarantine_position(symbol, f"protective stop verification: {state}", coid)
        return state, raw

    async def inspect_order(self, symbol: str, client_order_id: str) -> tuple[str, Optional[dict]]:
        """Verify an order by client ID against both open orders and order history."""
        try:
            orders = await self._client.open_orders(symbol)
            if not isinstance(orders, list) or any(
                not isinstance(order, dict) or not isinstance(order.get("clientOrderId"), str)
                for order in orders
            ):
                return "ambiguous", None
            is_open = any(
                isinstance(order, dict)
                and order.get("clientOrderId") == client_order_id
                for order in orders
            )
            lookup = getattr(self._client, "get_order_by_client_id", None)
            if lookup is not None:
                outcome, raw = await lookup(symbol, client_order_id)
            else:
                raw = await self._client.get_order(symbol, client_order_id)
                outcome = "found" if isinstance(raw, dict) else "inconclusive"
        except Exception as exc:  # noqa: BLE001
            log.warning("protective stop inspection failed for %s: %s", symbol, exc)
            return "ambiguous", None

        if outcome == "confirmed_absent":
            return ("open" if is_open else "absent"), None
        if outcome != "found" or not isinstance(raw, dict):
            return "ambiguous", raw if isinstance(raw, dict) else None
        if (
            raw.get("symbol") != symbol
            or raw.get("clientOrderId") != client_order_id
            or raw.get("executedQty") is None
        ):
            return "ambiguous", raw
        try:
            executed = financial_decimal(raw["executedQty"], "stop executed quantity")
            if "origQty" in raw and executed > financial_decimal(raw["origQty"], "stop original quantity", positive=True):
                raise ValueError("stop execution exceeds original quantity")
        except ValueError:
            return "ambiguous", raw

        status = str(raw.get("status") or "").upper()
        if status == "FILLED":
            return ("ambiguous" if is_open or executed <= 0 else "filled"), raw
        if executed > 0 or status == "PARTIALLY_FILLED":
            return "partial", raw
        if is_open:
            return "open", raw
        if status in {"CANCELED", "EXPIRED", "REJECTED"}:
            return "canceled", raw
        return "ambiguous", raw

    async def cancel(self, symbol: str, entry_ts: str) -> str:
        """Cancel a resting stop, then verify terminal status and zero execution.

        A successful cancellation response alone is not proof that the stop
        cannot still execute. Unverified or partially executed orders are
        reported distinctly so callers can fail closed.
        """
        coid = stop_coid(self._prefix, symbol, entry_ts)
        try:
            await self._client.cancel_order(symbol, coid)
        except Exception as exc:  # noqa: BLE001
            log.warning("protective stop cancel request failed for %s: %s", symbol, exc)
        state, _raw = await self.inspect(symbol, entry_ts)
        if state not in {"canceled", "absent"}:
            quarantine_position(symbol, f"protective stop cancellation: {state}", coid)
        return state

    async def replace(self, symbol: str, qty, software_stop_price, entry_ts: str) -> Optional[Order]:
        """Cancel + re-place for the remaining qty after a TP1/TP2 partial exit,
        or at a higher ratcheted stop. Idempotent (same coid)."""
        state = await self.cancel(symbol, entry_ts)
        if state not in {"canceled", "absent"}:
            log.error("protective stop replacement blocked for %s: cancel state=%s", symbol, state)
            return None
        return await self.place(self.plan(symbol, qty, software_stop_price, entry_ts))

    async def detect_fill(self, symbol: str, entry_ts: str) -> Optional[dict]:
        """If this position's stop has FILLED on the exchange, return its actual
        fill price + commission so a software exit records exit_reason=
        exchange_stop at the REAL price/fee instead of double-selling. None if
        the stop is still resting, absent, or the lookup is inconclusive."""
        state, raw = await self.inspect(symbol, entry_ts)
        if state == "partial":
            try:
                executed_qty = Decimal(str(raw.get("executedQty") or "0"))
            except (InvalidOperation, ValueError, TypeError):
                return {"status": "AMBIGUOUS"}
            return {"status": "PARTIALLY_FILLED", "executed_qty": executed_qty}
        if state != "filled" or not isinstance(raw, dict):
            return None
        # A market STOP_LOSS reports price="0.00000000"; the ONLY honest fill
        # price is the executed average = cummulativeQuoteQty / executedQty
        # (note Binance's real field spelling). Never fall back to the price/
        # stopPrice fields — that records a bogus (often 0) exit.
        try:
            executed_qty = financial_decimal(raw["executedQty"], "stop fill quantity", positive=True)
            cum_quote = financial_decimal(raw["cummulativeQuoteQty"], "stop fill quote", positive=True)
            fill_price = financial_decimal(cum_quote / executed_qty, "stop fill price", positive=True)
        except (KeyError, InvalidOperation, ValueError, TypeError):
            quarantine_position(symbol, "protective stop fill evidence is incomplete")
            return None
        fee, fee_asset = await self._fill_commission(symbol, raw)
        if fee is None or fee_asset is None or position_is_quarantined(symbol):
            quarantine_position(symbol, "protective stop fee evidence is incomplete")
            return {"status": "AMBIGUOUS"}
        return {
            "status": "FILLED",
            "executed_qty": executed_qty,
            "fill_price": fill_price,
            "fee": fee,
            "fee_asset": fee_asset,
        }

    async def _fill_commission(
        self, symbol: str, raw: dict
    ) -> tuple[Optional[Decimal], Optional[str]]:
        """Return a verified single-asset commission or leave it unresolved."""
        order_id = raw.get("orderId")
        if order_id is None:
            return None, None
        try:
            trades = await self._client.my_trades(symbol, order_id)
        except ValueError:
            quarantine_position(symbol, "invalid protective stop trade evidence")
            raise
        except Exception:  # noqa: BLE001
            return None, None
        from app.trading.fill_reconcile import QTY_TOLERANCE, summarize_trades

        try:
            summary = summarize_trades(trades, order_id)
            executed = financial_decimal(raw.get("executedQty"), "stop executed quantity", positive=True)
            quote = financial_decimal(raw.get("cummulativeQuoteQty"), "stop executed quote", positive=True)
            if abs(summary["qty"] - executed) > QTY_TOLERANCE or abs(summary["quote"] - quote) > QTY_TOLERANCE:
                return None, None
        except ValueError:
            quarantine_position(symbol, "invalid protective stop trade evidence")
            return None, None
        commissions = summary["commission"]
        if len(commissions) != 1 or "?" in commissions:
            return None, None
        asset, amount = next(iter(commissions.items()))
        return Decimal(amount), asset

    async def ratchet(self, symbol: str, qty, software_stop_price, entry_ts: str) -> Optional[Order]:
        """Move the exchange stop UP only (never down), and only by at least
        exchange_stop_ratchet_min_step_pct of the resting stop (avoids churn).
        No-op otherwise."""
        new_stop = backstop_price(software_stop_price, self._buffer)
        coid = stop_coid(self._prefix, symbol, entry_ts)
        cur = next((o for o in await self.list_bot_stops(symbol)
                    if o.get("clientOrderId") == coid), None)
        if cur is not None:
            cur_stop = Decimal(str(cur.get("stopPrice", "0")))
            min_step = Decimal(str(getattr(self._s, "exchange_stop_ratchet_min_step_pct", 0.01)))
            if new_stop < cur_stop * (Decimal("1") + min_step):
                return None  # not a big enough upward move — don't churn
        return await self.replace(symbol, qty, software_stop_price, entry_ts)

    # ── fleet reconciliation ─────────────────────────────────────────────
    async def list_bot_stops(self, symbol: Optional[str] = None) -> list[dict]:
        orders = await self._client.open_orders(symbol)
        return [o for o in orders if str(o.get("clientOrderId", "")).startswith(self._prefix)]

    async def reconcile(
        self, desired: dict[str, StopPlan], *, symbol: Optional[str] = None
    ) -> dict:
        """Ensure every open position has its stop and unmatched orders are flagged.

        `desired` maps symbol -> StopPlan (one per open position). Places any
        missing stop; flags unmatched prefix orders for operator review.
        """
        existing = await self.list_bot_stops(symbol)
        by_coid = {o.get("clientOrderId"): o for o in existing}
        desired_coids = {p.coid for p in desired.values()}
        placed: list[str] = []
        failed: list[str] = []
        kept: list[str] = []
        canceled_orphans: list[str] = []

        for sym, plan in desired.items():
            existing_order = by_coid.get(plan.coid)
            if existing_order is None:
                if await self.place(plan) is not None:
                    placed.append(sym)
                else:
                    failed.append(sym)
            elif self._matches_plan(existing_order, plan):
                kept.append(sym)
            else:
                order_symbol = str(existing_order.get("symbol", "")).upper()
                if order_symbol != sym.upper():
                    quarantine_position(sym, "protective stop client ID belongs to another symbol", plan.coid)
                    failed.append(sym)
                    continue
                try:
                    original = financial_decimal(
                        existing_order.get("origQty"), "stop original quantity", positive=True
                    )
                    executed = financial_decimal(
                        existing_order.get("executedQty", "0"), "stop executed quantity"
                    )
                except ValueError:
                    original, executed = Decimal("0"), Decimal("0")
                if (
                    str(existing_order.get("status", "")).upper() != "NEW"
                    or str(existing_order.get("side", "")).upper() != "SELL"
                    or str(existing_order.get("type", "")).upper() != "STOP_LOSS"
                    or executed != 0
                    or original <= 0
                ):
                    quarantine_position(sym, "protective stop mismatch is not safely replaceable", plan.coid)
                    failed.append(sym)
                    continue
                try:
                    await self._client.cancel_order(sym, plan.coid)
                except Exception as exc:  # noqa: BLE001
                    log.warning("mismatched protective stop cancel failed for %s: %s", sym, exc)
                state, _raw = await self.inspect_order(sym, plan.coid)
                if state not in {"canceled", "absent"}:
                    quarantine_position(sym, f"mismatched protective stop cancellation: {state}", plan.coid)
                    failed.append(sym)
                elif await self.place(plan) is not None:
                    placed.append(sym)
                else:
                    failed.append(sym)
            guard = (position_guards.get() or {}).get(sym.upper())
            if guard is not None and guard.quarantined:
                return {"placed": placed, "failed": failed, "kept": kept,
                        "canceled_orphans": canceled_orphans}

        for coid, o in by_coid.items():
            if coid not in desired_coids:
                quarantine_position(str(o.get("symbol") or ""), "unmatched stop ownership", coid)
                log.error("unmatched protective-stop prefix; ownership requires review: %s", coid)
                failed.append(coid)

        return {"placed": placed, "failed": failed, "kept": kept,
                "canceled_orphans": canceled_orphans}

    @staticmethod
    def _matches_plan(order: dict, plan: StopPlan) -> bool:
        if (
            str(order.get("symbol", "")).upper() != plan.symbol.upper()
            or str(order.get("side", "")).upper() != "SELL"
            or str(order.get("type", "")).upper() != "STOP_LOSS"
            or str(order.get("status", "")).upper() not in {"NEW", "PARTIALLY_FILLED"}
        ):
            return False
        try:
            original = financial_decimal(order.get("origQty"), "stop original quantity", positive=True)
            executed = financial_decimal(order.get("executedQty", "0"), "stop executed quantity")
            stop_price = financial_decimal(order.get("stopPrice"), "stop price", positive=True)
        except ValueError:
            return False
        remaining = original - executed
        return (
            executed <= original
            and remaining > 0
            and stop_price > 0
            and abs(remaining - plan.qty) <= _STOP_QTY_TOLERANCE
        )
