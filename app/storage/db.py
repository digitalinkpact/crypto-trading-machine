"""SQLite persistence — orders, positions, closed trades, agent stats.

All writes go through `Storage` so they're easy to mock and observe. The DB
file lives under `data/trading.db` next to the OHLCV cache.
"""
from __future__ import annotations

import json
import math
import os
import pickle
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from app.config import get_settings, running_under_pytest
from app.trading.win_rate import is_bookkeeping_exit
from app.trading.execution_context import current_execution
from app.logging_setup import get_logger

log = get_logger(__name__)

LIVE_BUY_RECONCILIATION_LOCK = "live_buy_reconciliation"
MANAGED_POSITION_LOCK_PREFIX = "managed_position:"


def managed_position_lock_name(symbol: str, mode: str = "live") -> str:
    return f"{MANAGED_POSITION_LOCK_PREFIX}{mode.lower()}:{symbol.upper()}"


def _pid_owner(owner: str | None) -> bool:
    return bool(owner and owner.split("-", 1)[0].isdigit())


def _fail_closed_lock(name: str) -> bool:
    return (
        name in {LIVE_BUY_RECONCILIATION_LOCK, "autopilot_tick"}
        or name.startswith(MANAGED_POSITION_LOCK_PREFIX)
    )


def _non_expiring_live_owner_lock(name: str, owner: str | None) -> bool:
    return (
        name == LIVE_BUY_RECONCILIATION_LOCK
        or name.startswith(MANAGED_POSITION_LOCK_PREFIX)
        or (name == "autopilot_tick" and _pid_owner(owner))
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tick_runs (
    tick_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    mode TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tick_runs_started ON tick_runs(started_at);
CREATE INDEX IF NOT EXISTS ix_tick_runs_mode_started ON tick_runs(mode, started_at DESC);
CREATE INDEX IF NOT EXISTS ix_tick_runs_status ON tick_runs(status);

CREATE TABLE IF NOT EXISTS order_intents (
    client_order_id TEXT PRIMARY KEY,
    tick_id TEXT,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty TEXT NOT NULL,
    status TEXT NOT NULL,
    recorded INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    response TEXT NOT NULL
);

-- Independent exchange verification of live orders (app/trading/fill_reconcile.py).
-- One row per client order id, upserted on every check; never touches orders.
CREATE TABLE IF NOT EXISTS reconciliation_states (
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    position_qty TEXT,
    exchange_qty TEXT,
    entry_ts TEXT,
    snapshot TEXT,
    evidence TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (mode, symbol)
);
CREATE TABLE IF NOT EXISTS fill_reconciliation (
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

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    price REAL NOT NULL,
    fee REAL NOT NULL DEFAULT 0,
    client_order_id TEXT,
    agents TEXT
);
CREATE INDEX IF NOT EXISTS ix_orders_ts ON orders(ts);
CREATE INDEX IF NOT EXISTS ix_orders_mode_id ON orders(mode, id DESC);

CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT NOT NULL,
    mode TEXT NOT NULL,
    qty REAL NOT NULL,
    entry_price REAL NOT NULL,
    entry_ts TEXT NOT NULL,
    agents TEXT NOT NULL,
    PRIMARY KEY (symbol, mode)
);

CREATE TABLE IF NOT EXISTS closed_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    qty REAL NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    pnl REAL NOT NULL,
    pnl_pct REAL NOT NULL,
    entry_ts TEXT NOT NULL,
    exit_ts TEXT NOT NULL,
    agents TEXT NOT NULL,
    exit_reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_closed_trades_exit ON closed_trades(exit_ts);
CREATE INDEX IF NOT EXISTS ix_closed_trades_mode_id ON closed_trades(mode, id DESC);

CREATE TABLE IF NOT EXISTS agent_stats (
    agent TEXT PRIMARY KEY,
    wins INTEGER NOT NULL DEFAULT 0,
    losses INTEGER NOT NULL DEFAULT 0,
    total_pnl REAL NOT NULL DEFAULT 0,
    last_updated TEXT
);

CREATE TABLE IF NOT EXISTS ml_signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    action TEXT NOT NULL,
    confidence REAL NOT NULL,
    entry_price REAL NOT NULL,
    atr_pct REAL,
    rsi_14 REAL,
    ema_gap_pct REAL,
    agent_count INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolved_ts TEXT,
    horizon_minutes INTEGER,
    outcome_return_pct REAL,
    outcome_win INTEGER
);
CREATE INDEX IF NOT EXISTS ix_ml_signal_events_pending ON ml_signal_events(resolved, ts);

