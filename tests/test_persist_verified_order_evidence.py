from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from scripts.persist_verified_order_evidence import main, persist_verified_order_evidence


def _database(path):
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                client_order_id TEXT,
                mode TEXT,
                symbol TEXT,
                side TEXT,
                qty REAL,
                filled_qty REAL
            );
            CREATE TABLE order_intents (
                client_order_id TEXT PRIMARY KEY,
                mode TEXT
            );
            CREATE TABLE fill_reconciliation (
                client_order_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT,
                exchange_order_id TEXT,
                exchange_status TEXT,
                stage TEXT NOT NULL,
                executed_qty TEXT,
                trade_qty TEXT,
                trade_quote_qty TEXT,
                trade_count INTEGER NOT NULL DEFAULT 0,
                commission TEXT,
                local_qty TEXT,
                discrepancy TEXT,
                checked_at TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO orders VALUES (1, 'ctm-one', 'live', 'BTCUSDT', 'BUY', 1, 1);
            INSERT INTO kv VALUES ('untouched', 'value');
            """
        )
        connection.commit()
    finally:
        connection.close()


def _report(database, path, *, stage="FILLED_VERIFIED", discrepancy=None):
    checked_at = datetime.now(timezone.utc).isoformat()
    report = {
        "database": str(database.resolve()),
        "snapshot_type": "descriptor-pinned read-only SQLite snapshot",
        "started_at": checked_at,
        "completed_at": checked_at,
        "live_order_rows": 1,
        "live_order_intents": 0,
        "unique_order_keys": 1,
        "accounted_results": 1,
        "stages": {stage: 1},
        "discrepancy_count": int(discrepancy is not None),
        "orders": [{
            "client_order_id": "ctm-one",
            "source": "orders",
            "symbol": "BTCUSDT",
            "side": "BUY",
            "local_order_ids": [1],
            "local_order_count": 1,
            "local_statuses": [None],
            "local_qty": "1",
            "exchange_order_id": "501",
            "exchange_status": "FILLED",
            "executed_qty": "1",
            "exchange_quote_qty": "100",
            "trade_qty": "1",
            "trade_quote_qty": "100",
            "trade_count": 1,
            "commission": {"USDT": "0.01"},
            "stage": stage,
            "discrepancy": discrepancy,
            "exchange_order_time": 1000,
            "exchange_update_time": 1001,
            "exchange_trades": [{
                "trade_id": "7001",
                "order_id": "501",
                "time": 1000,
                "qty": "1",
                "price": "100",
                "quote_qty": "100",
                "commission": "0.01",
                "commission_asset": "USDT",
            }],
            "prior_reconciliation": None,
        }],
    }
    path.write_text(json.dumps(report), encoding="utf-8")
    path.chmod(0o600)
    return checked_at


def test_persists_only_verified_evidence_rows(tmp_path):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    checked_at = _report(database, report_path)
    now = datetime.fromisoformat(checked_at)

    inserted, report_hash = persist_verified_order_evidence(
        database, report_path, 1, now=now,
    )

    assert inserted == 1
    assert len(report_hash) == 64
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT mode, symbol, side, stage, executed_qty, trade_qty, trade_quote_qty, "
            "trade_count, discrepancy, checked_at, detail FROM fill_reconciliation"
        ).fetchone()
        assert row[:9] == (
            "live", "BTCUSDT", "BUY", "FILLED_VERIFIED", "1", "1", "100", 1, None,
        )
        assert row[9] == checked_at
        detail = json.loads(row[10])
        assert detail["audit_report_sha256"] == report_hash
        assert detail["source"] == "read_only_binance_us_order_evidence_audit"
        assert detail["exchange_trades"][0]["trade_id"] == "7001"
        assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM order_intents").fetchone()[0] == 0
        assert connection.execute("SELECT value FROM kv WHERE key='untouched'").fetchone()[0] == "value"


def test_refuses_unverified_report_without_writing(tmp_path):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    _report(database, report_path, stage="UNVERIFIED", discrepancy="order_lookup_failed")

    with pytest.raises(ValueError, match="audit report counts"):
        persist_verified_order_evidence(database, report_path, 1)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] == 0


def test_refuses_stale_report_without_writing(tmp_path):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    checked_at = _report(database, report_path)

    with pytest.raises(ValueError, match="stale"):
        persist_verified_order_evidence(
            database, report_path, 1,
            now=datetime.fromisoformat(checked_at) + timedelta(seconds=901),
        )

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("live_order_rows", True),
        ("unique_order_keys", True),
        ("live_order_intents", False),
        ("stages", {"FILLED_VERIFIED": True}),
    ],
)
def test_refuses_boolean_report_count_fields(tmp_path, field, value):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    _report(database, report_path)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report[field] = value
    report_path.write_text(json.dumps(report), encoding="utf-8")
    report_path.chmod(0o600)

    with pytest.raises(ValueError, match="audit report|FILLED_VERIFIED"):
        persist_verified_order_evidence(database, report_path, 1)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] == 0


def test_refuses_trade_details_that_do_not_match_report_totals(tmp_path):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    _report(database, report_path)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["orders"][0]["exchange_trades"][0]["qty"] = "2"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    report_path.chmod(0o600)

    with pytest.raises(ValueError, match="individual exchange trades"):
        persist_verified_order_evidence(database, report_path, 1)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] == 0


def test_refuses_non_string_exchange_trade_order_id(tmp_path):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    _report(database, report_path)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["orders"][0]["exchange_trades"][0]["order_id"] = 501
    report_path.write_text(json.dumps(report), encoding="utf-8")
    report_path.chmod(0o600)

    with pytest.raises(ValueError, match="different exchange order"):
        persist_verified_order_evidence(database, report_path, 1)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] == 0


def test_refuses_if_live_order_changed_after_audit(tmp_path):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    _report(database, report_path)
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE orders SET filled_qty=2 WHERE id=1")

    with pytest.raises(ValueError, match="order changed"):
        persist_verified_order_evidence(database, report_path, 1)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fill_reconciliation").fetchone()[0] == 0


def test_refuses_existing_reconciliation_rows_without_overwriting(tmp_path):
    database = tmp_path / "trading.db"
    report_path = tmp_path / "audit.json"
    _database(database)
    _report(database, report_path)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO fill_reconciliation (client_order_id, mode, symbol, stage, checked_at) "
            "VALUES ('ctm-one', 'live', 'BTCUSDT', 'UNVERIFIED', 'earlier')"
        )

    with pytest.raises(ValueError, match="no longer empty"):
        persist_verified_order_evidence(database, report_path, 1)

    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT stage FROM fill_reconciliation WHERE client_order_id='ctm-one'"
        ).fetchone()[0] == "UNVERIFIED"


def test_cli_requires_explicit_write_confirmations(tmp_path):
    with pytest.raises(SystemExit):
        main([
            "--database", str(tmp_path / "trading.db"),
            "--report", str(tmp_path / "audit.json"),
            "--expected-orders", "1",
        ])
