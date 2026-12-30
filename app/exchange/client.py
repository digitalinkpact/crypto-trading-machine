"""Binance.US async client.

Uses `binance-connector` (official). Wraps REST in asyncio.to_thread so the rest
of the app stays async-first. All order placement is gated by `dry_run`.
"""
from __future__ import annotations

import asyncio
import re
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import pandas as pd
from binance.spot import Spot  # type: ignore[import-untyped]

from app.config import Settings, Timeframe, TradingMode, get_settings, running_under_pytest
from app.financial import financial_decimal
from app.logging_setup import get_logger
from app.trading.execution_context import position_guards

from .models import Order, OrderSide, OrderStatus, OrderType
from .rate_limiter import RateLimiter
from .telemetry import exchange_telemetry

log = get_logger(__name__)
_inflight_guarded_calls: set[object] = set()
_inflight_guarded_calls_lock = threading.Lock()
_guarded_tasks: set[asyncio.Task] = set()
exchange_rate_limiter = RateLimiter(rate=10, per=1.0, weight_limit=6000)
_READ_ONLY_OPERATIONS = frozenset({
    "account", "klines", "ticker_price", "order_book", "trade_fees",
    "open_orders", "my_trades", "order_confirmation",
})
_OPERATION_WEIGHTS = {
    "account": 20,
    "trade_fees": 20,
    "order_confirmation": 4,
    "klines": 2,
    "ticker_price": 2,
    "my_trades": 5,
    "place_order": 1,
    "place_stop_loss": 1,
    "cancel_order": 1,
}
# Operations whose failure can leave a specific order's outcome unknown. Only
# these are tied to a managed-position guard (begin/shield/quarantine), and only
# through their explicit `symbol=` keyword. Read-only account, ticker, market
# data, open-order and trade reads never quarantine a position; their callers
# decide how to fail closed.
_ORDER_OUTCOME_OPERATIONS = frozenset({
    "place_order", "place_stop_loss", "cancel_order", "order_confirmation",
})


def _request_weight(operation: str, kwargs: dict[str, Any]) -> int:
    if operation == "klines":
        limit = kwargs.get("limit", 500)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("klines limit must be a positive integer")
        if limit <= 100:
            return 1
        if limit <= 500:
            return 2
        if limit <= 1000:
            return 5
        if limit <= 5000:
            return 10
        raise ValueError("klines limit exceeds the exchange maximum")
    if operation == "my_trades" and not kwargs.get("orderId"):
        return 20
    if operation == "open_orders":
        return 6 if kwargs.get("symbol") else 80
    if operation == "order_book":
        limit = kwargs.get("limit", 10)
        if limit <= 100:
            return 5
        if limit <= 500:
            return 25
        if limit <= 1000:
            return 50
        return 250
    return _OPERATION_WEIGHTS.get(operation, 1)


class InvalidOrderResponse(ValueError):
    """An exchange order response cannot establish the submitted order's outcome."""


def _new_client_order_id(prefix: str = "ctm") -> str:
    """Idempotency key for orders. Binance.US allows up to 36 chars."""
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def _validate_order_financial_response(raw: Any) -> None:
    if not isinstance(raw, dict):
        raise ValueError("invalid exchange order response")
    values = {}
    for key in ("origQty", "executedQty", "cummulativeQuoteQty", "price", "stopPrice"):
        if key in raw:
            values[key] = financial_decimal(raw[key], f"order {key}")
    if "origQty" in values and "executedQty" in values and values["executedQty"] > values["origQty"]:
        raise ValueError("executed quantity exceeds original order quantity")
    if raw.get("status") in {"FILLED", "PARTIALLY_FILLED"} and (
        "executedQty" not in values or values["executedQty"] == 0
    ):
        raise ValueError("filled order has no valid executed quantity")
    if "fills" in raw:
        if not isinstance(raw["fills"], list):
            raise ValueError("invalid order fills")
        fill_qty = Decimal("0")
        for fill in raw["fills"]:
            if not isinstance(fill, dict):
                raise ValueError("invalid order fill")
            qty = financial_decimal(fill.get("qty"), "fill quantity", positive=True)
            price = financial_decimal(fill.get("price"), "fill price", positive=True)
            financial_decimal(qty * price, "fill notional", positive=True)
            fill_qty += qty
            if "commission" in fill:
                financial_decimal(fill["commission"], "fill commission")
        if raw["fills"] and ("executedQty" not in values or fill_qty != values["executedQty"]):
            raise ValueError("fill quantities do not match executed quantity")


