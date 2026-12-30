#!/usr/bin/env python3
"""Audit every recorded live order against Binance.US without changing SQLite.

    python -m scripts.audit_live_order_evidence \
      --database /path/to/trading.db --verify-exchange

The database must be supplied explicitly. Reads use the descriptor-pinned
snapshot reader from ``check_live_buy_readiness``. Exchange requests are
read-only and sequential; no reconciliation rows or trading state are written.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

os.environ["PROFITSTREAM_NO_LOG_FILE"] = "1"

from app.exchange.client import BinanceUSClient  # noqa: E402
from app.trading.order_evidence import verify_order_evidence  # noqa: E402
from scripts.check_live_buy_readiness import _snapshot_connection  # noqa: E402


def _read_live_snapshot(database: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict]]:
    with _snapshot_connection(database) as (connection, _):
        connection.row_factory = sqlite3.Row
        tables = {
            row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required = {"orders", "order_intents"}
        missing = required - tables
        if missing:
            raise RuntimeError(f"database is missing required tables: {', '.join(sorted(missing))}")

        order_columns = {row["name"] for row in connection.execute("PRAGMA table_info(orders)")}
        intent_columns = {row["name"] for row in connection.execute("PRAGMA table_info(order_intents)")}
        if not {"id", "ts", "mode", "symbol", "side", "qty", "client_order_id"} <= order_columns:
            raise RuntimeError("orders table is missing required audit columns")
        if not {"client_order_id", "mode", "symbol", "side", "status", "updated_at"} <= intent_columns:
            raise RuntimeError("order_intents table is missing required audit columns")

        orders = [
            dict(row) for row in connection.execute(
                "SELECT * FROM orders WHERE mode='live' ORDER BY id"
            )
        ]
        intents = [
            dict(row) for row in connection.execute(
                "SELECT * FROM order_intents WHERE mode='live' ORDER BY updated_at, client_order_id"
            )
        ]
        prior = {}
        if "fill_reconciliation" in tables:
            prior = {
                row["client_order_id"]: dict(row)
                for row in connection.execute(
                    "SELECT client_order_id,stage,discrepancy,checked_at "
                    "FROM fill_reconciliation WHERE mode='live'"
                )
            }
    return orders, intents, prior


def _audit_candidates(
    orders: list[dict[str, Any]], intents: list[dict[str, Any]]
) -> tuple[list[tuple[dict, list[dict]]], list[dict]]:
    candidates: dict[str, tuple[dict, list[dict]]] = {}
    unkeyed: list[dict] = []
    for intent in intents:
        coid = intent.get("client_order_id")
        if not isinstance(coid, str) or not coid:
            unkeyed.append({
                "client_order_id": coid,
                "symbol": intent.get("symbol"),
                "side": intent.get("side"),
                "stage": "UNVERIFIED",
                "discrepancy": "missing_client_order_id",
                "local_order_ids": [],
            })
            continue
        candidates[coid] = (dict(intent, source="intent"), [])

    for order in orders:
        coid = order.get("client_order_id")
        if not isinstance(coid, str) or not coid:
            unkeyed.append({
                "client_order_id": coid,
                "symbol": order.get("symbol"),
                "side": order.get("side"),
                "stage": "UNVERIFIED",
                "discrepancy": "missing_client_order_id",
                "local_order_ids": [order.get("id")],
            })
            continue
        if coid not in candidates:
            candidates[coid] = ({
                "client_order_id": coid,
                "mode": "live",
                "symbol": order.get("symbol"),
                "side": order.get("side"),
                "status": order.get("status", "RECORDED"),
                "updated_at": order.get("ts"),
                "source": "orders",
            }, [])
        candidates[coid][1].append(order)
    return list(candidates.values()), unkeyed


def _public_result(row: dict, local_orders: list[dict], prior: dict | None) -> dict:
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    return {
        "client_order_id": row.get("client_order_id"),
        "source": detail.get("source"),
        "symbol": row.get("symbol"),
        "side": row.get("side"),
        "local_order_ids": [order.get("id") for order in local_orders],
        "local_order_count": len(local_orders),
        "local_statuses": [order.get("status") for order in local_orders],
        "local_qty": row.get("local_qty"),
        "exchange_order_id": row.get("exchange_order_id"),
        "exchange_status": row.get("exchange_status"),
        "executed_qty": row.get("executed_qty"),
        "exchange_quote_qty": row.get("exchange_quote_qty"),
        "trade_qty": row.get("trade_qty"),
        "trade_quote_qty": row.get("trade_quote_qty"),
        "trade_count": row.get("trade_count"),
        "commission": row.get("commission"),
        "stage": row.get("stage", "UNVERIFIED"),
        "discrepancy": row.get("discrepancy"),
        "exchange_order_time": detail.get("exchange_order_time"),
        "exchange_update_time": detail.get("exchange_update_time"),
        "exchange_trades": detail.get("exchange_trades"),
        "reason": detail.get("reason") or detail.get("trades_error"),
        "prior_reconciliation": prior,
    }


async def audit_live_orders(database: Path, client: BinanceUSClient) -> dict:
    started_at = datetime.now(timezone.utc).isoformat()
    orders, intents, prior = _read_live_snapshot(database)
    candidates, unkeyed = _audit_candidates(orders, intents)
    results = list(unkeyed)

    for candidate, local_orders in candidates:
        local = local_orders[0] if local_orders else None
        try:
            row = await verify_order_evidence(candidate, client, local)
        except Exception as exc:  # noqa: BLE001 - continue accounting for remaining orders
            row = {
                **candidate,
                "stage": "UNVERIFIED",
                "discrepancy": f"audit_error:{type(exc).__name__}",
            }

        local_identities = {
            (str(order.get("symbol", "")).upper(), str(order.get("side", "")).upper())
            for order in local_orders
        }
        candidate_identity = (
            str(candidate.get("symbol", "")).upper(),
            str(candidate.get("side", "")).upper(),
        )
        if len(local_orders) > 1 and not row.get("discrepancy"):
            row.update(stage="UNVERIFIED", discrepancy="duplicate_local_order_records")
        elif local_identities and (
            len(local_identities) != 1 or candidate_identity not in local_identities
        ) and not row.get("discrepancy"):
            row.update(stage="UNVERIFIED", discrepancy="local_order_identity_mismatch")
        results.append(_public_result(row, local_orders, prior.get(candidate["client_order_id"])))

    counts = Counter(result["stage"] for result in results)
    return {
        "database": str(database.resolve()),
        "snapshot_type": "descriptor-pinned read-only SQLite snapshot",
        "started_at": started_at,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "live_order_rows": len(orders),
        "live_order_intents": len(intents),
        "unique_order_keys": len(candidates),
        "accounted_results": len(results),
        "stages": dict(sorted(counts.items())),
        "discrepancy_count": sum(bool(result.get("discrepancy")) for result in results),
        "orders": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", type=Path, required=True, help="explicit path to the live SQLite database")
    parser.add_argument(
        "--verify-exchange",
        action="store_true",
        required=True,
        help="confirm that read-only Binance.US order/trade lookups are authorized",
    )
    args = parser.parse_args()
    client = BinanceUSClient()
    if client._simulation:
        raise RuntimeError("refusing audit: BinanceUSClient is configured for simulation")
    if not client._settings.binance_api_key.get_secret_value() or not client._settings.binance_api_secret.get_secret_value():
        raise RuntimeError("refusing audit: Binance.US credentials are unavailable")
    report = asyncio.run(audit_live_orders(args.database, client))
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