CREATE TABLE IF NOT EXISTS ml_models (
    name TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    trained_at TEXT NOT NULL,
    algorithm TEXT NOT NULL,
    metrics TEXT NOT NULL,
    payload BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_balances (
    asset TEXT PRIMARY KEY,
    qty REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    total_usdt REAL NOT NULL,
    cash_usdt REAL NOT NULL,
    invested_usdt REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_equity_ts ON equity_snapshots(ts);

-- ── Auth: single-owner login, sessions, tokens, audit log ───────────
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    email_verified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_login_at TEXT,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    purpose TEXT NOT NULL,            -- 'verify' | 'reset'
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_auth_tokens_user ON auth_tokens(user_id, purpose);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS ix_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    user_id INTEGER,
    ip TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit_log(ts);

CREATE TABLE IF NOT EXISTS trade_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    signal TEXT NOT NULL,
    confidence REAL,
    risk_passed INTEGER,
    position_exists INTEGER,
    available_balance REAL,
    min_notional_passed INTEGER,
    execution_attempted INTEGER,
    binance_response TEXT,
    exception TEXT,
    final_outcome TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_trade_audit_ts ON trade_audit(ts);
CREATE INDEX IF NOT EXISTS ix_trade_audit_symbol_ts ON trade_audit(symbol, ts);

CREATE TABLE IF NOT EXISTS tick_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    action TEXT NOT NULL,
    score INTEGER NOT NULL,
    executed INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL,
    indicators TEXT NOT NULL,
    filters TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tick_audit_ts ON tick_audit(ts);
CREATE INDEX IF NOT EXISTS ix_tick_audit_symbol_ts ON tick_audit(symbol, ts);

CREATE TABLE IF NOT EXISTS component_heartbeats (
    component TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    healthy INTEGER NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_component_heartbeats_ts ON component_heartbeats(ts);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# SQL twin of app.trading.win_rate.is_bookkeeping_exit — phantom/stale rows
# closed at the entry price are not trades and never count toward win rate.
_BOOKKEEPING_EXIT_SQL = "(COALESCE(exit_reason, '') = 'reconcile_stale' OR COALESCE(exit_reason, '') LIKE '%\\_stale\\_dust' ESCAPE '\\')"


def _record_position_outcome(
    c: Any, *, symbol: str, mode: str, entry_ts: str, agents: list, now: str,
) -> None:
    """Credit agent_stats ONCE per fully-closed position, on its summed net pnl.

    Counting every partial TP1/TP2/trailing leg as its own win (while a loser
    is a single row) inflated agent win rates, which feed adaptive weights.
    """
    row = c.execute(
        "SELECT COALESCE(SUM(pnl), 0) AS pnl FROM closed_trades "
        "WHERE symbol=? AND mode=? AND entry_ts=? AND NOT " + _BOOKKEEPING_EXIT_SQL,
        (symbol, mode, entry_ts),
    ).fetchone()
    pnl = float(row["pnl"]) if row else 0.0
    won = pnl > 0
    for agent in agents:
        c.execute(
            "INSERT INTO agent_stats(agent,wins,losses,total_pnl,last_updated) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(agent) DO UPDATE SET "
            "wins=wins+excluded.wins, losses=losses+excluded.losses, "
            "total_pnl=total_pnl+excluded.total_pnl, last_updated=excluded.last_updated",
            (agent, 1 if won else 0, 0 if won else 1, pnl, now),
        )


def _holding_hours(entry_ts: str, exit_ts: str) -> Optional[float]:
    try:
        start = datetime.fromisoformat(str(entry_ts))
        end = datetime.fromisoformat(str(exit_ts))
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        return (end - start).total_seconds() / 3600.0
    except (TypeError, ValueError):
        return None


def _f(x: Any) -> float:
    if isinstance(x, Decimal):
        return float(x)
    return float(x)


def _owner_is_alive(owner: str | None) -> bool:
    """Best-effort process liveness check for lock owners.

    The lock owner is stored as ``<pid>-<random>`` in the autopilot/risk-loop
    mutexes. If the process has died, the stale row should be treated as free so
    a restarted app can recover immediately rather than waiting for the lease
    TTL to expire.
    """
    if not owner:
        return False
    prefix = owner.split("-", 1)[0]
    if not prefix.isdigit():
        # Non-pid owners (e.g. a UUID-ish string or explicit manual owner) are
        # treated as alive by default so we don't incorrectly steal a lock from
        # a legitimate, non-PID-based owner.
        return True
    try:
        os.kill(int(prefix), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class _ClosingConnection(sqlite3.Connection):
    """SQLite connection whose context manager also closes the connection."""

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


class Storage:
    """Thread-safe SQLite helper. Synchronous; call from async via to_thread."""

    def __init__(self, path: Optional[Path] = None) -> None:
        settings = get_settings()
        self._path = path or settings.trading_database_path
        if running_under_pytest():
            temp_root = Path(tempfile.gettempdir()).resolve()
            resolved = self._path.resolve()
            # A checkout can itself live under the temp dir; its data/ is never a test DB.
            repo_root = Path(__file__).resolve().parents[2]
            if not resolved.is_relative_to(temp_root) or resolved.is_relative_to(repo_root):
                raise RuntimeError(
                    f"Refusing to open non-temporary database {self._path} under pytest"
                )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._transaction = threading.local()
        self._wal_initialized = False
        self._init()

    @contextmanager
    def _conn(self):
        shared = getattr(self._transaction, "connection", None)
        if shared is not None:
            yield shared
            return
        with self._new_connection() as connection:
            yield connection

    @contextmanager
    def transaction(self):
        """Group synchronous storage operations into one atomic transaction."""
        with self._lock:
            if getattr(self._transaction, "connection", None) is not None:
                yield
                return
            with self._conn() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._transaction.connection = connection
                try:
                    yield
                finally:
                    self._transaction.connection = None

    def _new_connection(self) -> sqlite3.Connection:
        c = sqlite3.connect(
            self._path,
            isolation_level="",
            factory=_ClosingConnection,
        )
        c.row_factory = sqlite3.Row
        if not self._wal_initialized:
            c.execute("PRAGMA journal_mode=WAL;")
            self._wal_initialized = True
        c.execute("PRAGMA foreign_keys=ON;")
        return c

    @contextmanager
    def keep_wal_available(self) -> Iterator[None]:
        """Keep WAL sidecars available for online readers without holding a transaction."""
        with self._new_connection() as connection:
            connection.execute("PRAGMA schema_version").fetchone()
            yield

    def _init(self) -> None:
        with self._lock, self._conn() as c:
            if c.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise RuntimeError("Database schema is newer than this application; rollback requires review")
            c.executescript(_SCHEMA)
            c.execute("BEGIN IMMEDIATE")
            # Historical schema keyed positions by symbol only, which let paper
            # and live rows collide and made live sell eligibility depend on
            # whichever mode wrote last. Migrate in place to mode-scoped rows.
            cols = c.execute("PRAGMA table_info(positions)").fetchall()
            pk_cols = [r["name"] for r in cols if int(r["pk"] or 0) > 0]
            if pk_cols == ["symbol"]:
                c.execute("ALTER TABLE positions RENAME TO positions_old")
                c.execute(
                    "CREATE TABLE positions ("
                    "symbol TEXT NOT NULL,"
                    "mode TEXT NOT NULL,"
                    "qty REAL NOT NULL,"
                    "entry_price REAL NOT NULL,"
                    "entry_ts TEXT NOT NULL,"
                    "agents TEXT NOT NULL,"
                    "PRIMARY KEY (symbol, mode)"
                    ")"
                )
                c.execute(
                    "INSERT INTO positions(symbol, mode, qty, entry_price, entry_ts, agents) "
                    "SELECT symbol, mode, qty, entry_price, entry_ts, agents FROM positions_old"
                )
                c.execute("DROP TABLE positions_old")
            # Older DBs pre-date the exit_reason column — add it in place so
            # every executed_sell/risk exit can record WHY the position closed
            # (stop_loss/take_profit/trailing_stop/max_hold/signal/reconcile_stale).
            ct_cols = [r["name"] for r in c.execute("PRAGMA table_info(closed_trades)").fetchall()]
            if "exit_reason" not in ct_cols:
                c.execute("ALTER TABLE closed_trades ADD COLUMN exit_reason TEXT")
            # Forensic metrics (MUST_FIX audit, 2026-08-25): were we entering
            # bad trades, or entering good trades and exiting them badly? MFE/
            # MAE/holding-duration/entry-context answer that; add in place.
            for col, decl in (
                ("mfe_pct", "REAL"), ("mae_pct", "REAL"), ("holding_hours", "REAL"),
                ("entry_confidence", "REAL"), ("entry_strategy", "TEXT"),
                ("entry_btc_regime", "INTEGER"),
            ):
                if col not in ct_cols:
                    c.execute(f"ALTER TABLE closed_trades ADD COLUMN {col} {decl}")
            # Fee-accuracy audit (2026-08-25): the modeled taker fee had been
            # 0.40% vs the account's REAL 0.02% for the entire trading history
            # — a 20x overstatement of costs. `pnl`/`pnl_pct` are NEVER
            # rewritten for existing rows (preserve the historical record
            # exactly as recorded); these new columns hold the breakdown for
            # NEW rows going forward (gross_pnl before fees, the fee actually
            # charged, and whether it came from the exchange's real per-fill
            # commission or a modeled estimate) plus a `_corrected` pair that
            # scripts/backfill_corrected_pnl.py populates for OLD rows using
            # the corrected fee assumption — a separate, additive field, never
            # a destructive rewrite of `pnl`.
            for col, decl in (
                ("gross_pnl", "REAL"), ("fee_amount", "REAL"), ("fee_source", "TEXT"),
                ("pnl_corrected", "REAL"), ("pnl_pct_corrected", "REAL"),
            ):
                if col not in ct_cols:
                    c.execute(f"ALTER TABLE closed_trades ADD COLUMN {col} {decl}")
            pos_cols = [r["name"] for r in c.execute("PRAGMA table_info(positions)").fetchall()]
            for col, decl in (
                ("entry_confidence", "REAL"), ("entry_strategy", "TEXT"),
                ("entry_btc_regime", "INTEGER"), ("entry_fee_usdt", "REAL"),
            ):
                if col not in pos_cols:
                    c.execute(f"ALTER TABLE positions ADD COLUMN {col} {decl}")
            tick_cols = {row["name"] for row in c.execute("PRAGMA table_info(tick_audit)")}
            if "tick_id" not in tick_cols:
                c.execute("ALTER TABLE tick_audit ADD COLUMN tick_id TEXT")
            order_cols = {row["name"] for row in c.execute("PRAGMA table_info(orders)")}
            for name, declaration in (("status", "TEXT"), ("filled_qty", "REAL"), ("tick_id", "TEXT")):
                if name not in order_cols:
                    c.execute(f"ALTER TABLE orders ADD COLUMN {name} {declaration}")
            c.execute("PRAGMA user_version=1")

    def record_tick_run(self, result: dict) -> None:
        with self._lock, self._conn() as connection:
            connection.execute(
                "INSERT INTO tick_runs(tick_id,started_at,completed_at,mode,source,status,payload) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(tick_id) DO UPDATE SET "
                "completed_at=excluded.completed_at,status=excluded.status,payload=excluded.payload",
                (result["tick_id"], result["started_at"], result.get("completed_at"),
                 result["mode"], result["source"], result["status"], json.dumps(result, default=str)),
            )

    def tick_summary(
        self,
        mode: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
    ) -> dict:
        """Authoritative tick count summary; tick_audit symbol rows are excluded."""
        allowed = {"EXECUTED", "BLOCKED", "FAILED", "SKIPPED"}
        with self._lock, self._conn() as c:
            clauses = ["(? IS NULL OR mode=?)", "(? IS NULL OR started_at>=?)", "(? IS NULL OR started_at<=?)"]
            params = [mode, mode, since, since, until, until]
            rows = c.execute(
                "SELECT status, COUNT(*) AS n FROM tick_runs WHERE " + " AND ".join(clauses) + " GROUP BY status",
                tuple(params),
            ).fetchall()
            total_row = c.execute(
                "SELECT COUNT(*) AS n FROM tick_runs WHERE " + " AND ".join(clauses),
                tuple(params),
            ).fetchone()
        counts = {status: 0 for status in allowed}
        unknown = 0
        for row in rows:
            status = str(row["status"] or "UNKNOWN").upper()
            if status in allowed:
                counts[status] = int(row["n"])
            else:
                unknown += int(row["n"])
        total = int(total_row["n"] if total_row else 0)
        accounted = sum(counts.values()) + unknown
        return {
            "total": total,
            "executed": counts["EXECUTED"],
            "blocked": counts["BLOCKED"],
            "failed": counts["FAILED"],
            "skipped": counts["SKIPPED"],
            "unknown": unknown,
            "mode": mode,
            "since": since,
            "until": until,
            "accounted": accounted,
            "reconciles": accounted == total,
        }

    def recent_tick_runs(self, limit: int = 20, mode: Optional[str] = None) -> list[dict]:
        with self._lock, self._conn() as connection:
            rows = connection.execute(
                "SELECT payload FROM tick_runs WHERE (? IS NULL OR mode=?) ORDER BY started_at DESC LIMIT ?",
                (mode, mode, limit),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def recover_interrupted_ticks(self) -> None:
        with self._lock, self._conn() as connection:
            rows = connection.execute("SELECT payload FROM tick_runs WHERE status='RUNNING'").fetchall()
        for row in rows:
            result = json.loads(row["payload"])
            if result.get("pid") and _owner_is_alive(str(result["pid"])):
                continue
            result.update(status="FAILED", completed_at=_now(), reasons=["process_interrupted"])
            result.setdefault("errors", []).append({"stage": "restart", "type": "InterruptedRun"})
            self.record_tick_run(result)

    def migrate_risk_state(self, mode: str) -> None:
        with self.transaction(), self._conn() as connection:
            positions = connection.execute("SELECT symbol FROM positions WHERE mode=?", (mode,)).fetchall()
            for position in positions:
                for prefix in ("hwm", "lwm", "tp1", "tp2"):
                    connection.execute(
                        "INSERT OR IGNORE INTO kv(key,value) SELECT ?,value FROM kv WHERE key=?",
                        (f"{prefix}:{mode}:{position['symbol']}", f"{prefix}:{position['symbol']}"),
                    )

    def record_order_intent(self, payload: dict) -> None:
        with self._lock, self._conn() as connection:
            connection.execute(
                "INSERT INTO order_intents(client_order_id,tick_id,mode,symbol,side,qty,status,updated_at,response) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (payload["client_order_id"], payload.get("tick_id"), payload["mode"], payload["symbol"],
                 payload["side"], str(payload["qty"]), "SUBMITTING", _now(), "{}"),
            )

    def update_order_intent(self, client_order_id: str, status: str, response: dict, *, recorded: bool = False) -> None:
        with self._lock, self._conn() as connection:
            connection.execute(
                "UPDATE order_intents SET status=?,response=?,recorded=MAX(recorded,?),updated_at=? WHERE client_order_id=?",
                (status, json.dumps(response, default=str), int(recorded), _now(), client_order_id),
            )

    def pending_order_intents(self, mode: str) -> list[dict]:
        with self._lock, self._conn() as connection:
            rows = connection.execute(
                "SELECT * FROM order_intents WHERE mode=? AND (status IN ('SUBMITTING','UNKNOWN','NEW','PARTIALLY_FILLED') "
                "OR (status='FILLED' AND recorded=0))", (mode,),
            ).fetchall()
        return [dict(row) for row in rows]

    def unresolved_order_intents(self, mode: str) -> list[dict]:
        """Return any order lacking a terminal, discrepancy-free exchange check."""
        with self._lock, self._conn() as connection:
            rows = connection.execute(
                "SELECT i.client_order_id,i.symbol,i.side,i.status FROM order_intents i "
                "LEFT JOIN fill_reconciliation r ON r.client_order_id=i.client_order_id "
                "WHERE i.mode=? AND (i.status IN ('SUBMITTING','UNKNOWN','NEW','PARTIALLY_FILLED') "
                "OR (i.status='FILLED' AND i.recorded=0) OR r.client_order_id IS NULL "
                "OR r.discrepancy IS NOT NULL OR r.stage NOT IN "
                "('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED','CANCELED','EXPIRED',"
                "'EXCHANGE_REJECTED','NOT_ON_EXCHANGE')) "
                "ORDER BY COALESCE(r.checked_at,'') ASC,i.updated_at ASC",
                (mode,),
            ).fetchall()
            unverified_orders = connection.execute(
                "SELECT o.client_order_id,o.symbol,o.side,'UNVERIFIED_RECORDED_ORDER' AS status "
                "FROM orders o LEFT JOIN fill_reconciliation r ON r.client_order_id=o.client_order_id "
                "WHERE o.mode=? AND (o.client_order_id IS NULL OR o.client_order_id='' "
                "OR r.client_order_id IS NULL OR r.mode IS NOT o.mode OR r.symbol IS NOT o.symbol OR r.side IS NOT o.side "
                "OR r.discrepancy IS NOT NULL OR r.stage NOT IN "
                "('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED')) ORDER BY o.id",
                (mode,),
            ).fetchall()
        return [dict(row) for row in (*rows, *unverified_orders)]

    # ── KV (used for autopilot state) ────────────────────────────────
    def kv_set(self, key: str, value: Any) -> None:
        payload = json.dumps(value, default=str)
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, payload),
            )

    def kv_set_if_absent(self, key: str, value: Any) -> bool:
        """Atomically insert `key` only if no row exists. Returns True if inserted.

        Existing rows — including unparseable ones — are never overwritten.
        """
        payload = json.dumps(value, default=str)
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO kv(key,value) VALUES(?,?)",
                (key, payload),
            )
            return cur.rowcount == 1

    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return default

    # ── Component heartbeats ───────────────────────────────────────
    def record_component_heartbeat(
        self,
        *,
        component: str,
        healthy: bool,
        detail: Optional[dict[str, Any]] = None,
    ) -> None:
        payload = json.dumps(detail or {}, default=str)
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO component_heartbeats(component, ts, healthy, detail) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(component) DO UPDATE SET "
                "ts=excluded.ts, healthy=excluded.healthy, detail=excluded.detail",
                (component, _now(), 1 if healthy else 0, payload),
            )

    def get_component_heartbeats(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT component, ts, healthy, detail "
                "FROM component_heartbeats ORDER BY component ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            detail: dict[str, Any] = {}
            try:
                detail = json.loads(row["detail"] or "{}")
            except json.JSONDecodeError:
                detail = {}
            out.append(
                {
                    "component": row["component"],
                    "ts": row["ts"],
                    "healthy": bool(row["healthy"]),
                    "detail": detail,
                }
            )
        return out

    # ── Cross-process mutex (kv-backed) ──────────────────────────────
    def try_acquire_lock(self, name: str, ttl_seconds: float, owner: str) -> bool:
        """Best-effort cross-process mutex stored in the kv table.

        Returns ``True`` if the lock was acquired (or a previous holder's lease
        expired), ``False`` if another owner currently holds it. The ``BEGIN
        IMMEDIATE`` transaction makes acquisition atomic across processes so two
        app instances sharing this DB cannot both run a guarded section (e.g. an
        autopilot tick) at the same time. ``ttl_seconds`` is a crash safety net;
        callers should still release explicitly in a ``finally`` block.
        Reconciliation/live-BUY, managed-position, and PID-owned autopilot-tick
        locks are stricter: a live owner keeps them past lease expiry, and
        malformed lock state fails closed.
        """
        import time

        key = f"lock:{name}"
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
                if row:
                    try:
                        data = json.loads(row["value"])
                        existing_owner = data.get("owner")
                        lease_expires = float(data.get("expires", 0))
                        fail_closed = _fail_closed_lock(name)
                        if fail_closed and (
                            not isinstance(existing_owner, str)
                            or not existing_owner
                            or not math.isfinite(lease_expires)
                        ):
                            c.execute("COMMIT")
                            return False
                        if name.startswith(MANAGED_POSITION_LOCK_PREFIX):
                            if data.get("quarantined") is True:
                                c.execute("COMMIT")
                                return False
                            if data.get("quarantined", False) is not False:
                                c.execute("COMMIT")
                                return False
                            if not _owner_is_alive(existing_owner):
                                data.update(
                                    quarantined=True,
                                    quarantine_reason="guard owner died before release",
                                    quarantined_at=_now(),
                                )
                                c.execute(
                                    "UPDATE kv SET value=? WHERE key=?",
                                    (json.dumps(data), key),
                                )
                                c.execute("COMMIT")
                                return False
                        if _owner_is_alive(existing_owner) and (
                            lease_expires > now
                            or _non_expiring_live_owner_lock(name, existing_owner)
                        ):
                            c.execute("COMMIT")
                            return False
                    except (AttributeError, json.JSONDecodeError, ValueError, TypeError):
                        if _fail_closed_lock(name):
                            c.execute("COMMIT")
                            return False
                        pass  # corrupt lock row — treat as free
                record = {"owner": owner, "expires": now + ttl_seconds}
                if name.startswith(MANAGED_POSITION_LOCK_PREFIX):
                    record.update(created_at=_now(), quarantined=False)
                payload = json.dumps(record)
                c.execute(
                    "INSERT INTO kv(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, payload),
                )
                c.execute("COMMIT")
                return True
            except Exception as e:
                logger = log
                logger.exception(f"Trade execution failure: {e}")
                c.execute("ROLLBACK")
                raise

    def release_lock(self, name: str, owner: str) -> None:
        """Release a lock previously acquired by ``owner`` (no-op otherwise)."""
        key = f"lock:{name}"
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if not row:
                return
            try:
                data = json.loads(row["value"])
                if (
                    not isinstance(data, dict)
                    or data.get("owner") != owner
                    or (
                        name.startswith(MANAGED_POSITION_LOCK_PREFIX)
                        and data.get("quarantined", False) is not False
                    )
                ):
                    return  # held by someone else or ownership cannot be verified
            except (json.JSONDecodeError, TypeError):
                return  # corrupted lock state is never cleared speculatively
            c.execute("DELETE FROM kv WHERE key=?", (key,))

    def quarantine_managed_position(
        self, name: str, owner: str, *, reason: str, client_order_id: str | None = None
    ) -> None:
        if not name.startswith(MANAGED_POSITION_LOCK_PREFIX) or not reason:
            raise ValueError("invalid managed-position quarantine")
        key = f"lock:{name}"
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if not row:
                raise RuntimeError("managed-position lock is missing")
            data = json.loads(row["value"])
            if not isinstance(data, dict) or data.get("owner") != owner:
                raise RuntimeError("managed-position lock ownership is unknown")
            data.update(quarantined=True, quarantine_reason=reason, quarantined_at=_now())
            if client_order_id:
                data["client_order_id"] = client_order_id
            c.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(data), key))

    def note_managed_position_operation(
        self, name: str, owner: str, *, operation: str, client_order_id: str | None
    ) -> None:
        key = f"lock:{name}"
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if not row:
                raise RuntimeError("managed-position lock is missing")
            data = json.loads(row["value"])
            if (
                not isinstance(data, dict)
                or data.get("owner") != owner
                or data.get("quarantined") is not False
            ):
                raise RuntimeError("managed-position lock is quarantined or invalid")
            data.update(operation=operation, operation_started_at=_now())
            if client_order_id:
                data["client_order_id"] = client_order_id
            c.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(data), key))

    def managed_position_recovery_snapshot(self, symbol: str) -> dict:
        symbol = symbol.upper()
        key = f"lock:{managed_position_lock_name(symbol)}"
        with self._lock, self._conn() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if not row:
                raise RuntimeError("position quarantine is missing")
            guard = json.loads(row["value"])
            position = c.execute(
                "SELECT * FROM positions WHERE mode='live' AND symbol=?", (symbol,)
            ).fetchone()
            intents = c.execute(
                "SELECT * FROM order_intents WHERE mode='live' AND symbol=? ORDER BY client_order_id",
                (symbol,),
            ).fetchall()
            return {
                "guard": guard,
                "local_position": dict(position) if position else None,
                "local_intents": [dict(intent) for intent in intents],
            }

    def recover_managed_position(self, symbol: str, evidence: dict) -> str:
        """Release a quarantined guard only after explicit, recorded operator review."""
        symbol = symbol.upper()
        if not symbol.endswith("USDT") or not isinstance(evidence, dict):
            raise ValueError("invalid symbol or evidence")
        for key in ("reviewed_by", "verified_at", "verification_notes"):
            if not isinstance(evidence.get(key), str) or not evidence[key].strip():
                raise ValueError(f"missing recovery evidence: {key}")
        if evidence.get("independently_verified") is not True:
            raise ValueError("independent verification is required")
        try:
            verified_at = datetime.fromisoformat(evidence["verified_at"])
        except ValueError as exc:
            raise ValueError("invalid verification timestamp") from exc
        if verified_at.tzinfo is None or verified_at > datetime.now(timezone.utc):
            raise ValueError("verification timestamp must be timezone-aware and not in the future")
        if evidence.get("open_orders") != []:
            raise ValueError("open orders must be verified absent")
        history = evidence.get("order_history")
        fills = evidence.get("fills")
        balance = evidence.get("balance")
        if not isinstance(history, list) or not isinstance(fills, list) or not isinstance(balance, dict):
            raise ValueError("order history, fills and balance evidence are required")

        def quantity(value: Any) -> Decimal:
            try:
                result = Decimal(str(value))
                if not result.is_finite() or result < 0:
                    raise ValueError("invalid quantity")
                return result
            except (ArithmeticError, TypeError, ValueError) as exc:
                raise ValueError("invalid quantity") from exc

        if balance.get("asset") != symbol.removesuffix("USDT"):
            raise ValueError("balance asset does not match symbol")
        free = quantity(balance.get("free"))
        locked = quantity(balance.get("locked"))
        if locked != 0:
            raise ValueError("locked balance is not zero")
        fills_by_order: dict[str, Decimal] = {}
        for fill in fills:
            if (
                not isinstance(fill, dict) or fill.get("orderId") is None
                or fill.get("symbol") != symbol
            ):
                raise ValueError("invalid fill evidence")
            order_id = str(fill["orderId"])
            fills_by_order[order_id] = fills_by_order.get(order_id, Decimal("0")) + quantity(fill.get("qty"))
        history_ids = set()
        client_ids = set()
        for order in history:
            if (
                not isinstance(order, dict) or order.get("orderId") is None
                or order.get("symbol") != symbol
            ):
                raise ValueError("invalid order history evidence")
            order_id = str(order["orderId"])
            if order_id in history_ids or order.get("status") not in {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}:
                raise ValueError("order history contains duplicate or nonterminal orders")
            history_ids.add(order_id)
            client_ids.add(str(order.get("clientOrderId") or ""))
            if quantity(order.get("executedQty")) != fills_by_order.get(order_id, Decimal("0")):
                raise ValueError("order execution and fills do not match")
        if set(fills_by_order) - history_ids:
            raise ValueError("fill evidence contains unknown orders")

        key = f"lock:{managed_position_lock_name(symbol)}"
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if not row:
                raise RuntimeError("position quarantine is missing")
            guard = json.loads(row["value"])
            if not isinstance(guard, dict) or not isinstance(guard.get("owner"), str):
                raise RuntimeError("position quarantine is corrupt")
            try:
                valid_expiry = math.isfinite(float(guard["expires"]))
            except (KeyError, TypeError, ValueError):
                valid_expiry = False
            if not valid_expiry or type(guard.get("quarantined")) is not bool:
                raise RuntimeError("position quarantine state is corrupt")
            if guard["quarantined"] and (
                not isinstance(guard.get("quarantine_reason"), str)
                or not guard["quarantine_reason"].strip()
                or not isinstance(guard.get("quarantined_at"), str)
            ):
                raise RuntimeError("position quarantine state is corrupt")
            if evidence.get("guard") != guard:
                raise ValueError("quarantine evidence is stale")
            owner = guard["owner"].split("-", 1)[0]
            if not owner.isdigit():
                raise RuntimeError("position lock owner cannot be verified")
            try:
                os.kill(int(owner), 0)
            except ProcessLookupError:
                pass
            except OSError as exc:
                raise RuntimeError("position lock owner liveness is ambiguous") from exc
            else:
                raise RuntimeError("position lock owner is still alive")
            started = guard.get("operation_started_at") or guard.get("created_at")
            try:
                started_at = datetime.fromisoformat(started)
                if started_at.tzinfo is None or verified_at < started_at:
                    raise ValueError
                if guard.get("quarantined_at"):
                    quarantined_at = datetime.fromisoformat(guard["quarantined_at"])
                    if quarantined_at.tzinfo is None or verified_at < quarantined_at:
                        raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError("verification predates the operation or quarantine") from exc
            client_order_id = guard.get("client_order_id")
            if client_order_id and client_order_id not in client_ids:
                raise ValueError("associated client order ID is not in verified order history")
            position = c.execute(
                "SELECT * FROM positions WHERE mode='live' AND symbol=?", (symbol,)
            ).fetchone()
            position = dict(position) if position else None
            intents = [
                dict(item) for item in c.execute(
                    "SELECT * FROM order_intents WHERE mode='live' AND symbol=? ORDER BY client_order_id",
                    (symbol,),
                ).fetchall()
            ]
            if evidence.get("local_position") != position or evidence.get("local_intents") != intents:
                raise ValueError("local position or intent evidence is stale")
            if any(
                item["status"] not in {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
                or item["recorded"] not in {0, 1}
                or (item["status"] == "FILLED" and not item["recorded"])
                for item in intents
            ):
                raise ValueError("unresolved order intents remain")
            if free != quantity(position["qty"] if position else 0):
                raise ValueError("exchange balance and recorded position do not match")
            event_id = uuid.uuid4().hex
            if not guard["quarantined"]:
                guard.update(
                    quarantined=True,
                    quarantine_reason="guard owner died before release",
                    quarantined_at=_now(),
                )
            record = {"symbol": symbol, "guard": guard, "evidence": evidence, "recovered_at": _now()}
            c.execute(
                "INSERT INTO kv(key,value) VALUES(?,?)",
                (f"managed_position_recovery:{event_id}", json.dumps(record)),
            )
            c.execute("DELETE FROM kv WHERE key=?", (key,))
            return event_id

    # ── Orders ───────────────────────────────────────────────────────
    def order_by_client_id(self, mode: str, client_order_id: str) -> Optional[dict]:
        with self._lock, self._conn() as connection:
            row = connection.execute(
                "SELECT * FROM orders WHERE mode=? AND client_order_id=? ORDER BY id LIMIT 1",
                (mode, client_order_id),
            ).fetchone()
        return dict(row) if row else None

    def unverified_orders_for_reconciliation(
        self, mode: str, *, cutoff: str | None, limit: int,
    ) -> list[dict]:
        with self._lock, self._conn() as connection:
            rows = connection.execute(
                "SELECT o.client_order_id,o.mode,o.symbol,o.side,o.ts "
                "FROM orders o LEFT JOIN fill_reconciliation r ON r.client_order_id=o.client_order_id "
                "WHERE o.mode=? AND o.client_order_id IS NOT NULL AND o.client_order_id!='' "
                "AND (? IS NULL OR o.ts>=?) AND (r.client_order_id IS NULL "
                "OR r.mode IS NOT o.mode OR r.symbol IS NOT o.symbol OR r.side IS NOT o.side "
                "OR r.discrepancy IS NOT NULL OR r.stage NOT IN "
                "('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED')) "
                "GROUP BY o.client_order_id ORDER BY COALESCE(r.checked_at,''),MIN(o.id) LIMIT ?",
                (mode, cutoff, cutoff, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_fill_reconciliation(self, row: dict) -> None:
        cols = ("client_order_id", "mode", "symbol", "side", "exchange_order_id", "exchange_status",
                "stage", "executed_qty", "trade_qty", "trade_quote_qty", "trade_count", "commission",
                "local_qty", "discrepancy", "checked_at", "detail")
        values = [row.get(col) for col in cols]
        values[cols.index("checked_at")] = row.get("checked_at") or _now()
        values[cols.index("trade_count")] = int(row.get("trade_count") or 0)
        for name in ("commission", "detail"):
            idx = cols.index(name)
            if not isinstance(values[idx], str) and values[idx] is not None:
                values[idx] = json.dumps(values[idx], default=str)
        values[cols.index("detail")] = values[cols.index("detail")] or "{}"
        updates = ",".join(f"{col}=excluded.{col}" for col in cols[1:])
        with self._lock, self._conn() as connection:
            connection.execute(
                f"INSERT INTO fill_reconciliation({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
                f"ON CONFLICT(client_order_id) DO UPDATE SET {updates}",
                values,
            )

    def fill_reconciliation(self, client_order_id: str) -> Optional[dict]:
        with self._lock, self._conn() as connection:
            row = connection.execute(
                "SELECT * FROM fill_reconciliation WHERE client_order_id=?", (client_order_id,),
            ).fetchone()
        return dict(row) if row else None

    def mark_reconciliation_unresolved(
        self,
        *,
        mode: str,
        symbol: str,
        reason: str,
        position_qty: Optional[Decimal | float] = None,
        exchange_qty: Optional[Decimal | float] = None,
        entry_ts: Optional[str] = None,
        snapshot: Optional[dict] = None,
        evidence: Optional[dict] = None,
    ) -> None:
        """Persist reconciliation uncertainty without deleting a position or claiming an exit."""
        with self._lock, self._conn() as connection:
            connection.execute(
                "INSERT INTO reconciliation_states"
                "(mode,symbol,status,reason,position_qty,exchange_qty,entry_ts,snapshot,evidence,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(mode,symbol) DO UPDATE SET "
                "status=excluded.status,reason=excluded.reason,position_qty=excluded.position_qty,"
                "exchange_qty=excluded.exchange_qty,entry_ts=excluded.entry_ts,"
                "snapshot=excluded.snapshot,evidence=excluded.evidence,updated_at=excluded.updated_at",
                (mode, symbol, "UNRESOLVED", reason,
                 str(position_qty) if position_qty is not None else None,
                 str(exchange_qty) if exchange_qty is not None else None,
                 entry_ts,
                 json.dumps(snapshot or {}, default=str),
                 json.dumps(evidence or {}, default=str),
                 _now()),
            )

    def clear_reconciliation_unresolved(self, mode: str, symbol: str) -> None:
        with self._lock, self._conn() as connection:
            connection.execute(
                "DELETE FROM reconciliation_states WHERE mode=? AND symbol=?",
                (mode, symbol),
            )

    def resolve_reconciliation_record(
        self,
        *,
        mode: str,
        symbol: str,
        expected_reason: str,
        expected_updated_at: str,
        evidence: dict,
        require_symbol_idle: bool,
    ) -> bool:
        """Atomically clear one reconciliation record on verified evidence.

        Refuses (returns False) unless the record still has exactly the reason
        and timestamp the caller verified; with ``require_symbol_idle`` it also
        refuses while the symbol has a managed-position guard (in use or
        quarantined) or any unresolved order intent. Every clearance writes an
        immutable ``reconciliation_recovery:<id>`` audit row in the same
        transaction, so a recovery is never silent and never repeats.
        """
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM reconciliation_states WHERE mode=? AND symbol=?",
                (mode, symbol),
            ).fetchone()
            if not row or row["reason"] != expected_reason or row["updated_at"] != expected_updated_at:
                c.execute("COMMIT")
                return False
            if require_symbol_idle:
                guard = c.execute(
                    "SELECT 1 FROM kv WHERE key=?",
                    (f"lock:{managed_position_lock_name(symbol, mode)}",),
                ).fetchone()
                pending = c.execute(
                    "SELECT 1 FROM order_intents WHERE mode=? AND symbol=? AND "
                    "(status IN ('SUBMITTING','UNKNOWN','NEW','PARTIALLY_FILLED') "
                    "OR (status='FILLED' AND recorded=0)) LIMIT 1",
                    (mode, symbol),
                ).fetchone()
                if guard or pending:
                    c.execute("COMMIT")
                    return False
            record = {
                "mode": mode, "symbol": symbol, "record": dict(row),
                "evidence": evidence, "recovered_at": _now(),
            }
            c.execute(
                "INSERT INTO kv(key,value) VALUES(?,?)",
                (f"reconciliation_recovery:{uuid.uuid4().hex}", json.dumps(record, default=str)),
            )
            c.execute("DELETE FROM reconciliation_states WHERE mode=? AND symbol=?", (mode, symbol))
            c.execute("COMMIT")
            return True

    def order_intent_activity_since(self, *, mode: str, symbol: str, since: str) -> bool:
        """Whether any order intent for the symbol changed at or after `since`."""
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM order_intents WHERE mode=? AND symbol=? AND updated_at>=? LIMIT 1",
                (mode, symbol, since),
            ).fetchone()
        return row is not None

    def closed_trade_exists(self, *, mode: str, symbol: str, entry_ts: str) -> bool:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM closed_trades WHERE mode=? AND symbol=? AND entry_ts=? LIMIT 1",
                (mode, symbol, entry_ts),
            ).fetchone()
        return row is not None

    def reconciliation_states(self, mode: Optional[str] = None) -> list[dict]:
        with self._lock, self._conn() as connection:
            if mode is None:
                rows = connection.execute(
                    "SELECT * FROM reconciliation_states ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM reconciliation_states WHERE mode=? ORDER BY updated_at DESC",
                    (mode,),
                ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for name in ("snapshot", "evidence"):
                try:
                    item[name] = json.loads(item[name])
                except (TypeError, json.JSONDecodeError):
                    item[name] = {"corrupt": True, "raw": item[name]}
            result.append(item)
        return result

    def reconciliation_state(self, mode: str, symbol: str) -> Optional[dict]:
        with self._lock, self._conn() as connection:
            row = connection.execute(
                "SELECT * FROM reconciliation_states WHERE mode=? AND symbol=?",
                (mode, symbol),
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        for name in ("snapshot", "evidence"):
            try:
                item[name] = json.loads(item[name])
            except (TypeError, json.JSONDecodeError):
                item[name] = {"corrupt": True, "raw": item[name]}
        return item

    def fill_reconciliations(self, mode: str, limit: int = 100) -> list[dict]:
        with self._lock, self._conn() as connection:
            rows = connection.execute(
                "SELECT * FROM fill_reconciliation WHERE mode=? ORDER BY checked_at DESC LIMIT ?",
                (mode, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def order_intents_for_reconciliation(self, mode: str, limit: int = 200) -> list[dict]:
        """Intents still unresolved, plus recorded ones not yet exchange-verified."""
        with self._lock, self._conn() as connection:
            rows = connection.execute(
                "SELECT i.* FROM order_intents i LEFT JOIN fill_reconciliation r "
                "ON r.client_order_id = i.client_order_id "
                "WHERE i.mode=? AND (i.status IN ('SUBMITTING','UNKNOWN','NEW','PARTIALLY_FILLED') "
                "OR (i.status='FILLED' AND i.recorded=0) OR r.client_order_id IS NULL OR r.discrepancy IS NOT NULL "
                "OR r.stage NOT IN ('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED','CANCELED','EXPIRED',"
                "'EXCHANGE_REJECTED','NOT_ON_EXCHANGE')) "
                "ORDER BY COALESCE(r.checked_at,'') ASC,i.updated_at ASC LIMIT ?",
                (mode, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def resolve_order_intent(self, client_order_id: str, status: str) -> None:
        """Move an intent to an exchange-confirmed terminal status (keeps response/recorded)."""
        with self._lock, self._conn() as connection:
            connection.execute(
                "UPDATE order_intents SET status=?, updated_at=? WHERE client_order_id=?",
                (status, _now(), client_order_id),
            )

    def record_live_fill(
        self, *, symbol, side, qty, position_qty, price, client_order_id, agents,
        entry_confidence=None, entry_strategy=None, entry_btc_regime=None,
        entry_fee_usdt=None, exit_fee_usdt=None, fee=0, mfe_pct=None, mae_pct=None,
        status="FILLED", response=None,
    ) -> bool:
        from app.financial import financial_decimal, live_position_values
        from app.trading.risk import infer_exit_reason

        qty = financial_decimal(qty, "fill quantity", positive=True)
        position_qty = financial_decimal(position_qty, "fill position quantity", positive=True)
        price = financial_decimal(price, "fill price", positive=True)
        financial_decimal(qty * price, "fill notional", positive=True)
        financial_decimal(position_qty * price, "fill position value", positive=True)
        financial_decimal(fee, "fill fee")
        if entry_fee_usdt is not None:
            financial_decimal(entry_fee_usdt, "entry fee")
        if exit_fee_usdt is not None:
            financial_decimal(exit_fee_usdt, "exit fee")
        if side not in {"BUY", "SELL"}:
            raise ValueError("invalid live fill side")
        with self.transaction(), self._conn() as connection:
            existing = connection.execute(
                "SELECT id FROM orders WHERE mode='live' AND client_order_id=?", (client_order_id,),
            ).fetchone()
            if existing:
                return False
            current = self.get_position(symbol, mode="live")
            if current is not None:
                existing_qty, existing_price = live_position_values(current)
                if side == "BUY":
                    financial_decimal(existing_qty + position_qty, "combined position quantity", positive=True)
                    financial_decimal(
                        existing_qty * existing_price + position_qty * price,
                        "combined position value", positive=True,
                    )
            self.record_order(mode="live", symbol=symbol, side=side, qty=qty, price=price,
                              fee=fee, client_order_id=client_order_id, agents=agents, status=status)
            if side == "BUY":
                self.open_position(symbol=symbol, mode="live", qty=position_qty, entry_price=price,
                                   agents=agents, entry_confidence=entry_confidence,
                                   entry_strategy=entry_strategy, entry_btc_regime=entry_btc_regime,
                                   entry_fee_usdt=entry_fee_usdt)
            else:
                self.reduce_position(symbol=symbol, mode="live", qty=qty, exit_price=price,
                                     exit_reason=infer_exit_reason(agents), mfe_pct=mfe_pct,
                                     mae_pct=mae_pct, actual_exit_fee_usdt=exit_fee_usdt)
            self.update_order_intent(client_order_id, status, response or {}, recorded=True)
        return True

    def record_order(
        self,
        *,
        mode: str,
        symbol: str,
        side: str,
        qty: Decimal | float,
        price: Decimal | float,
        fee: Decimal | float = 0,
        client_order_id: Optional[str] = None,
        agents: Optional[Iterable[str]] = None,
        status: str = "FILLED",
    ) -> int:
        agents_json = json.dumps(list(agents or []))
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO orders(ts,mode,symbol,side,qty,price,fee,client_order_id,agents,status,filled_qty,tick_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (_now(), mode, symbol, side, _f(qty), _f(price), _f(fee),
                 client_order_id, agents_json, status, _f(qty), (current_execution.get() or {}).get("tick_id")),
            )
            return int(cur.lastrowid or 0)

    def order_summary(self, mode: str) -> dict:
        with self._lock, self._conn() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total, SUM(CASE WHEN filled_qty>0 THEN 1 ELSE 0 END) AS filled, "
                "SUM(CASE WHEN status IS NULL THEN 1 ELSE 0 END) AS legacy_unknown FROM orders WHERE mode=?",
                (mode,),
            ).fetchone()
        return {"recorded": row["total"], "filled": row["filled"] or 0,
                "legacy_unknown": row["legacy_unknown"] or 0, "pending": len(self.pending_order_intents(mode))}

    def recent_orders(
        self,
        limit: int = 100,
        mode: Optional[str] = None,
        before_id: Optional[int] = None,
    ) -> list[dict]:
        limit = max(1, min(int(limit), 1000))
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM orders WHERE (? IS NULL OR mode=?) "
                "AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT ?",
                (mode, mode, before_id, before_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def verified_sell_orders_after(
        self,
        *,
        mode: str,
        symbol: str,
        entry_ts: str,
        limit: int = 500,
    ) -> list[dict]:
        """Return SELL orders whose independent fill reconciliation is terminal and verified."""
        limit = max(1, min(int(limit), 5000))
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT o.* FROM orders o "
                "JOIN fill_reconciliation r ON r.client_order_id=o.client_order_id "
                "WHERE o.mode=? AND o.symbol=? AND o.side='SELL' "
                "AND (?='' OR o.ts>=?) "
                "AND r.stage IN ('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED') "
                "ORDER BY o.id DESC LIMIT ?",
                (mode, symbol, entry_ts, entry_ts, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def verified_unrecorded_sell_intents_after(
        self,
        *,
        mode: str,
        symbol: str,
        limit: int = 5000,
    ) -> list[dict]:
        """Return verified SELL fills whose intent has not yet been booked locally."""
        limit = max(1, min(int(limit), 5000))
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT i.client_order_id,i.mode,i.symbol,i.side,i.qty,i.status,i.updated_at,"
                "r.exchange_order_id,r.exchange_status,r.stage,r.trade_qty,r.trade_quote_qty,"
                "r.commission,r.trade_count,r.checked_at "
                "FROM order_intents i JOIN fill_reconciliation r "
                "ON r.client_order_id=i.client_order_id "
                "WHERE i.mode=? AND i.symbol=? AND i.side='SELL' AND i.recorded=0 "
                "AND r.stage IN ('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED') "
                "AND r.discrepancy='exchange_fill_not_recorded' "
                "ORDER BY i.updated_at ASC LIMIT ?",
                (mode, symbol, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def orders_count(self, mode: Optional[str] = None) -> int:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM orders WHERE (? IS NULL OR mode=?)",
                (mode, mode),
            ).fetchone()
        return int(row["n"] if row else 0)

    # ── Positions ────────────────────────────────────────────────────
    def open_position(
        self,
        *,
        symbol: str,
        mode: str,
        qty: Decimal | float,
        entry_price: Decimal | float,
        agents: Iterable[str],
        entry_confidence: Optional[float] = None,
        entry_strategy: Optional[str] = None,
        entry_btc_regime: Optional[int] = None,
        entry_fee_usdt: Optional[float] = None,
    ) -> None:
        agents_json = json.dumps(list(agents))
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO positions(symbol,mode,qty,entry_price,entry_ts,agents,"
                "entry_confidence,entry_strategy,entry_btc_regime,entry_fee_usdt) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol,mode) DO UPDATE SET qty=qty+excluded.qty, "
                "entry_price=((qty*entry_price + excluded.qty*excluded.entry_price)/"
                "(qty+excluded.qty)), "
                # A pyramid add must not overwrite the ORIGINAL entry's forensic
                # context (which strategy/confidence/regime actually opened the
                # position) with the add's own values.
                "entry_confidence=COALESCE(positions.entry_confidence, excluded.entry_confidence), "
                "entry_strategy=COALESCE(positions.entry_strategy, excluded.entry_strategy), "
                "entry_btc_regime=COALESCE(positions.entry_btc_regime, excluded.entry_btc_regime), "
                # Fee, unlike the other entry-context fields, ACCUMULATES —
                # every pyramid add pays its own real buy-side commission, so
                # the total is the sum of all buy-side fees paid into the
                # position so far (used at close time for a fully-actual,
                # never-fabricated realized PnL — see close_position/reduce_position).
                "entry_fee_usdt=COALESCE(positions.entry_fee_usdt,0)+COALESCE(excluded.entry_fee_usdt,0)",
                (
                    symbol, mode, _f(qty), _f(entry_price), _now(), agents_json,
                    entry_confidence, entry_strategy, entry_btc_regime, entry_fee_usdt,
                ),
            )

    def get_position(self, symbol: str, mode: Optional[str] = None) -> Optional[dict]:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM positions WHERE symbol=? AND (? IS NULL OR mode=?) "
                "ORDER BY CASE mode WHEN 'live' THEN 0 ELSE 1 END LIMIT 1",
                (symbol, mode, mode),
            ).fetchone()
        return dict(row) if row else None

    def all_positions(self) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM positions").fetchall()
        return [dict(r) for r in rows]

    def close_position(
        self,
        *,
        symbol: str,
        mode: Optional[str] = None,
        exit_price: Decimal | float,
        exit_reason: Optional[str] = None,
        mfe_pct: Optional[float] = None,
        mae_pct: Optional[float] = None,
        actual_fee_usdt: Optional[float] = None,
    ) -> Optional[dict]:
        """Close a position fully. Records to closed_trades and updates agent stats.

        `exit_reason` should be one of stop_loss/take_profit/trailing_stop/
        max_hold (risk exits), a specific signal reason (e.g.
        "mean_reversion_rsi_price" — see ProfitStreamStrategy), or
        "reconcile_stale" (exchange balance gone, book cleanup) — kept distinct
        from `agents` (the entry agents) so a closed trade's WHY is always
        traceable. `mfe_pct`/`mae_pct` (maximum favorable/adverse excursion,
        see app/trading/risk.py `mfe_mae_pct`) answer whether the ENTRY was bad
        (price never moved favorably) or the EXIT was bad (price moved
        favorably first, then this trade still lost). `actual_fee_usdt`, when
        the caller can supply Binance's REAL per-fill commission (see
        `app.exchange.client._extract_commission`), is used in place of the
        modeled fee estimate — never fabricated when unavailable.
        """
        with self.transaction(), self._conn() as c:
            if mode is None:
                row = c.execute(
                    "SELECT * FROM positions WHERE symbol=? "
                    "ORDER BY CASE mode WHEN 'live' THEN 0 ELSE 1 END LIMIT 1",
                    (symbol,),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT * FROM positions WHERE symbol=? AND mode=?",
                    (symbol, mode),
                ).fetchone()
            if not row:
                return None
            qty = float(row["qty"])
            entry = float(row["entry_price"])
            exit_p = _f(exit_price)
            # Closed-trade PnL should reflect execution costs so diagnostics,
            # adaptive weights, and win/loss labels track real net edge. Use
            # the REAL exchange commission when the caller has it; otherwise
            # fall back to the modeled per-side taker-fee estimate.
            s = get_settings()
            taker_fee = float(s.binance_taker_fee)
            gross_pnl = (exit_p - entry) * qty
            entry_fee = row["entry_fee_usdt"] if "entry_fee_usdt" in row.keys() else None
            if actual_fee_usdt is not None:
                # `actual_fee_usdt` is the EXIT fill's commission; the buy-side
                # fee must still be charged (recorded if known, else modeled) or
                # PnL is overstated by a full leg of fees.
                entry_fee_cost = (
                    float(entry_fee) if entry_fee is not None
                    else entry * qty * taker_fee
                )
                fee_amount = float(actual_fee_usdt) + entry_fee_cost
                fee_source = "actual" if entry_fee is not None else "mixed"
            elif entry_fee is not None:
                fee_amount = float(entry_fee) + (exit_p * qty * taker_fee)
                fee_source = "mixed"
            else:
                fee_amount = (entry * qty * taker_fee) + (exit_p * qty * taker_fee)
                fee_source = "modeled"
            if is_bookkeeping_exit(exit_reason):
                # Closed at entry to clear a phantom row: no trade happened, so
                # no fee either — otherwise it books a fake loss.
                fee_amount = 0.0
                fee_source = "none"
            pnl = gross_pnl - fee_amount
            entry_notional = entry * qty
            pnl_pct = ((pnl / entry_notional) * 100) if entry_notional else 0.0
            agents_json = row["agents"]
            agents_list = json.loads(agents_json or "[]")
            entry_ts = row["entry_ts"]
            mode = row["mode"]
            now = _now()
            reason = exit_reason or "unknown"
            holding_hours = _holding_hours(entry_ts, now)
            entry_confidence = row["entry_confidence"] if "entry_confidence" in row.keys() else None
            entry_strategy = row["entry_strategy"] if "entry_strategy" in row.keys() else None
            entry_btc_regime = row["entry_btc_regime"] if "entry_btc_regime" in row.keys() else None
            c.execute("DELETE FROM positions WHERE symbol=? AND mode=?", (symbol, mode or row["mode"]))
            c.execute(
                "INSERT INTO closed_trades(mode,symbol,qty,entry_price,exit_price,pnl,"
                "pnl_pct,entry_ts,exit_ts,agents,exit_reason,mfe_pct,mae_pct,holding_hours,"
                "entry_confidence,entry_strategy,entry_btc_regime,gross_pnl,fee_amount,"
                "fee_source,pnl_corrected,pnl_pct_corrected) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mode, symbol, qty, entry, exit_p, pnl, pnl_pct,
                 entry_ts, now, agents_json, reason, mfe_pct, mae_pct, holding_hours,
                 entry_confidence, entry_strategy, entry_btc_regime,
                 gross_pnl, fee_amount, fee_source, pnl, pnl_pct),
            )
            if not is_bookkeeping_exit(reason):
                _record_position_outcome(
                    c, symbol=symbol, mode=mode, entry_ts=entry_ts,
                    agents=agents_list, now=now,
                )
        return {
            "symbol": symbol, "qty": qty, "entry_price": entry,
            "exit_price": exit_p, "pnl": pnl, "pnl_pct": pnl_pct,
            "agents": agents_list, "entry_ts": entry_ts, "exit_ts": now,
            "mode": mode, "exit_reason": reason, "mfe_pct": mfe_pct, "mae_pct": mae_pct,
            "holding_hours": holding_hours, "gross_pnl": gross_pnl,
            "fee_amount": fee_amount, "fee_source": fee_source,
        }

    def reduce_position(
        self,
        *,
        symbol: str,
        mode: str,
        qty: Decimal | float,
        exit_price: Decimal | float,
        exit_reason: Optional[str] = None,
        mfe_pct: Optional[float] = None,
        mae_pct: Optional[float] = None,
        actual_fee_usdt: Optional[float] = None,
        actual_exit_fee_usdt: Optional[float] = None,
    ) -> Optional[dict]:
        """Close part or all of an open position and persist a closed-trade row."""
        with self.transaction(), self._conn() as c:
            row = c.execute(
                "SELECT * FROM positions WHERE symbol=? AND mode=?",
                (symbol, mode),
            ).fetchone()
            if not row:
                return None
            pos_qty = float(row["qty"])
            reduce_qty = min(pos_qty, _f(qty))
            if reduce_qty <= 0:
                return None
            entry = float(row["entry_price"])
            exit_p = _f(exit_price)
            s = get_settings()
            taker_fee = float(s.binance_taker_fee)
            gross_pnl = (exit_p - entry) * reduce_qty
            entry_fee = row["entry_fee_usdt"] if "entry_fee_usdt" in row.keys() else None
            allocated_entry_fee = (
                float(entry_fee or 0) * (reduce_qty / pos_qty)
                if entry_fee is not None and pos_qty > 0
                else 0.0
            )
            if actual_exit_fee_usdt is not None or entry_fee is not None:
                exit_fee = (
                    float(actual_exit_fee_usdt)
                    if actual_exit_fee_usdt is not None
                    else exit_p * reduce_qty * taker_fee
                )
                entry_fee_known = entry_fee is not None
                if not entry_fee_known:
                    # Buy-side commission is usually paid in the base coin, so
                    # it is recorded as unknown. Dropping it (the old behaviour)
                    # overstated PnL and could flip a ~breakeven trade to a win;
                    # charge the modeled entry fee instead.
                    allocated_entry_fee = entry * reduce_qty * taker_fee
                fee_amount = allocated_entry_fee + exit_fee
                fee_source = (
                    "actual" if (entry_fee_known and actual_exit_fee_usdt is not None)
                    else "mixed"
                )
            elif actual_fee_usdt is not None:
                fee_amount = float(actual_fee_usdt)
                fee_source = "actual"
            else:
                fee_amount = (entry * reduce_qty * taker_fee) + (exit_p * reduce_qty * taker_fee)
                fee_source = "modeled"
            if is_bookkeeping_exit(exit_reason):
                fee_amount = 0.0
                fee_source = "none"
            pnl = gross_pnl - fee_amount
            entry_notional = entry * reduce_qty
            pnl_pct = ((pnl / entry_notional) * 100) if entry_notional else 0.0
            agents_json = row["agents"]
            agents_list = json.loads(agents_json or "[]")
            entry_ts = row["entry_ts"]
            now = _now()
            reason = exit_reason or "unknown"
            holding_hours = _holding_hours(entry_ts, now)
            entry_confidence = row["entry_confidence"] if "entry_confidence" in row.keys() else None
            entry_strategy = row["entry_strategy"] if "entry_strategy" in row.keys() else None
            entry_btc_regime = row["entry_btc_regime"] if "entry_btc_regime" in row.keys() else None
            remaining = pos_qty - reduce_qty
            if remaining <= 1e-12:
                c.execute("DELETE FROM positions WHERE symbol=? AND mode=?", (symbol, mode))
            else:
                c.execute(
                    "UPDATE positions SET qty=?, entry_fee_usdt=? WHERE symbol=? AND mode=?",
                    (
                        remaining,
                        (max(0.0, float(entry_fee) - allocated_entry_fee)
                         if entry_fee is not None else None),
                        symbol, mode,
                    ),
                )
            c.execute(
                "INSERT INTO closed_trades(mode,symbol,qty,entry_price,exit_price,pnl,"
                "pnl_pct,entry_ts,exit_ts,agents,exit_reason,mfe_pct,mae_pct,holding_hours,"
                "entry_confidence,entry_strategy,entry_btc_regime,gross_pnl,fee_amount,"
                "fee_source,pnl_corrected,pnl_pct_corrected) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mode, symbol, reduce_qty, entry, exit_p, pnl, pnl_pct,
                 entry_ts, now, agents_json, reason, mfe_pct, mae_pct, holding_hours,
                 entry_confidence, entry_strategy, entry_btc_regime,
                 gross_pnl, fee_amount, fee_source, pnl, pnl_pct),
            )
            if remaining <= 1e-12 and not is_bookkeeping_exit(reason):
                _record_position_outcome(
                    c, symbol=symbol, mode=mode, entry_ts=entry_ts,
                    agents=agents_list, now=now,
                )
        return {
            "symbol": symbol,
            "qty": reduce_qty,
            "remaining_qty": max(0.0, remaining),
            "entry_price": entry,
            "exit_price": exit_p,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "agents": agents_list,
            "entry_ts": entry_ts,
            "exit_ts": now,
            "mode": mode,
            "exit_reason": reason,
            "mfe_pct": mfe_pct,
            "mae_pct": mae_pct,
            "holding_hours": holding_hours,
            "gross_pnl": gross_pnl,
            "fee_amount": fee_amount,
            "fee_source": fee_source,
        }

    # ── Agent stats ──────────────────────────────────────────────────
    def agent_stats(self, mode: Optional[str] = None) -> list[dict]:
        if mode is not None:
            with self._lock, self._conn() as connection:
                rows = connection.execute(
                    "SELECT agent.value AS agent, SUM(cp.pnl>0) AS wins, SUM(cp.pnl<=0) AS losses, SUM(cp.pnl) AS total_pnl "
                    "FROM (SELECT ct.symbol,ct.entry_ts,SUM(ct.pnl) AS pnl,MAX(ct.agents) AS agents FROM closed_trades ct "
                    "WHERE ct.mode=? AND NOT (COALESCE(ct.exit_reason,'')='reconcile_stale' "
                    "OR COALESCE(ct.exit_reason,'') LIKE '%\\_stale\\_dust' ESCAPE '\\') "
                    "AND NOT EXISTS (SELECT 1 FROM positions p WHERE p.symbol=ct.symbol AND p.mode=ct.mode AND p.entry_ts=ct.entry_ts) "
                    "GROUP BY ct.symbol,ct.entry_ts) cp, json_each(cp.agents) agent GROUP BY agent.value ORDER BY total_pnl DESC",
                    (mode,),
                ).fetchall()
            return [{**dict(row), "total_trades": row["wins"] + row["losses"],
                     "win_rate": row["wins"] / (row["wins"] + row["losses"])} for row in rows]
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM agent_stats ORDER BY total_pnl DESC"
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            n = d["wins"] + d["losses"]
            d["win_rate"] = (d["wins"] / n) if n else 0.0
            d["total_trades"] = n
            out.append(d)
        return out

    def agent_win_rates(self, min_trades: int = 5) -> dict[str, float]:
        """Return {agent: win_rate} for agents with >= min_trades closed trades.

        Used by the SignalAggregator to scale each agent's vote by its rolling
        track record. Agents with too few trades return no entry (caller falls
        back to baseline weight).
        """
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT agent, wins, losses FROM agent_stats"
            ).fetchall()
        out: dict[str, float] = {}
        for r in rows:
            n = (r["wins"] or 0) + (r["losses"] or 0)
            if n >= min_trades:
                out[r["agent"]] = (r["wins"] or 0) / n
        return out

    def total_realized_pnl(self, mode: Optional[str] = None) -> float:
        """Sum of pnl from closed_trades. Used for drawdown calc."""
        with self._lock, self._conn() as c:
            if mode:
                row = c.execute(
                    "SELECT COALESCE(SUM(pnl), 0) AS s FROM closed_trades WHERE mode=?",
                    (mode,),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT COALESCE(SUM(pnl), 0) AS s FROM closed_trades"
                ).fetchone()
        return float(row["s"]) if row else 0.0

    def closed_trades(
        self,
        limit: int = 100,
        mode: Optional[str] = None,
        before_id: Optional[int] = None,
    ) -> list[dict]:
        limit = max(1, min(int(limit), 1000))
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM closed_trades WHERE (? IS NULL OR mode=?) "
                "AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT ?",
                (mode, mode, before_id, before_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def closed_trades_count(self, mode: Optional[str] = None) -> int:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM closed_trades WHERE (? IS NULL OR mode=?)",
                (mode, mode),
            ).fetchone()
        return int(row["n"] if row else 0)

    def closed_positions(self, limit: int = 100, mode: Optional[str] = None) -> list[dict]:
        """Return the most recent closed POSITIONS (not partial-exit rows).

        A position is the set of ``closed_trades`` rows sharing the same
        ``(symbol, entry_ts)`` — a single entry that may have been scaled out in
        several TP1/TP2/trailing legs, each of which is its own row. Rows are
        grouped and their pnl summed; a position wins when the summed pnl > 0.
        Ordered most-recent-first by the last leg's id. Used for win-rate
        decisions so partial winners aren't counted multiple times.
        """
        # Two things must never reach a win-rate numerator/denominator:
        #  * book-keeping closes (phantom rows closed at entry), and
        #  * positions that are still OPEN after a TP1/TP2 partial — their banked
        #    leg is positive on its own, so counting it early reads as a win
        #    before the remainder has had a chance to stop out.
        sql = (
            "SELECT ct.symbol AS symbol, ct.entry_ts AS entry_ts, SUM(ct.pnl) AS pnl, "
            "SUM(COALESCE(ct.pnl_pct, 0)) AS pnl_pct, MAX(ct.exit_ts) AS exit_ts, "
            "MAX(ct.id) AS last_id, COUNT(*) AS rows, ct.mode AS mode "
            "FROM closed_trades ct "
            "WHERE NOT (COALESCE(ct.exit_reason, '') = 'reconcile_stale' "
            "OR COALESCE(ct.exit_reason, '') LIKE '%\\_stale\\_dust' ESCAPE '\\') "
            "AND NOT EXISTS (SELECT 1 FROM positions p WHERE p.symbol = ct.symbol "
            "AND p.mode = ct.mode AND p.entry_ts = ct.entry_ts) "
        )
        params: list = []
        if mode is not None:
            sql += "AND ct.mode=? "
            params.append(mode)
        sql += "GROUP BY ct.symbol, ct.mode, ct.entry_ts ORDER BY last_id DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._conn() as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    # ── Paper balances ───────────────────────────────────────────────
    def paper_balance_set(self, asset: str, qty: Decimal | float) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO paper_balances(asset,qty) VALUES(?,?) "
                "ON CONFLICT(asset) DO UPDATE SET qty=excluded.qty",
                (asset, _f(qty)),
            )

    def paper_balance_add(self, asset: str, delta: Decimal | float) -> float:
        delta_f = _f(delta)
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO paper_balances(asset,qty) VALUES(?,?) "
                "ON CONFLICT(asset) DO UPDATE SET qty=qty+excluded.qty",
                (asset, delta_f),
            )
            row = c.execute("SELECT qty FROM paper_balances WHERE asset=?", (asset,)).fetchone()
        return float(row["qty"]) if row else 0.0

    def paper_balance_debit(self, asset: str, amount: Decimal | float) -> float:
        """Atomically subtract up to `amount` of `asset`, never going below zero.

        Returns the quantity actually debited (``min(amount, balance)``). Uses a
        ``BEGIN IMMEDIATE`` transaction so the read-modify-write is atomic even
        across processes — this prevents two concurrent SELLs from both reading
        the same balance and driving it negative.
        """
        amt = _f(amount)
        if amt <= 0:
            return 0.0
        with self.transaction(), self._conn() as c:
            row = c.execute("SELECT qty FROM paper_balances WHERE asset=?", (asset,)).fetchone()
            have = float(row["qty"]) if row else 0.0
            debited = min(have, amt)
            if debited > 0:
                c.execute("UPDATE paper_balances SET qty=qty-? WHERE asset=?", (debited, asset))
        return debited

    # ── Trade audit trail ─────────────────────────────────────────────
    def record_trade_audit(
        self,
        *,
        mode: str,
        symbol: str,
        signal: str,
        confidence: Optional[float],
        risk_passed: Optional[bool],
        position_exists: Optional[bool],
        available_balance: Optional[Decimal | float],
        min_notional_passed: Optional[bool],
        execution_attempted: bool,
        binance_response: str,
        exception: Optional[str],
        final_outcome: str,
        detail: Optional[dict[str, Any]] = None,
    ) -> int:
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO trade_audit("
                "ts,mode,symbol,signal,confidence,risk_passed,position_exists,"
                "available_balance,min_notional_passed,execution_attempted,"
                "binance_response,exception,final_outcome,detail"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _now(),
                    mode,
                    symbol,
                    signal,
                    None if confidence is None else float(confidence),
                    None if risk_passed is None else (1 if risk_passed else 0),
                    None if position_exists is None else (1 if position_exists else 0),
                    None if available_balance is None else _f(available_balance),
                    None if min_notional_passed is None else (1 if min_notional_passed else 0),
                    1 if execution_attempted else 0,
                    binance_response,
                    exception,
                    final_outcome,
                    json.dumps(detail or {}, default=str),
                ),
            )
            return int(cur.lastrowid or 0)

    def recent_trade_audit(
        self, limit: int = 100, mode: Optional[str] = None, *, include_test: bool = False,
    ) -> list[dict]:
        # Historical pytest runs wrote rows tagged agents=["test"] into the
        # live database; they are kept but hidden from diagnostics.
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM trade_audit WHERE (? IS NULL OR mode=?) "
                "AND (? OR NOT (json_valid(detail) AND json_extract(detail, '$.agents') IS '[\"test\"]')) "
                "ORDER BY id DESC LIMIT ?",
                (mode, mode, int(include_test), limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_tick_audit(
        self,
        *,
        mode: str,
        symbol: str,
        timeframe: str,
        action: str,
        score: int,
        executed: bool,
        reason: str,
        indicators: Optional[dict[str, Any]] = None,
        filters: Optional[dict[str, Any]] = None,
    ) -> int:
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO tick_audit("
                "ts,mode,symbol,timeframe,action,score,executed,reason,indicators,filters,tick_id"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _now(),
                    mode,
                    symbol,
                    timeframe,
                    action,
                    int(score),
                    1 if executed else 0,
                    reason,
                    json.dumps(indicators or {}, default=str, separators=(",", ":")),
                    json.dumps(filters or {}, default=str, separators=(",", ":")),
                    (current_execution.get() or {}).get("tick_id"),
                ),
            )
            return int(cur.lastrowid or 0)

    def recent_tick_audit(self, limit: int = 100) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM tick_audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_tick_execution(
        self, decision_id: int, *, outcome: str,
        submitted: Optional[bool] = None, filled: Optional[bool] = None,
        client_order_id: Optional[str] = None, risk_passed: Optional[bool] = None,
    ) -> None:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT filters,executed FROM tick_audit WHERE id=?", (decision_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown strategy decision {decision_id}")
            detail = json.loads(row["filters"])
            detail["final_outcome"] = outcome
            if submitted is not None:
                detail["submitted"] = submitted
            if filled is not None:
                detail["filled"] = filled
            if client_order_id is not None:
                detail["client_order_id"] = client_order_id
            if risk_passed is not None:
                detail["risk_passed"] = risk_passed
            c.execute(
                "UPDATE tick_audit SET executed=?,filters=? WHERE id=?",
                (
                    int(filled) if filled is not None else row["executed"],
                    json.dumps(detail, separators=(",", ":")), decision_id,
                ),
            )

    def paper_balance_get(self, asset: str) -> float:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT qty FROM paper_balances WHERE asset=?", (asset,)).fetchone()
        return float(row["qty"]) if row else 0.0

    def paper_balances(self) -> dict[str, float]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM paper_balances WHERE qty > 0").fetchall()
        return {r["asset"]: float(r["qty"]) for r in rows}

    def paper_reset(self, starting_usdt: float = 10_000.0) -> None:
        """Wipe paper balances and seed with USDT. Does not touch trade history."""
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM paper_balances")
            c.execute("INSERT INTO paper_balances(asset,qty) VALUES('USDT', ?)",
                      (starting_usdt,))

    # ── Equity snapshots (for the equity curve) ───────────────────
    def record_equity_snapshot(
        self,
        *,
        mode: str,
        total_usdt: float,
        cash_usdt: float,
        invested_usdt: float,
    ) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO equity_snapshots(ts,mode,total_usdt,cash_usdt,invested_usdt) "
                "VALUES(?,?,?,?,?)",
                (_now(), mode, total_usdt, cash_usdt, invested_usdt),
            )

    def equity_curve(self, limit: int = 90, mode: Optional[str] = None) -> list[dict]:
        """Most recent N equity snapshots (oldest → newest)."""
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT ts, total_usdt, cash_usdt, invested_usdt, mode "
                "FROM equity_snapshots WHERE (? IS NULL OR mode=?) ORDER BY id DESC LIMIT ?",
                (mode, mode, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ── Risk events (stop-loss / take-profit / trailing / max-hold exits) ───
    def recent_risk_events(self, limit: int = 25, mode: Optional[str] = None) -> list[dict]:
        """Closed trades where any contributing agent label starts with 'risk:'."""
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM closed_trades "
                "WHERE (? IS NULL OR mode=?) AND (agents LIKE '%\"risk:%' OR exit_reason IN "
                "('stop_loss','take_profit_1','take_profit_2','trailing_stop','stale_dead_money','max_hold','exchange_stop')) "
                "ORDER BY id DESC LIMIT ?",
                (mode, mode, limit),
            ).fetchall()
        out: list[dict] = []
        for r in rows:
            d = dict(r)
            try:
                agents = json.loads(d["agents"] or "[]")
            except json.JSONDecodeError:
                agents = []
            reason = next(
                (a.split(":", 1)[1] for a in agents if a.startswith("risk:")),
                "unknown",
            )
            d["reason"] = d.get("exit_reason") or reason
            out.append(d)
        return out

    # ── ML signal events / model artifacts ───────────────────────────────
    def record_signal_event(
        self,
        *,
        mode: str,
        symbol: str,
        timeframe: str,
        action: str,
        confidence: float,
        entry_price: Decimal | float,
        atr_pct: Optional[float] = None,
        rsi_14: Optional[float] = None,
        ema_gap_pct: Optional[float] = None,
        agent_count: int = 0,
    ) -> int:
        """Persist one directional signal for later outcome labeling."""
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO ml_signal_events("
                "ts,mode,symbol,timeframe,action,confidence,entry_price,"
                "atr_pct,rsi_14,ema_gap_pct,agent_count"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _now(),
                    mode,
                    symbol,
                    timeframe,
                    action,
                    float(confidence),
                    _f(entry_price),
                    None if atr_pct is None else float(atr_pct),
                    None if rsi_14 is None else float(rsi_14),
                    None if ema_gap_pct is None else float(ema_gap_pct),
                    int(agent_count),
                ),
            )
            return int(cur.lastrowid or 0)

    def pending_signal_events(self, *, older_than_iso: str, limit: int = 500) -> list[dict]:
        """Unresolved signal events older than a cutoff timestamp."""
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM ml_signal_events "
                "WHERE resolved=0 AND ts <= ? "
                "ORDER BY id ASC LIMIT ?",
                (older_than_iso, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def resolve_signal_event(
        self,
        *,
        event_id: int,
        horizon_minutes: int,
        outcome_return_pct: float,
        outcome_win: bool,
    ) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE ml_signal_events SET "
                "resolved=1, resolved_ts=?, horizon_minutes=?, "
                "outcome_return_pct=?, outcome_win=? "
                "WHERE id=?",
                (_now(), int(horizon_minutes), float(outcome_return_pct), 1 if outcome_win else 0, event_id),
            )

    def count_resolved_signal_events(self) -> int:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM ml_signal_events WHERE resolved=1"
            ).fetchone()
        return int(row["n"] if row else 0)

    def training_signal_rows(self, limit: int = 50_000) -> list[dict]:
        """Rows suitable for supervised training (resolved BUY/SELL only)."""
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT id, mode, symbol, timeframe, action, confidence, entry_price, "
                "atr_pct, rsi_14, ema_gap_pct, agent_count, outcome_return_pct, outcome_win "
                "FROM ml_signal_events "
                "WHERE resolved=1 AND action IN ('BUY','SELL') AND outcome_win IS NOT NULL "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def latest_model_version(self, name: str) -> int:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT version FROM ml_models WHERE name=?", (name,)).fetchone()
        return int(row["version"] if row else 0)

    def save_model_artifact(
        self,
        *,
        name: str,
        algorithm: str,
        metrics: dict[str, Any],
        model: Any,
    ) -> int:
        version = self.latest_model_version(name) + 1
        payload = pickle.dumps(model)
        metrics_json = json.dumps(metrics, default=float)
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO ml_models(name,version,trained_at,algorithm,metrics,payload) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET "
                "version=excluded.version, trained_at=excluded.trained_at, "
                "algorithm=excluded.algorithm, metrics=excluded.metrics, payload=excluded.payload",
                (name, version, _now(), algorithm, metrics_json, payload),
            )
        return version

    def load_model_artifact(self, name: str) -> Optional[dict]:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT name, version, trained_at, algorithm, metrics, payload "
                "FROM ml_models WHERE name=?",
                (name,),
            ).fetchone()
        if not row:
            return None
        try:
            model = pickle.loads(row["payload"])
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to load model artifact %s: %s", name, exc)
            return None
        try:
            metrics = json.loads(row["metrics"])
        except json.JSONDecodeError:
            metrics = {}
        return {
            "name": row["name"],
            "version": int(row["version"]),
            "trained_at": row["trained_at"],
            "algorithm": row["algorithm"],
            "metrics": metrics,
            "model": model,
        }

    # ── Auth: users ──────────────────────────────────────────────────
    def user_count(self) -> int:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"] if row else 0)

    def create_user(self, *, email: str, password_hash: str) -> int:
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO users(email,password_hash,email_verified,created_at) "
                "VALUES(?,?,?,?)",
                (email.lower(), password_hash, 0, _now()),
            )
            return int(cur.lastrowid or 0)

    def get_user_by_email(self, email: str) -> Optional[dict]:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM users WHERE email=? COLLATE NOCASE", (email.lower(),)
            ).fetchone()
        return dict(row) if row else None

    def get_user(self, user_id: int) -> Optional[dict]:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return dict(row) if row else None

    def update_user_password(self, user_id: int, password_hash: str) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE users SET password_hash=?, failed_attempts=0, locked_until=NULL "
                "WHERE id=?",
                (password_hash, user_id),
            )

    def mark_email_verified(self, user_id: int) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE users SET email_verified=1 WHERE id=?", (user_id,))

    def record_login_success(self, user_id: int) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE users SET last_login_at=?, failed_attempts=0, locked_until=NULL "
                "WHERE id=?",
                (_now(), user_id),
            )

    def record_login_failure(
        self, user_id: int, *, max_failed: int, lockout_minutes: int
    ) -> dict:
        from datetime import timedelta

        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT failed_attempts FROM users WHERE id=?", (user_id,)
            ).fetchone()
            attempts = int((row["failed_attempts"] if row else 0) or 0) + 1
            locked_until = None
            if attempts >= max_failed:
                locked_until = (
                    datetime.now(timezone.utc) + timedelta(minutes=lockout_minutes)
                ).isoformat()
            c.execute(
                "UPDATE users SET failed_attempts=?, locked_until=? WHERE id=?",
                (attempts, locked_until, user_id),
            )
        return {"attempts": attempts, "locked_until": locked_until}

    # ── Auth: tokens (email verify / password reset) ─────────────────
    def create_auth_token(
        self,
        *,
        user_id: int,
        purpose: str,
        token_hash: str,
        expires_at: str,
    ) -> None:
        with self._lock, self._conn() as c:
            # Invalidate any prior tokens of the same purpose for this user.
            c.execute(
                "DELETE FROM auth_tokens WHERE user_id=? AND purpose=?",
                (user_id, purpose),
            )
            c.execute(
                "INSERT INTO auth_tokens(token_hash,user_id,purpose,created_at,expires_at,used) "
                "VALUES(?,?,?,?,?,0)",
                (token_hash, user_id, purpose, _now(), expires_at),
            )

    def consume_auth_token(self, *, token_hash: str, purpose: str) -> Optional[int]:
        """Return user_id if token is valid+unused+unexpired; mark used. Else None."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT user_id, expires_at, used FROM auth_tokens "
                "WHERE token_hash=? AND purpose=?",
                (token_hash, purpose),
            ).fetchone()
            if not row:
                return None
            if int(row["used"]) == 1:
                return None
            if row["expires_at"] <= now:
                return None
            c.execute(
                "UPDATE auth_tokens SET used=1 WHERE token_hash=?", (token_hash,)
            )
            return int(row["user_id"])

    # ── Auth: sessions ───────────────────────────────────────────────
    def create_session(
        self,
        *,
        token_hash: str,
        user_id: int,
        expires_at: str,
        ip: Optional[str],
        user_agent: Optional[str],
    ) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO sessions(token_hash,user_id,created_at,expires_at,ip,user_agent) "
                "VALUES(?,?,?,?,?,?)",
                (token_hash, user_id, _now(), expires_at, ip, user_agent),
            )

    def get_session(self, token_hash: str) -> Optional[dict]:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM sessions WHERE token_hash=? AND expires_at > ?",
                (token_hash, now),
            ).fetchone()
        return dict(row) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))

    def delete_user_sessions(self, user_id: int) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def purge_expired_sessions(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            c.execute("DELETE FROM auth_tokens WHERE expires_at <= ?", (now,))

    # ── Auth: audit log ──────────────────────────────────────────────
    def record_audit(
        self,
        *,
        action: str,
        user_id: Optional[int] = None,
        ip: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO audit_log(ts,user_id,ip,action,detail) VALUES(?,?,?,?,?)",
                (_now(), user_id, ip, action, detail),
            )

    def recent_audit(self, limit: int = 100) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT a.id, a.ts, a.user_id, a.ip, a.action, a.detail, u.email "
                "FROM audit_log a LEFT JOIN users u ON u.id=a.user_id "
                "ORDER BY a.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


storage = Storage()
