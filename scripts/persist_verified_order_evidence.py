#!/usr/bin/env python3
"""Persist a fresh, clean order-evidence audit to fill_reconciliation only.

This is a manual, one-shot operation. It requires the exact expected order
count and explicit operator confirmations; all checks and inserts run in one
SQLite transaction.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

_TOLERANCE = Decimal("1e-8")
_COLUMNS = (
    "client_order_id", "mode", "symbol", "side", "exchange_order_id",
    "exchange_status", "stage", "executed_qty", "trade_qty", "trade_quote_qty",
    "trade_count", "commission", "local_qty", "discrepancy", "checked_at", "detail",
)


def _timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _decimal(value: Any, name: str, *, positive: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} is invalid") from exc
    if not result.is_finite() or (positive and result <= 0):
        raise ValueError(f"{name} is invalid")
    return result


def _load_report(
    database: Path,
    report_path: Path,
    expected_orders: int,
    *,
    now: datetime,
    max_age_seconds: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], str, str]:
    if expected_orders < 1:
        raise ValueError("expected order count must be positive")
    if max_age_seconds < 1:
        raise ValueError("maximum report age must be positive")

    report_info = os.lstat(report_path)
    if not stat.S_ISREG(report_info.st_mode):
        raise ValueError("audit report must be a regular file")
    if stat.S_IMODE(report_info.st_mode) & 0o077:
        raise ValueError("audit report must not be readable or writable by group or others")
    report_path = report_path.resolve(strict=True)
    report_bytes = report_path.read_bytes()
    if len(report_bytes) > 50 * 1024 * 1024:
        raise ValueError("audit report exceeds the 50 MiB safety limit")
    report_hash = hashlib.sha256(report_bytes).hexdigest()
    try:
        report = json.loads(report_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("audit report is not valid JSON") from exc
    if not isinstance(report, dict):
        raise ValueError("audit report must be a JSON object")

    database = database.resolve(strict=True)
    if report.get("database") != str(database):
        raise ValueError("audit report database path does not match the requested database")
    if report.get("snapshot_type") != "descriptor-pinned read-only SQLite snapshot":
        raise ValueError("audit report was not created from a pinned read-only snapshot")

    started = _timestamp(report.get("started_at"), "audit start time")
    completed = _timestamp(report.get("completed_at"), "audit completion time")
    if now.tzinfo is None:
        raise ValueError("current time must include a timezone")
    current = now.astimezone(timezone.utc)
    if completed < started or completed > current:
        raise ValueError("audit report timestamps are invalid")
    if (current - completed) > timedelta(seconds=max_age_seconds):
        raise ValueError("audit report is stale; run a fresh exchange evidence audit")

    counts = (
        report.get("live_order_rows"),
        report.get("unique_order_keys"),
        report.get("accounted_results"),
        report.get("discrepancy_count"),
    )
    for name, value in zip(
        ("live_order_rows", "unique_order_keys", "accounted_results", "discrepancy_count"),
        counts,
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"audit report {name} must be an integer")
    if counts != (expected_orders, expected_orders, expected_orders, 0):
        raise ValueError("audit report counts do not match the approved clean order set")
    live_order_intents = report.get("live_order_intents")
    if isinstance(live_order_intents, bool) or not isinstance(live_order_intents, int):
        raise ValueError("audit report live_order_intents must be an integer")
    if live_order_intents != 0:
        raise ValueError("audit report includes live order intents outside the approved order set")
    stages = report.get("stages")
    if (
        not isinstance(stages, dict)
        or set(stages) != {"FILLED_VERIFIED"}
        or isinstance(stages["FILLED_VERIFIED"], bool)
        or not isinstance(stages["FILLED_VERIFIED"], int)
        or stages["FILLED_VERIFIED"] != expected_orders
    ):
        raise ValueError("every audited order must be FILLED_VERIFIED")

    evidence_rows = report.get("orders")
    if not isinstance(evidence_rows, list) or len(evidence_rows) != expected_orders:
        raise ValueError("audit report has an incomplete order result set")

    prepared: list[dict[str, Any]] = []
    seen: set[str] = set()
    for evidence in evidence_rows:
        if not isinstance(evidence, dict):
            raise ValueError("audit report contains an invalid order result")
        coid = evidence.get("client_order_id")
        symbol = evidence.get("symbol")
        side = evidence.get("side")
        if not isinstance(coid, str) or not coid or coid in seen:
            raise ValueError("audit report contains a missing or duplicate client order ID")
        seen.add(coid)
        if evidence.get("source") != "orders" or evidence.get("prior_reconciliation") is not None:
            raise ValueError("audit result is not an unreconciled recorded order")
        if evidence.get("stage") != "FILLED_VERIFIED" or evidence.get("discrepancy") is not None:
            raise ValueError("audit result is not a clean verified fill")
        if evidence.get("exchange_status") != "FILLED":
            raise ValueError("verified order status is not FILLED")
        if not isinstance(symbol, str) or not symbol or symbol != symbol.upper():
            raise ValueError("audit result has an invalid symbol")
        if side not in ("BUY", "SELL"):
            raise ValueError("audit result has an invalid side")
        if evidence.get("local_order_count") != 1:
            raise ValueError("audit result must match exactly one local order row")
        local_ids = evidence.get("local_order_ids")
        if (
            not isinstance(local_ids, list)
            or len(local_ids) != 1
            or local_ids[0] is None
            or isinstance(local_ids[0], bool)
        ):
            raise ValueError("audit result has no unique local order row")
        statuses = evidence.get("local_statuses")
        if not isinstance(statuses, list) or len(statuses) != 1:
            raise ValueError("audit result has invalid local status evidence")
        if statuses[0] is not None and not isinstance(statuses[0], str):
            raise ValueError("audit result has invalid local status evidence")
        if not isinstance(evidence.get("exchange_order_id"), str) or not evidence["exchange_order_id"]:
            raise ValueError("audit result has no exchange order ID")

        local_qty = _decimal(evidence.get("local_qty"), "local order quantity")
        executed_qty = _decimal(evidence.get("executed_qty"), "executed quantity")
        trade_qty = _decimal(evidence.get("trade_qty"), "trade quantity")
        order_quote = _decimal(evidence.get("exchange_quote_qty"), "exchange quote quantity")
        trade_quote = _decimal(evidence.get("trade_quote_qty"), "trade quote quantity")
        if (
            abs(local_qty - executed_qty) > _TOLERANCE
            or abs(trade_qty - executed_qty) > _TOLERANCE
            or abs(order_quote - trade_quote) > _TOLERANCE
        ):
            raise ValueError("audit quantities do not reconcile")
        trade_count = evidence.get("trade_count")
        if isinstance(trade_count, bool) or not isinstance(trade_count, int) or trade_count < 1:
            raise ValueError("audit result has no verified exchange trades")
        exchange_trades = evidence.get("exchange_trades")
        if not isinstance(exchange_trades, list) or len(exchange_trades) != trade_count:
            raise ValueError("audit result is missing individual exchange trade evidence")
        commission = evidence.get("commission")
        if not isinstance(commission, dict) or not commission:
            raise ValueError("audit result has no commission evidence")
        reported_commission: dict[str, Decimal] = {}
        for asset, amount in commission.items():
            if not isinstance(asset, str) or not asset or asset != asset.upper():
                raise ValueError("audit result has invalid commission asset")
            commission_amount = _decimal(amount, "commission amount", positive=False)
            if commission_amount < 0:
                raise ValueError("audit result has invalid commission amount")
            reported_commission[asset] = commission_amount
        calculated_qty = Decimal("0")
        calculated_quote = Decimal("0")
        calculated_commission: dict[str, Decimal] = {}
        for trade in exchange_trades:
            if (
                not isinstance(trade, dict)
                or not isinstance(trade.get("order_id"), str)
                or trade["order_id"] != evidence["exchange_order_id"]
            ):
                raise ValueError("audit result has a trade for a different exchange order")
            calculated_qty += _decimal(trade.get("qty"), "exchange trade quantity")
            calculated_quote += _decimal(trade.get("quote_qty"), "exchange trade quote")
            asset = trade.get("commission_asset")
            if not isinstance(asset, str) or not asset or asset != asset.upper():
                raise ValueError("audit result has invalid trade commission asset")
            amount = _decimal(trade.get("commission"), "trade commission", positive=False)
            if amount < 0:
                raise ValueError("audit result has invalid trade commission")
            calculated_commission[asset] = calculated_commission.get(asset, Decimal("0")) + amount
        if (
            abs(calculated_qty - trade_qty) > _TOLERANCE
            or abs(calculated_quote - trade_quote) > _TOLERANCE
            or calculated_commission != reported_commission
        ):
            raise ValueError("individual exchange trades do not match the audit totals")

        prepared.append({
            "client_order_id": coid,
            "mode": "live",
            "symbol": symbol,
            "side": side,
            "exchange_order_id": evidence["exchange_order_id"],
            "exchange_status": "FILLED",
            "stage": "FILLED_VERIFIED",
            "executed_qty": str(executed_qty),
            "trade_qty": str(trade_qty),
            "trade_quote_qty": str(trade_quote),
            "trade_count": trade_count,
            "commission": json.dumps(commission, sort_keys=True, separators=(",", ":")),
            "local_qty": str(local_qty),
            "discrepancy": None,
            "checked_at": completed.isoformat(),
            "detail": json.dumps({
                "source": "read_only_binance_us_order_evidence_audit",
                "audit_started_at": started.isoformat(),
                "audit_completed_at": completed.isoformat(),
                "audit_report_sha256": report_hash,
                "local_order_ids": local_ids,
                "local_statuses": statuses,
                "exchange_quote_qty": str(order_quote),
                "trade_quote_qty": str(trade_quote),
                "trade_count": trade_count,
                "commission": commission,
                "exchange_order_time": evidence.get("exchange_order_time"),
                "exchange_update_time": evidence.get("exchange_update_time"),
                "exchange_trades": exchange_trades,
            }, sort_keys=True, separators=(",", ":")),
            "local_order_ids": local_ids,
        })
    if len(seen) != expected_orders:
        raise ValueError("audit report contains duplicate orders")
    return report, prepared, report_hash, completed.isoformat()


def persist_verified_order_evidence(
    database: Path,
    report_path: Path,
    expected_orders: int,
    *,
    now: datetime | None = None,
    max_age_seconds: int = 900,
) -> tuple[int, str]:
    database_info = os.lstat(database)
    if not stat.S_ISREG(database_info.st_mode):
        raise ValueError("database must be a regular file")
    database = database.resolve(strict=True)
    journal = Path(f"{database}-journal")
    wal = Path(f"{database}-wal")
    shm = Path(f"{database}-shm")
    if journal.exists():
        raise ValueError("database has a rollback journal")
    if wal.exists() != shm.exists():
        raise ValueError("database has an incomplete WAL sidecar pair")
    for sidecar in (wal, shm):
        if sidecar.exists() and not stat.S_ISREG(os.lstat(sidecar).st_mode):
            raise ValueError("database WAL sidecars must be regular files")

    _, rows, report_hash, _ = _load_report(
        database, report_path, expected_orders, now=now or datetime.now(timezone.utc),
        max_age_seconds=max_age_seconds,
    )
    identity = database.stat()
    identity_before = (identity.st_dev, identity.st_ino, identity.st_size, identity.st_mtime_ns)
    connection = sqlite3.connect(
        f"file:{quote(str(database))}?mode=rw", uri=True, timeout=30, isolation_level=None,
    )
    try:
        journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if journal_mode != "wal":
            raise ValueError("database journal mode is not WAL")
        connection.execute("BEGIN IMMEDIATE")
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"orders", "order_intents", "fill_reconciliation"} <= tables:
            raise ValueError("database is missing required reconciliation tables")
        triggers = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='fill_reconciliation'"
        ).fetchall()
        if triggers:
            raise ValueError("fill_reconciliation has unexpected triggers")
        reconciliation_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(fill_reconciliation)")
        }
        if not set(_COLUMNS) <= reconciliation_columns:
            raise ValueError("fill_reconciliation schema is missing required columns")
        if connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] != 0:
            raise ValueError("fill_reconciliation is no longer empty; refusing to overwrite")
        if connection.execute(
            "SELECT COUNT(*) FROM order_intents WHERE mode='live'"
        ).fetchone()[0] != 0:
            raise ValueError("live order intents changed after the audit")

        order_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(orders)")
        }
        required = {"id", "client_order_id", "mode", "symbol", "side", "qty"}
        if not required <= order_columns:
            raise ValueError("orders schema is missing required columns")
        qty_expression = "COALESCE(filled_qty, qty)" if "filled_qty" in order_columns else "qty"
        current_orders = connection.execute(
            f"SELECT id, client_order_id, symbol, side, {qty_expression} AS local_qty "
            "FROM orders WHERE mode='live' ORDER BY id"
        ).fetchall()
        if len(current_orders) != expected_orders:
            raise ValueError("live order row count changed after the audit")
        current_by_coid: dict[str, sqlite3.Row | tuple] = {}
        for order in current_orders:
            coid = order[1]
            if not isinstance(coid, str) or not coid or coid in current_by_coid:
                raise ValueError("current live orders contain missing or duplicate client order IDs")
            current_by_coid[coid] = order
        if set(current_by_coid) != {row["client_order_id"] for row in rows}:
            raise ValueError("current live order IDs differ from the audited set")
        for evidence in rows:
            current = current_by_coid[evidence["client_order_id"]]
            if (
                str(current[0]) != str(evidence["local_order_ids"][0])
                or str(current[2]).upper() != evidence["symbol"]
                or str(current[3]).upper() != evidence["side"]
                or _decimal(current[4], "current local order quantity")
                != Decimal(evidence["local_qty"])
            ):
                raise ValueError("a local order changed after the audit")

        if database.stat().st_dev != identity_before[0] or (
            database.stat().st_ino, database.stat().st_size, database.stat().st_mtime_ns
        ) != identity_before[1:]:
            raise ValueError("database identity changed before backfill")

        values = [tuple(row[column] for column in _COLUMNS) for row in rows]
        placeholders = ",".join("?" for _ in _COLUMNS)
        connection.executemany(
            f"INSERT INTO fill_reconciliation({','.join(_COLUMNS)}) VALUES({placeholders})",
            values,
        )
        if connection.total_changes != expected_orders:
            raise ValueError("unexpected additional database changes during backfill")
        persisted = connection.execute(
            "SELECT COUNT(*) FROM fill_reconciliation WHERE mode='live' "
            "AND stage='FILLED_VERIFIED' AND discrepancy IS NULL"
        ).fetchone()[0]
        if persisted != expected_orders:
            raise ValueError("post-insert reconciliation verification failed")
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()
    return len(rows), report_hash


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--expected-orders", type=int, required=True)
    parser.add_argument("--max-age-seconds", type=int, default=900)
    parser.add_argument("--apply", action="store_true", required=True,
                        help="required acknowledgement that this command writes the evidence table")
    parser.add_argument("--confirm-service-stopped", action="store_true", required=True)
    parser.add_argument("--confirm-live-buys-disabled", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        inserted, report_hash = persist_verified_order_evidence(
            args.database, args.report, args.expected_orders,
            max_age_seconds=args.max_age_seconds,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Evidence backfill refused: {exc}", file=sys.stderr)
        return 2
    print(f"persisted={inserted} stage=FILLED_VERIFIED discrepancies=0 report_sha256={report_hash}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
