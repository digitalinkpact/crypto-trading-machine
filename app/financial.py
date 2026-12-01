"""Validation shared by live financial-data and execution boundaries."""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Any


def financial_decimal(value: Any, name: str, *, positive: bool = False) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f"{name} is missing or invalid")
    try:
        result = Decimal(str(value))
        converted = float(result)
    except (InvalidOperation, ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{name} is not a supported number") from exc
    if (
        not result.is_finite()
        or not math.isfinite(converted)
        or (result != 0 and converted == 0)
        or result < 0
        or (positive and result == 0)
    ):
        raise ValueError(f"{name} is not a supported {'positive' if positive else 'non-negative'} number")
    return result


def live_position_values(position: Any) -> tuple[Decimal, Decimal]:
    if not isinstance(position, dict) or not isinstance(position.get("symbol"), str) or not position["symbol"]:
        raise ValueError("invalid live position")
    qty = financial_decimal(position.get("qty"), "position quantity", positive=True)
    price = financial_decimal(position.get("entry_price"), "position entry price", positive=True)
    financial_decimal(qty * price, "position value", positive=True)
    return qty, price


def balance_map(value: Any, name: str) -> dict[str, Decimal]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} is not a balance map")
    result: dict[str, Decimal] = {}
    for asset, qty in value.items():
        if not isinstance(asset, str) or not asset or asset != asset.strip().upper():
            raise ValueError(f"{name} contains an invalid asset")
        result[asset] = financial_decimal(qty, f"{name} {asset}")
    return result


def exchange_balance_maps(account: Any) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    if not isinstance(account, dict) or not isinstance(account.get("balances"), list):
        raise ValueError("invalid exchange balance snapshot")
    total: dict[str, Decimal] = {}
    free: dict[str, Decimal] = {}
    for row in account["balances"]:
        if not isinstance(row, dict):
            raise ValueError("invalid exchange balance row")
        asset = row.get("asset")
        if (
            not isinstance(asset, str) or not asset
            or asset != asset.strip().upper() or asset in total
        ):
            raise ValueError("invalid or duplicate exchange balance asset")
        free[asset] = financial_decimal(row.get("free"), f"{asset} free balance")
        locked = financial_decimal(row.get("locked"), f"{asset} locked balance")
        total[asset] = financial_decimal(free[asset] + locked, f"{asset} total balance")
    return total, free


def exchange_asset_balance(account: Any, asset: str) -> tuple[Decimal, Decimal]:
    """(total, free) for one asset from a raw exchange account payload.

    Validates the payload structure and exactly one well-formed row for ``asset``;
    rows for other assets are not valued, so an unrelated bad holding cannot
    affect the result. A missing or duplicated row raises rather than reading as
    zero. For per-position protective exits only — never for account-level
    equity, exposure or BUY decisions, which require ``validate_live_snapshot``.
    """
    if (
        not isinstance(account, dict)
        or not isinstance(account.get("balances"), list)
        or type(account.get("canTrade")) is not bool
        or account.get("accountType") != "SPOT"
    ):
        raise ValueError("invalid exchange balance snapshot")
    rows = [
        row for row in account["balances"]
        if isinstance(row, dict) and row.get("asset") == asset
    ]
    if len(rows) != 1:
        raise ValueError(f"{asset} balance is missing or duplicated")
    free = financial_decimal(rows[0].get("free"), f"{asset} free balance")
    locked = financial_decimal(rows[0].get("locked"), f"{asset} locked balance")
    return financial_decimal(free + locked, f"{asset} total balance"), free


def validate_live_snapshot(snapshot: Any) -> tuple[Decimal, Decimal, dict[str, Decimal]]:
    if not isinstance(snapshot, dict):
        raise ValueError("invalid live portfolio snapshot")
    total = financial_decimal(snapshot.get("total_usdt"), "portfolio total")
    cash = financial_decimal(snapshot.get("usdt_cash"), "available USDT")
    balances = balance_map(snapshot.get("all_balances"), "total balances")
    free = balance_map(snapshot.get("free_balances"), "free balances")
    if (
        set(balances) != set(free)
        or "USDT" not in balances
        or any(free[asset] > qty for asset, qty in balances.items())
        or free["USDT"] != cash
        or cash > total
        or type(snapshot.get("can_trade")) is not bool
        or snapshot.get("account_type") != "SPOT"
    ):
        raise ValueError("contradictory live portfolio balances")
    holdings = snapshot.get("holdings")
    if not isinstance(holdings, list):
        raise ValueError("invalid live portfolio holdings")
    seen: set[str] = set()
    value = balances["USDT"] + balances.get("USD", Decimal("0"))
    for holding in holdings:
        if not isinstance(holding, dict):
            raise ValueError("invalid portfolio holding")
        asset = holding.get("asset")
        if (
            not isinstance(asset, str) or asset in seen or asset in {"USDT", "USD"}
            or asset not in balances
        ):
            raise ValueError("invalid or duplicate portfolio holding")
        qty = financial_decimal(holding.get("qty"), "holding quantity", positive=True)
        price = financial_decimal(holding.get("price_usdt"), "holding price", positive=True)
        amount = financial_decimal(holding.get("value_usdt"), "holding value", positive=True)
        if qty != balances[asset] or amount != financial_decimal(qty * price, "holding value", positive=True):
            raise ValueError("contradictory portfolio holding")
        value += amount
        seen.add(asset)
    if seen != {asset for asset, qty in balances.items() if asset not in {"USDT", "USD"} and qty > 0}:
        raise ValueError("portfolio holding valuation is incomplete")
    if financial_decimal(value, "portfolio valuation") != total:
        raise ValueError("portfolio total does not match holdings")
    return total, cash, free