def _extract_avg_fill_price(raw: dict[str, Any]) -> Optional[Decimal]:
    """Best-effort average fill price from Binance order payload.

    Priority:
      1) Weighted average from fills[] (price * qty / sum(qty))
      2) cummulativeQuoteQty / executedQty
      3) explicit price field
    """
    fills = raw.get("fills")
    if isinstance(fills, list) and fills:
        total_qty = Decimal("0")
        total_quote = Decimal("0")
        for fill in fills:
            try:
                qty = Decimal(str(fill.get("qty", "0")))
                px = Decimal(str(fill.get("price", "0")))
            except (ValueError, TypeError, ArithmeticError):  # noqa: BLE001
                continue
            if qty <= 0 or px <= 0:
                continue
            total_qty += qty
            total_quote += (qty * px)
        if total_qty > 0:
            return total_quote / total_qty

    try:
        executed_qty = Decimal(str(raw.get("executedQty", "0")))
        cum_quote = Decimal(str(raw.get("cummulativeQuoteQty", "0")))
        if executed_qty > 0 and cum_quote > 0:
            return cum_quote / executed_qty
    except (ValueError, TypeError, ArithmeticError):  # noqa: BLE001
        pass

    try:
        px = Decimal(str(raw.get("price", "0")))
        if px > 0:
            return px
    except (ValueError, TypeError, ArithmeticError):  # noqa: BLE001
        pass
    return None


def _extract_commission(raw: dict[str, Any]) -> tuple[Optional[Decimal], Optional[str]]:
    """Sum the REAL commission Binance charged, from the order's fills[].

    Returns (total_commission, commission_asset) only when every fill paid
    commission in the SAME asset — a mixed-asset order (e.g. partially paid
    in BNB, partially in the quote asset) can't be summed into one honest
    number, so this returns (None, None) rather than fabricate one. Callers
    must fall back to a modeled fee estimate in that case.
    """
    fills = raw.get("fills")
    if not isinstance(fills, list) or not fills:
        return None, None
    total = Decimal("0")
    asset: Optional[str] = None
    for fill in fills:
        try:
            commission = Decimal(str(fill.get("commission", "0")))
        except (InvalidOperation, ValueError, TypeError):
            return None, None
        fill_asset = fill.get("commissionAsset")
        if asset is None:
            asset = fill_asset
        elif fill_asset != asset:
            return None, None  # mixed commission assets — don't guess
        total += commission
    return (total, asset) if asset else (None, None)


def _safe_order_status(raw_status: Any) -> OrderStatus:
    try:
        return OrderStatus(str(raw_status or "NEW"))
    except ValueError:
        return OrderStatus.NEW


