"""Portfolio valuation — works for both LIVE (Binance.US) and PAPER modes."""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from app.config import get_settings
from app.exchange import BinanceUSClient
from app.financial import exchange_balance_maps, financial_decimal, validate_live_snapshot
from app.logging_setup import get_logger

log = get_logger(__name__)


async def portfolio_snapshot(
    client: Optional[BinanceUSClient] = None,
    mode: Optional[str] = None,
) -> dict:
    """Return total + per-asset portfolio value in USDT.

    `mode` overrides `settings.paper_trading`. When PAPER, balances come from
    the SQLite store; when LIVE, from Binance.US `account()`.
    """
    if mode is None:
        mode = "paper" if get_settings().paper_trading else "live"

    if mode == "paper":
        # Local import to avoid a circular import at module load time.
        from app.trading.paper import paper_exchange
        return await paper_exchange.snapshot()

    client = client or BinanceUSClient()
    account = await client.account()
    if (
        not isinstance(account, dict)
        or type(account.get("canTrade")) is not bool
        or account.get("accountType") != "SPOT"
        or not isinstance(account.get("balances"), list)
    ):
        raise ValueError("invalid live exchange account snapshot")
    can_trade = account["canTrade"]
    account_type = account["accountType"]

    usdt_cash = Decimal("0")
    quote_cash_total = Decimal("0")
    holdings: list[dict] = []
    all_balances, free_balances = exchange_balance_maps(account)
    for asset, qty in all_balances.items():
        free_qty = free_balances[asset]
        if qty == 0:
            continue
        if asset == "USDT":
            usdt_cash = free_qty
            quote_cash_total += qty
            continue
        if asset == "USD":
            # Binance.US account balances can include fiat USD even though no
            # USDUSDT market exists. USD is already the account's quote cash,
            # so value it at par rather than silently omit it from equity.
            quote_cash_total += qty
            continue
        symbol = f"{asset}USDT"
        try:
            price = financial_decimal(
                await client.ticker_price(symbol), f"{symbol} price", positive=True
            )
        except Exception as exc:  # noqa: BLE001
            log.error("portfolio valuation failed for %s: %s", symbol, type(exc).__name__)
            raise ValueError(f"portfolio valuation unavailable for {symbol}") from exc
        value = financial_decimal(qty * price, f"{symbol} value", positive=True)
        holdings.append({
            "asset": asset, "qty": qty,
            "price_usdt": price, "value_usdt": value,
        })

    total = quote_cash_total + sum((h["value_usdt"] for h in holdings), Decimal("0"))
    snapshot = {
        "total_usdt": total,
        "usdt_cash": usdt_cash,
        "holdings": holdings,
        "all_balances": all_balances,
        "free_balances": free_balances,
        "can_trade": can_trade,
        "account_type": account_type,
    }
    validate_live_snapshot(snapshot)
    return snapshot
