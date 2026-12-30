from __future__ import annotations

import sqlite3

import pytest

from scripts.audit_live_order_evidence import audit_live_orders


class Exchange:
    async def get_order_by_client_id(self, symbol, client_order_id):
        return "found", {
            "symbol": symbol,
            "clientOrderId": client_order_id,
            "side": "BUY",
            "orderId": 501,
            "status": "FILLED",
            "executedQty": "1",
            "origQty": "1",
            "cummulativeQuoteQty": "10",
        }

    async def my_trades(self, symbol, order_id):
        return [{
            "orderId": order_id,
            "id": 7001,
            "time": 1000,
            "qty": "1",
            "price": "10",
            "quoteQty": "10",
            "commission": "0.01",
            "commissionAsset": "USDT",
        }]


@pytest.mark.asyncio
async def test_read_only_audit_accounts_for_filled_and_unkeyed_orders(tmp_path):
    database = tmp_path / "trading.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY, ts TEXT, mode TEXT, symbol TEXT, side TEXT,
                qty REAL, price REAL, fee REAL, client_order_id TEXT, status TEXT, filled_qty REAL
            );
            CREATE TABLE order_intents (
                client_order_id TEXT PRIMARY KEY, mode TEXT, symbol TEXT, side TEXT,
                status TEXT, updated_at TEXT
            );
            CREATE TABLE fill_reconciliation (
                client_order_id TEXT, mode TEXT, stage TEXT, discrepancy TEXT, checked_at TEXT
            );
            INSERT INTO orders VALUES
                (1, '2026-01-01T00:00:00+00:00', 'live', 'BTCUSDT', 'BUY', 1, 10, 0,
                 'ctm-one', 'FILLED', 1),
                (2, '2026-01-02T00:00:00+00:00', 'live', 'SOLUSDT', 'SELL', 1, 10, 0,
                 NULL, 'FILLED', 1);
            """
        )

    report = await audit_live_orders(database, Exchange())

    assert report["live_order_rows"] == 2
    assert report["accounted_results"] == 2
    assert report["stages"] == {"FILLED_VERIFIED": 1, "UNVERIFIED": 1}
    assert report["discrepancy_count"] == 1
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] == 0
    assert not (tmp_path / "trading.db-wal").exists()
    assert not (tmp_path / "trading.db-shm").exists()