class BinanceUSClient:
    """Thin async wrapper around binance-connector's Spot client."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self._settings = settings or get_settings()
        # Tests may never hold signing credentials, so no test can authenticate
        # a real Binance.US order regardless of how settings were loaded.
        credentialed = not running_under_pytest()
        self._spot = Spot(
            api_key=(self._settings.binance_api_key.get_secret_value() or None) if credentialed else None,
            api_secret=(self._settings.binance_api_secret.get_secret_value() or None) if credentialed else None,
            base_url=self._settings.binance_base_url,
            timeout=10,
        )

    def generate_client_order_id(self, prefix: str = "ctm") -> str:
        """Create a Binance-safe client order id used for idempotency."""
        return _new_client_order_id(prefix)

    @property
    def _simulation(self) -> bool:
        return (self._settings.trading_mode != TradingMode.LIVE
                or self._settings.dry_run or self._settings.paper_trading)

    async def _api_call(self, operation: str, func, *args, **kwargs):
        started = asyncio.get_running_loop().time()
        guards = position_guards.get() or {}
        symbol = kwargs.get("symbol")
        guard = (
            guards.get(symbol.upper())
            if operation in _ORDER_OUTCOME_OPERATIONS and isinstance(symbol, str) and symbol
            else None
        )
        client_order_id = kwargs.get("newClientOrderId") or kwargs.get("origClientOrderId")
        weight = _request_weight(operation, kwargs)
        if guard is None and (
            operation in {"place_stop_loss", "cancel_order"}
            or (operation == "place_order" and kwargs.get("side") == OrderSide.SELL.value)
        ):
            raise RuntimeError("live SELL and protective-stop operations require a position guard")
        # A BUY whose request has completed (raised or returned an unusable
        # response) leaves no exchange call in flight. Its outcome is recorded as
        # an unresolved intent with an order_outcome_unknown halt by the caller,
        # which blocks further BUYs; quarantining the shared position guard would
        # also stop the already-held position's protective exits. A cancelled BUY
        # (worker possibly still in flight) is still quarantined below.
        completed_buy = operation == "place_order" and kwargs.get("side") == OrderSide.BUY.value

        def validate_result(result):
            if operation == "place_stop_loss" and (
                not isinstance(result, dict)
                or result.get("status") != "NEW"
                or result.get("orderId") is None
                or result.get("symbol") != symbol
                or result.get("clientOrderId") != client_order_id
            ):
                if guard is not None:
                    guard.quarantine("protective stop placement response is ambiguous", client_order_id)
                raise RuntimeError("protective stop placement response is ambiguous")
            if operation in {"place_order", "place_stop_loss", "cancel_order", "order_confirmation"}:
                try:
                    _validate_order_financial_response(result)
                    if operation == "place_order" and "executedQty" in result:
                        if financial_decimal(result["executedQty"], "executed quantity") > financial_decimal(
                            kwargs.get("quantity"), "requested quantity", positive=True
                        ):
                            raise ValueError("execution exceeds requested quantity")
                except ValueError as exc:
                    if guard is not None and not completed_buy:
                        guard.quarantine("invalid exchange order response", client_order_id)
                    raise InvalidOrderResponse("invalid exchange order financial response") from exc
            return result

        if guard is None:
            try:
                async def invoke():
                    return await asyncio.to_thread(func, *args, **kwargs)

                if operation in _READ_ONLY_OPERATIONS:
                    result = await exchange_rate_limiter.run_with_retries(invoke, weight=weight)
                else:
                    await exchange_rate_limiter.acquire(weight)
                    result = await invoke()
            except Exception as exc:
                exchange_telemetry.record(operation, asyncio.get_running_loop().time() - started, exc)
                raise
            exchange_telemetry.record(operation, asyncio.get_running_loop().time() - started)
            return validate_result(result)
        await exchange_rate_limiter.acquire(weight)
        guard.begin(operation, client_order_id)
        worker_token = object()
        with _inflight_guarded_calls_lock:
            _inflight_guarded_calls.add(worker_token)

        def run_worker():
            try:
                return func(*args, **kwargs)
            finally:
                with _inflight_guarded_calls_lock:
                    _inflight_guarded_calls.discard(worker_token)

        task = asyncio.create_task(asyncio.to_thread(run_worker))
        _guarded_tasks.add(task)

        def finished(completed: asyncio.Task) -> None:
            _guarded_tasks.discard(completed)
            if not completed.cancelled():
                error = completed.exception()
                if error is not None:
                    log.warning("exchange worker %s completed with %s", operation, type(error).__name__)

        task.add_done_callback(finished)
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            guard.quarantine(f"exchange {operation} cancelled", client_order_id)
            raise
        except Exception as exc:
            absent = operation == "order_confirmation" and (
                "-2013" in str(exc)
                or re.search(r"order\s+does\s+not\s+exist", str(exc), re.IGNORECASE)
            )
            if not absent and not completed_buy:
                guard.quarantine(f"exchange {operation} failed: {type(exc).__name__}", client_order_id)
            exchange_telemetry.record(operation, asyncio.get_running_loop().time() - started, exc)
            raise
        exchange_telemetry.record(operation, asyncio.get_running_loop().time() - started)
        return validate_result(result)

    @staticmethod
    def order_from_raw(
        *,
        symbol: str,
        side: OrderSide,
        type: OrderType,
        quantity: Decimal,
        client_order_id: str,
        raw: dict[str, Any],
    ) -> Order:
        """Reconstruct a domain Order from Binance raw payload."""
        _validate_order_financial_response(raw)
        submitted_at: Optional[datetime] = None
        try:
            transact_ms = raw.get("transactTime")
            if transact_ms is not None:
                submitted_at = datetime.fromtimestamp(float(transact_ms) / 1000.0, tz=timezone.utc)
        except (TypeError, ValueError):
            submitted_at = None
        commission, commission_asset = _extract_commission(raw)
        return Order(
            symbol=symbol,
            side=side,
            type=type,
            quantity=quantity,
            client_order_id=client_order_id,
            status=_safe_order_status(raw.get("status")),
            exchange_order_id=(str(raw.get("orderId")) if raw.get("orderId") is not None else None),
            submitted_at=submitted_at,
            filled_quantity=Decimal(str(raw.get("executedQty", "0"))),
            avg_fill_price=_extract_avg_fill_price(raw),
            commission=commission,
            commission_asset=commission_asset,
            raw=raw,
        )

    async def get_order_by_client_id(
        self, symbol: str, client_order_id: str
    ) -> tuple[str, Optional[dict[str, Any]]]:
        """Lookup order outcome by idempotency key.

        Returns a tuple `(outcome, raw)` where outcome is one of:
        - `"found"`: exchange returned an order payload.
        - `"confirmed_absent"`: exchange confirms no such order exists.
        - `"inconclusive"`: lookup failed or could not be trusted.
        """
        try:
            raw = await self._api_call(
                "order_confirmation", self._spot.get_order,
                symbol=symbol, origClientOrderId=client_order_id,
            )
            if isinstance(raw, dict) and raw:
                return "found", raw
            return "inconclusive", None
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            # Binance "unknown order" is expected when an order truly never landed.
            if "-2013" in msg or re.search(r"order\s+does\s+not\s+exist", msg, re.IGNORECASE):
                return "confirmed_absent", None
            return "inconclusive", None

    async def get_order(self, symbol: str, client_order_id: str) -> Optional[dict[str, Any]]:
        """Raw order payload for a client-order-id, or None if absent/unknown.
        Thin wrapper over get_order_by_client_id for the protective-stop manager."""
        outcome, raw = await self.get_order_by_client_id(symbol, client_order_id)
        return raw if outcome == "found" else None

    # ── Market data ──────────────────────────────────────────────────────
    async def klines(
        self,
        symbol: str,
        timeframe: Timeframe | str,
        limit: int = 500,
    ) -> pd.DataFrame:
        """Fetch OHLCV candles. Returns a DataFrame indexed by close_time (UTC)."""
        interval = timeframe.value if hasattr(timeframe, "value") else str(timeframe)
        raw = await self._api_call("klines", self._spot.klines, symbol, interval, limit=limit)
        cols = [
            "open_time", "open", "high", "low", "close", "volume",
            "close_time", "quote_volume", "trades",
            "taker_base_volume", "taker_quote_volume", "ignore",
        ]
        df = pd.DataFrame(raw, columns=cols)
        for c in ("open", "high", "low", "close", "volume", "quote_volume"):
            df[c] = pd.to_numeric(df[c])
        df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
        return df.set_index("close_time")[
            ["open", "high", "low", "close", "volume", "quote_volume", "trades", "open_time"]
        ]

    async def ticker_price(self, symbol: str) -> Decimal:
        data = await self._api_call("ticker_price", self._spot.ticker_price, symbol)
        if not isinstance(data, dict):
            raise ValueError(f"invalid ticker response for {symbol}")
        return financial_decimal(data.get("price"), f"{symbol} price", positive=True)

    async def order_book(self, symbol: str, limit: int = 10) -> dict[str, Any]:
        """Fetch the L2 order book (top `limit` levels each side).

        Public endpoint — no auth required. Returns the raw Binance.US payload
        with `bids` and `asks` as lists of [price, qty] string pairs.
        """
        return await self._api_call("order_book", self._spot.depth, symbol, limit=limit)

    async def account(self) -> dict[str, Any]:
        return await self._api_call("account", self._spot.account)

    async def trade_fees(self) -> dict[str, Decimal]:
        """Read this account's REAL spot maker/taker fee rates from Binance.US.

        Returns fractions (e.g. ``Decimal("0.001")`` == 0.10%). Prefers the
        ``commissionRates`` block (already decimal strings); falls back to the
        legacy integer ``makerCommission``/``takerCommission`` fields, which are
        expressed in units of 1/10000 (15 -> 0.0015). Signed endpoint — requires
        API credentials. Raises if neither form is present.
        """
        acct = await self._api_call("trade_fees", self._spot.account)
        rates = acct.get("commissionRates") or {}

        def _rate(decimal_key: str, int_key: str) -> Optional[Decimal]:
            v = rates.get(decimal_key)
            if v is not None:
                return Decimal(str(v))
            iv = acct.get(int_key)
            if iv is not None:
                return Decimal(str(iv)) / Decimal("10000")
            return None

        maker = _rate("maker", "makerCommission")
        taker = _rate("taker", "takerCommission")
        if maker is None or taker is None:
            raise RuntimeError(
                "Binance.US account payload had no commission rates "
                "(commissionRates / makerCommission / takerCommission missing)"
            )
        return {"maker": maker, "taker": taker}

    # ── Orders ───────────────────────────────────────────────────────────
    async def place_order(
        self,
        symbol: str,
        side: OrderSide,
        type: OrderType,
        quantity: Decimal,
        price: Optional[Decimal] = None,
        client_order_id: Optional[str] = None,
    ) -> Order:
        """Place an order. Honors `Settings.dry_run` — defaults to safe."""
        coid = client_order_id or _new_client_order_id()
        order = Order(
            symbol=symbol,
            side=side,
            type=type,
            quantity=quantity,
            price=price,
            client_order_id=coid,
            submitted_at=datetime.now(timezone.utc),
        )

        if self._simulation:
            log.warning(
                "[DRY-RUN] %s %s %s qty=%s price=%s coid=%s",
                symbol, side.value, type.value, quantity, price, coid,
            )
            return order.model_copy(update={"status": OrderStatus.DRY_RUN})

        quantity = financial_decimal(quantity, "order quantity", positive=True)
        if price is not None:
            price = financial_decimal(price, "order price", positive=True)
            financial_decimal(quantity * price, "order notional", positive=True)
        # This is the last exchange-boundary protection for all callers,
        # including one-off scripts and any future API path that bypasses the
        # autopilot. SELLs remain available for risk exits and liquidation.
        if side is OrderSide.BUY and not self._settings.live_buys_enabled:
            log.critical(
                "LIVE BUY REJECTED by global kill switch coid=%s symbol=%s",
                coid, symbol,
            )
            return order.model_copy(update={"status": OrderStatus.REJECTED})

        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side.value,
            "type": type.value,
            "quantity": str(quantity),
            "newClientOrderId": coid,
        }
        if type is OrderType.LIMIT:
            if price is None:
                raise ValueError("LIMIT order requires price")
            params["price"] = str(price)
            params["timeInForce"] = "GTC"

        log.info("Submitting order coid=%s symbol=%s side=%s", coid, symbol, side.value)
        raw = await self._api_call("place_order", self._spot.new_order, **params)
        commission, commission_asset = _extract_commission(raw)
        return order.model_copy(
            update={
                "status": OrderStatus(raw.get("status", "NEW")),
                "exchange_order_id": str(raw.get("orderId")),
                "filled_quantity": Decimal(str(raw.get("executedQty", "0"))),
                "avg_fill_price": _extract_avg_fill_price(raw),
                "commission": commission,
                "commission_asset": commission_asset,
                "raw": raw,
            }
        )

    async def cancel_order(self, symbol: str, client_order_id: str) -> dict[str, Any]:
        if self._simulation:
            log.warning("[DRY-RUN] cancel coid=%s symbol=%s", client_order_id, symbol)
            return {"status": "DRY_RUN", "origClientOrderId": client_order_id}
        return await self._api_call(
            "cancel_order", self._spot.cancel_order,
            symbol=symbol, origClientOrderId=client_order_id,
        )

    async def place_stop_loss(
        self,
        symbol: str,
        quantity: Decimal,
        stop_price: Decimal,
        client_order_id: Optional[str] = None,
        side: OrderSide = OrderSide.SELL,
    ) -> Order:
        """Place a resting STOP_LOSS (market) order — the exchange-native
        catastrophe backstop. Honors dry_run/paper (returns DRY_RUN, no network).
        """
        coid = client_order_id or _new_client_order_id()
        order = Order(
            symbol=symbol, side=side, type=OrderType.STOP_LOSS,
            quantity=quantity, stop_price=stop_price, client_order_id=coid,
            submitted_at=datetime.now(timezone.utc),
        )
        if self._simulation:
            log.warning(
                "[DRY-RUN] STOP_LOSS %s qty=%s stop=%s coid=%s",
                symbol, quantity, stop_price, coid,
            )
            return order.model_copy(update={"status": OrderStatus.DRY_RUN})
        quantity = financial_decimal(quantity, "stop quantity", positive=True)
        stop_price = financial_decimal(stop_price, "stop price", positive=True)
        financial_decimal(quantity * stop_price, "stop notional", positive=True)
        if side is OrderSide.BUY and not self._settings.live_buys_enabled:
            log.critical(
                "LIVE BUY REJECTED by global kill switch coid=%s symbol=%s",
                coid, symbol,
            )
            return order.model_copy(update={"status": OrderStatus.REJECTED})
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side.value,
            "type": OrderType.STOP_LOSS.value,
            "quantity": str(quantity),
            "stopPrice": str(stop_price),
            "newClientOrderId": coid,
            "newOrderRespType": "RESULT",
        }
        log.info(
            "Submitting STOP_LOSS coid=%s symbol=%s qty=%s stop=%s",
            coid, symbol, quantity, stop_price,
        )
        raw = await self._api_call("place_stop_loss", self._spot.new_order, **params)
        return order.model_copy(
            update={
                "status": OrderStatus(raw.get("status", "NEW")),
                "exchange_order_id": str(raw.get("orderId")),
                "raw": raw,
            }
        )

    async def open_orders(self, symbol: Optional[str] = None) -> list[dict[str, Any]]:
        kwargs = {"symbol": symbol} if symbol else {}
        return await self._api_call("open_orders", self._spot.get_open_orders, **kwargs)

    async def my_trades(
        self, symbol: str, order_id: int | str
    ) -> list[dict[str, Any]]:
        """Read-only account trades for a single order (REST /api/v3/myTrades).

        Returns the raw trade dicts so callers can recover the REAL commission
        a market order paid (the order payload for a market STOP_LOSS carries no
        usable price/fee). Signed + rate-limited through `_api_call`. Returns an
        empty list in paper/dry_run — there is no live account to query — which
        makes the caller fall back to a modeled fee rather than fabricate one.
        """
        if self._simulation:
            return []
        raw = await self._api_call(
            "my_trades", self._spot.my_trades, symbol=symbol, orderId=order_id,
        )
        if not isinstance(raw, list):
            raise ValueError("invalid exchange trade list")
        return raw

    # ── Liquidation ──────────────────────────────────────────────────────
    async def liquidate_all(self, quote: str = "USDT") -> list[Order]:
        del quote
        raise RuntimeError(
            "arbitrary-balance liquidation is disabled; use the confirmed "
            "managed-position liquidation workflow"
        )
