"""Read-only explanation of whether the live bot could authorize a BUY.

Run as the service account so APP_ENV_FILE points at the deployed env file:

    runuser -u cryptobot -- env APP_ENV_FILE=/var/lib/crypto-bot/.env \
      /opt/crypto-trading-machine/.venv/bin/python -m scripts.check_live_buy_readiness \
      --service-state "$(systemctl is-active crypto-bot.service)" \
      --service-pid "$(systemctl show -p MainPID --value crypto-bot.service)" \
      --integrity-db /path/to/recent/standalone-backup.db \
      [--verify-exchange]

The checker intends to integrity-scan only the standalone backup supplied via
``--integrity-db``. It pins database files by descriptor before SQLite reads
them; WAL snapshots bind the main file and sidecars in a private directory.
This establishes page-level backup integrity and a committed live-state snapshot,
not the live database's state at report time. Without a backup the database
condition is UNKNOWN.

The watchdog control directory is root-only. When this process cannot read the
control file it accepts only a fresh, root-owned attestation written by
``python3 -m scripts.operator_control_attestation issue`` (run as root immediately
before); a caller-supplied value is never trusted, and the report names whether the
state came from the control file or from the attestation.

The report separates four things that must not be conflated:

* LIVE BUY authorization readiness (READY / BLOCKED / UNKNOWN). READY only when
  every mandatory safety condition was verified and satisfied; any BLOCKED or
  UNKNOWN condition prevents READY.
* Service runtime: whether the process is running. Running is not authorization.
* Operator control: the external watchdog's persisted stop/allow intent.
* Operational recovery: durable safety records awaiting operator review.

This command never places, cancels, or edits orders, never writes trading
state, and never starts, stops, or resumes services. Exchange balances, open
orders and symbol filters (exchangeInfo) are fetched (read-only) only with
--verify-exchange; otherwise the
exchange-dependent checks are UNKNOWN and the overall result cannot be READY.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from functools import lru_cache
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

# Keep this read-only check from attaching the shared rotating log file (see
# app/logging_setup.py); it must be set before any app module is imported.
os.environ["PROFITSTREAM_NO_LOG_FILE"] = "1"

from app.config import get_settings  # noqa: E402
from app.financial import (
    exchange_balance_maps,
    financial_decimal,
    live_position_values,
    validate_live_snapshot,
)
from app.trading.protective_stops import classify_open_orders
from scripts import operator_control_attestation as attestation

READY = "READY"
BLOCKED = "BLOCKED"
UNKNOWN = "UNKNOWN"

_SCAN_MAX_AGE = timedelta(minutes=5)
_INTEGRITY_MAX_AGE = timedelta(hours=24)
# Halt rows the final live-BUY gate requires to be dicts with a boolean `active`.
_FINAL_GATE_KEYS = ("drawdown_halt", "emergency_halt", "tick_protection")
# Failure markers that are only written when they engage; absence is healthy.
_OPTIONAL_MARKER_KEYS = (
    "baseline_unavailable",
    "circuit_breaker_check_failed",
    "exchange_filters_unavailable",
    "ml_gate_unavailable",
)
_PENDING_INTENT_STATUSES = ("SUBMITTING", "UNKNOWN", "NEW", "PARTIALLY_FILLED")
_REQUIRED_TABLES = (
    "kv", "order_intents", "reconciliation_states", "positions", "fill_reconciliation",
)
_RECONCILIATION_LOCK_KEY = "lock:live_buy_reconciliation"
_LIVE_POSITION_LOCK_PREFIX = "lock:managed_position:live:"
_DEFAULT_CONTROL_FILE = "/var/lib/crypto-bot-watchdog/control-state"
_SERVICE_STATES = (
    "active", "inactive", "failed", "activating", "deactivating", "reloading", "unknown",
)

# Every one of these must be present and READY for an overall READY.
MANDATORY_CHECKS = (
    "configuration",
    "database",
    "autopilot_state",
    "halt:drawdown_halt",
    "halt:emergency_halt",
    "halt:tick_protection",
    "failure_markers",
    "entry_status",
    "reconciliation_records",
    "order_intents",
    "reconciliation_lock",
    "position_quarantine",
    "fill_reconciliation",
    "service_runtime",
    "risk_loop",
    "operator_control",
    "financial_snapshot",
    "available_funds",
    "position_limits",
    "exchange_position_balances",
    "open_orders",
)
# BLOCKED/UNKNOWN results here are durable records that need operator review.
_RECOVERY_CHECKS = (
    "halt:drawdown_halt",
    "halt:emergency_halt",
    "halt:tick_protection",
    "failure_markers",
    "reconciliation_records",
    "order_intents",
    "reconciliation_lock",
    "position_quarantine",
    "fill_reconciliation",
)


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


@dataclass
class ExchangeEvidence:
    account: Any = None
    account_error: str | None = None
    portfolio: dict | None = None
    portfolio_error: str | None = None
    open_orders: Any = None
    open_orders_error: str | None = None
    symbol_filters: Any = None
    filters_error: str | None = "exchange symbol filters were not loaded"


@dataclass
class ReadinessReport:
    checks: list[Check]
    service_state: str
    operator_control: str
    entry_signal: list[str] = field(default_factory=list)

    @property
    def authorization(self) -> str:
        by_name = {check.name: check.status for check in self.checks}
        statuses = [by_name.get(name, UNKNOWN) for name in MANDATORY_CHECKS]
        if BLOCKED in statuses:
            return BLOCKED
        if any(status != READY for status in statuses):
            return UNKNOWN
        return READY

    @property
    def recovery(self) -> str:
        statuses = [c.status for c in self.checks if c.name in _RECOVERY_CHECKS]
        if BLOCKED in statuses:
            return "RECOVERY_REQUIRED"
        if len(statuses) != len(_RECOVERY_CHECKS) or UNKNOWN in statuses:
            return UNKNOWN
        return "CLEAR"

    @property
    def service(self) -> str:
        if self.service_state == "active":
            return "ACTIVE"
        if self.service_state == "inactive":
            if self.operator_control == "stopped":
                return "INACTIVE (intentional operator stop)"
            return "INACTIVE"
        if self.service_state == "failed":
            return "FAILED"
        if self.service_state == "unknown":
            return "UNKNOWN (service state not supplied)"
        return f"TRANSITIONING ({self.service_state})"


# ── Read-only persisted state ────────────────────────────────────────────


def _file_identity(path: Path) -> tuple[int, int] | None:
    """(device, inode) of a regular file, None if absent; symlinks/others are rejected."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise _SnapshotUnavailable(f"{path.name} is not a regular file")
    return info.st_dev, info.st_ino


def _private_snapshot_parent(path: Path) -> Path:
    database_device = os.stat(path).st_dev
    candidates = (Path(tempfile.gettempdir()), *path.parent.parents, path.parent)
    seen = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            info = os.stat(candidate, follow_symlinks=False)
        except OSError:
            continue
        mode = stat.S_IMODE(info.st_mode)
        protected = not mode & (stat.S_IWGRP | stat.S_IWOTH) or bool(mode & stat.S_ISVTX)
        if (
            stat.S_ISDIR(info.st_mode)
            and info.st_dev == database_device
            and protected
            and os.access(candidate, os.W_OK | os.X_OK)
        ):
            return candidate
    raise _SnapshotUnavailable("no protected same-filesystem directory for a WAL snapshot")


@contextmanager
def _pinned_wal_snapshot_path(
    files: tuple[tuple[Path, tuple[int, int], str], ...], parent: Path,
) -> Iterator[str]:
    """Expose descriptor-verified WAL files under a private SQLite basename."""
    parent_fd = snapshot_fd = None
    descriptors: list[int] = []
    snapshot_name = None
    try:
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        parent_info = os.fstat(parent_fd)
        path_info = os.stat(parent, follow_symlinks=False)
        if (parent_info.st_dev, parent_info.st_ino) != (path_info.st_dev, path_info.st_ino):
            raise _SnapshotUnavailable("database directory changed before it could be pinned")

        for source, expected_identity, _ in files:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            descriptors.append(fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != expected_identity:
                raise _SnapshotUnavailable("database sidecars changed before they could be pinned")

        for _ in range(10):
            snapshot_name = f".readiness-snapshot-{os.urandom(16).hex()}"
            try:
                os.mkdir(snapshot_name, mode=0o700, dir_fd=parent_fd)
                break
            except FileExistsError:
                continue
        else:
            raise _SnapshotUnavailable("could not create a private snapshot directory")

        snapshot_fd = os.open(
            snapshot_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        snapshot_info = os.fstat(snapshot_fd)
        named_info = os.stat(snapshot_name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(snapshot_info.st_mode)
            or snapshot_info.st_uid != os.geteuid()
            or stat.S_IMODE(snapshot_info.st_mode) != 0o700
            or (snapshot_info.st_dev, snapshot_info.st_ino) != (named_info.st_dev, named_info.st_ino)
        ):
            raise _SnapshotUnavailable("private snapshot directory identity is unavailable")

        for fd, (_, expected_identity, name) in zip(descriptors, files):
            source_path = _descriptor_path(fd)
            if source_path is None:
                raise _SnapshotUnavailable("no descriptor path is available")
            os.link(source_path, name, dst_dir_fd=snapshot_fd, follow_symlinks=True)
            linked = os.stat(name, dir_fd=snapshot_fd, follow_symlinks=False)
            if (linked.st_dev, linked.st_ino) != expected_identity:
                raise _SnapshotUnavailable("SQLite snapshot file could not be pinned")

        snapshot_directory = _descriptor_path(snapshot_fd)
        if snapshot_directory is None:
            raise _SnapshotUnavailable("no descriptor path is available")
        yield f"{snapshot_directory}/{files[0][2]}"
    except OSError as exc:
        raise _SnapshotUnavailable(f"could not pin SQLite snapshot files: {_error_detail(exc)}") from exc
    finally:
        if snapshot_fd is not None:
            for name in ("snapshot.db", "snapshot.db-wal", "snapshot.db-shm", "snapshot.db-journal"):
                try:
                    os.unlink(name, dir_fd=snapshot_fd)
                except FileNotFoundError:
                    pass
            os.close(snapshot_fd)
        if parent_fd is not None:
            if snapshot_name is not None:
                try:
                    os.rmdir(snapshot_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
            os.close(parent_fd)
        for fd in descriptors:
            os.close(fd)


@contextmanager
def _snapshot_connection(
    db_path: Path, *, timeout: float = 1,
) -> Iterator[tuple[sqlite3.Connection, Path]]:
    """Yield a query-only connection over one consistent committed snapshot.

    Never creates, migrates, checkpoints or changes the journal mode of the DB.

    * No ``-wal``: the main file holds every committed transaction, so it is read
      with ``immutable=1`` (no locks, no sidecar files are created) and rejected
      if the file or its sidecars change during the read.
        * ``-wal`` and ``-shm`` present (service running): descriptor-verified hard
            links for the main DB and sidecars are opened in a private directory, then
            read with ``mode=ro`` inside one WAL snapshot transaction. The links bind
            SQLite to the validated inodes while preserving SQLite's shared WAL locks.
            SQLite may refresh a stale reader slot in the shared ``-shm`` WAL-index;
            ``NO_CKPT_ON_CLOSE`` prevents checkpointing when supported.
    * Any other sidecar combination, or sidecars that appear, disappear or are
      replaced during the read, is reported as unavailable (UNKNOWN).
    """
    path = db_path.resolve(strict=True)
    db_identity = _file_identity(path)
    if db_identity is None:
        raise _SnapshotUnavailable("database path is not a regular file")
    wal_path, shm_path = Path(f"{path}-wal"), Path(f"{path}-shm")
    journal_path = Path(f"{path}-journal")
    if _file_identity(journal_path) is not None:
        raise _SnapshotUnavailable(
            "database has a rollback journal; committed state cannot be verified"
        )
    wal_before, shm_before = _file_identity(wal_path), _file_identity(shm_path)

    if wal_before is None:
        binding_error = _descriptor_binding_error()
        if binding_error:
            raise _SnapshotUnavailable(f"cannot pin database: {binding_error}")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or (before.st_dev, before.st_ino) != db_identity:
                raise _SnapshotUnavailable("database changed before it could be pinned")
            identity = (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns,
            )
            descriptor_path = _descriptor_path(fd)
            if descriptor_path is None:
                raise _SnapshotUnavailable("no descriptor path is available")
            connection = sqlite3.connect(
                f"file:{quote(descriptor_path)}?mode=ro&immutable=1", uri=True, timeout=timeout
            )
            try:
                connection.execute("PRAGMA query_only=ON")
                yield connection, path
            finally:
                connection.close()
            after = os.fstat(fd)
            if (
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != identity
            ):
                raise _SnapshotUnavailable(
                    "database changed during inspection; retry when writes are idle"
                )
        finally:
            os.close(fd)
        after = path.stat()
        if (
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != identity
            or _file_identity(wal_path) is not None
            or _file_identity(journal_path) is not None
        ):
            raise _SnapshotUnavailable(
                "database changed during inspection; retry when writes are idle"
            )
        return

    if shm_before is None:
        raise _SnapshotUnavailable(
            "database has a WAL file without its -shm index; refusing to create sidecars"
        )
    with _pinned_wal_snapshot_path(
        (
            (path, db_identity, "snapshot.db"),
            (wal_path, wal_before, "snapshot.db-wal"),
            (shm_path, shm_before, "snapshot.db-shm"),
        ),
        _private_snapshot_parent(path),
    ) as snapshot_path:
        connection = sqlite3.connect(
            f"file:{quote(snapshot_path)}?mode=ro", uri=True, timeout=timeout, isolation_level=None
        )
        try:
            if hasattr(connection, "setconfig"):
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                raise _SnapshotUnavailable(
                    f"WAL file present but database journal mode is {mode!r}"
                )
            try:
                yield connection, path
            finally:
                if connection.in_transaction:
                    connection.execute("COMMIT")
        finally:
            connection.close()
    if (
        _file_identity(path) != db_identity
        or _file_identity(wal_path) != wal_before
        or _file_identity(shm_path) != shm_before
        or _file_identity(journal_path) is not None
    ):
        raise _SnapshotUnavailable(
            "database sidecars changed during inspection; retry when writes are idle"
        )


class _SnapshotUnavailable(Exception):
    pass


def _error_detail(exc: BaseException) -> str:
    """Exception class, SQLite code and message; SQLite messages carry no row data."""
    code = getattr(exc, "sqlite_errorname", None)
    tag = f" [{code}]" if code else ""
    return _text(f"{type(exc).__name__}{tag}: {exc}", 240)


_SQLITE_CONNECT = sqlite3.connect  # unpatched, for the binding self-test only


def _descriptor_path(fd: int) -> str | None:
    for root in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(root):
            return f"{root}/{fd}"
    return None


@lru_cache(maxsize=1)
def _descriptor_binding_error() -> str | None:
    """None when SQLite opens exactly the inode behind a descriptor path.

    Some SQLite builds resolve symlinks themselves and would reopen the original
    pathname, which defeats the pinning; prove it here by swapping the path.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="readiness-binding-") as scratch:
            for name in ("pinned", "other"):
                with closing(_SQLITE_CONNECT(Path(scratch) / name)) as connection:
                    connection.execute("CREATE TABLE marker(value TEXT)")
                    connection.execute("INSERT INTO marker VALUES (?)", (name,))
                    connection.commit()
            fd = os.open(Path(scratch) / "pinned", os.O_RDONLY | os.O_CLOEXEC)
            try:
                path = _descriptor_path(fd)
                if path is None:
                    return "no descriptor path (/proc/self/fd or /dev/fd) is available"
                os.rename(Path(scratch) / "pinned", Path(scratch) / "held")
                os.link(Path(scratch) / "other", Path(scratch) / "pinned")
                with closing(_SQLITE_CONNECT(
                    f"file:{quote(path)}?mode=ro&immutable=1", uri=True, timeout=1
                )) as connection:
                    seen = connection.execute("SELECT value FROM marker").fetchone()[0]
                if seen != "pinned":
                    return "SQLite reopened the pathname instead of the pinned descriptor"
            finally:
                os.close(fd)
    except (OSError, sqlite3.Error) as exc:
        return f"descriptor binding self-test failed: {_error_detail(exc)}"
    return None


def read_integrity_check(
    live_path: Path, backup_path: Path, live_user_version: Any = None,
) -> tuple[list[str] | None, str | None, str | None]:
    """``PRAGMA quick_check(1)`` on a standalone backup pinned by file descriptor.

    The backup is opened once (``O_NOFOLLOW`` on the final component); every check
    is made on that descriptor with ``fstat`` and SQLite is handed the descriptor's
    own path, so the inspected file is the validated inode even if the pathname
    or a parent directory is replaced afterwards. If the SQLite build cannot honour
    that binding the check fails closed instead of reopening by name.

    Returns (quick_check rows, error, description of the file that was checked).
    """
    fd = None
    try:
        binding_error = _descriptor_binding_error()
        if binding_error:
            return None, f"cannot pin the integrity database: {binding_error}", None
        live = live_path.resolve(strict=True)
        backup = backup_path.resolve(strict=True)
        fd = os.open(backup, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            return None, "integrity database is not a regular file", None
        if os.path.samestat(os.lstat(live), before):
            return None, "integrity database is the live database; supply a separate backup", None
        if any(Path(f"{backup}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
            return None, "integrity database has sidecar files; it is not a standalone snapshot", None
        age = timedelta(seconds=max(0.0, datetime.now(timezone.utc).timestamp() - before.st_mtime))
        if age > _INTEGRITY_MAX_AGE:
            return None, f"integrity database is older than {_INTEGRITY_MAX_AGE}", None
        connection = sqlite3.connect(
            f"file:{quote(_descriptor_path(fd))}?mode=ro&immutable=1", uri=True, timeout=1
        )
        try:
            connection.execute("PRAGMA query_only=ON")
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            missing = [name for name in _REQUIRED_TABLES if name not in tables]
            if missing:
                return None, "integrity database is missing required tables: " + ", ".join(missing), None
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if live_user_version is not None and version != live_user_version:
                return None, (
                    f"integrity database schema user_version {version!r} differs from the "
                    f"live database's {live_user_version!r}"
                ), None
            result = [str(row[0]) for row in connection.execute("PRAGMA quick_check(1)")]
        finally:
            connection.close()
        after = os.fstat(fd)
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns,
        ):
            return None, "integrity database changed during the check", None
        captured = datetime.fromtimestamp(before.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return result, None, f"{backup.name} (last modified {captured}, {age.total_seconds() / 3600:.1f}h old)"
    except (OSError, sqlite3.Error, ValueError) as exc:
        return None, f"integrity check failed: {_error_detail(exc)}", None
    finally:
        if fd is not None:
            os.close(fd)


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def read_only_kv_snapshot(db_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read the kv table without creating or migrating a database."""
    try:
        with _snapshot_connection(db_path) as (connection, _path):
            if "kv" not in _tables(connection):
                return None, "database has no kv table"
            snapshot: dict[str, Any] = {}
            for key, raw_value in connection.execute("SELECT key, value FROM kv"):
                try:
                    snapshot[str(key)] = json.loads(raw_value)
                except (TypeError, json.JSONDecodeError):
                    return None, f"database contains invalid JSON for {key}"
        return snapshot, None
    except _SnapshotUnavailable as exc:
        return None, str(exc)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return None, f"read-only database inspection failed: {_error_detail(exc)}"


def read_only_state_snapshot(
    db_path: Path, integrity_db: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read every persisted record the live-BUY gates depend on, read-only."""
    try:
        checked_version = None
        if integrity_db is None:
            quick_check, integrity_source = None, None
            integrity_error = (
                "integrity not verified: the checker only intends to scan a backup; "
                "supply --integrity-db with a recent standalone backup"
            )
        else:
            with _snapshot_connection(db_path) as (connection, _):
                checked_version = connection.execute("PRAGMA user_version").fetchone()[0]
            quick_check, integrity_error, integrity_source = read_integrity_check(
                db_path, integrity_db, checked_version,
            )

        # A large backup scan can outlast the live heartbeat freshness window.
        with _snapshot_connection(db_path) as (connection, _):
            read_mode = "wal-snapshot" if connection.in_transaction else "immutable"
            connection.row_factory = sqlite3.Row
            missing = [name for name in _REQUIRED_TABLES if name not in _tables(connection)]
            if missing:
                return None, "database is missing required tables: " + ", ".join(missing)
            user_version = connection.execute("PRAGMA user_version").fetchone()[0]
            kv: dict[str, Any] = {}
            kv_corrupt: list[str] = []
            for row in connection.execute("SELECT key, value FROM kv"):
                try:
                    kv[str(row["key"])] = json.loads(row["value"])
                except (TypeError, json.JSONDecodeError):
                    kv_corrupt.append(str(row["key"]))
            placeholders = ",".join("?" for _ in _PENDING_INTENT_STATUSES)
            pending_intents = [
                dict(row) for row in connection.execute(
                    "SELECT client_order_id, symbol, side, status, recorded FROM order_intents "
                    f"WHERE mode='live' AND (status IN ({placeholders}) "
                    "OR (status='FILLED' AND recorded=0)) ORDER BY updated_at",
                    _PENDING_INTENT_STATUSES,
                )
            ]
            unresolved_intents = [
                dict(row) for row in connection.execute(
                    "SELECT i.client_order_id,i.symbol,i.side,i.status FROM order_intents i "
                    "LEFT JOIN fill_reconciliation r ON r.client_order_id=i.client_order_id "
                    "WHERE i.mode='live' AND (i.status IN ('SUBMITTING','UNKNOWN','NEW','PARTIALLY_FILLED') "
                    "OR (i.status='FILLED' AND i.recorded=0) OR r.client_order_id IS NULL "
                    "OR r.discrepancy IS NOT NULL OR r.stage NOT IN "
                    "('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED','CANCELED','EXPIRED',"
                    "'EXCHANGE_REJECTED','NOT_ON_EXCHANGE')) ORDER BY i.updated_at"
                )
            ]
            unresolved_intents.extend(
                dict(row) for row in connection.execute(
                    "SELECT o.client_order_id,o.symbol,o.side,'UNVERIFIED_RECORDED_ORDER' AS status "
                    "FROM orders o LEFT JOIN fill_reconciliation r ON r.client_order_id=o.client_order_id "
                    "WHERE o.mode='live' AND (o.client_order_id IS NULL OR o.client_order_id='' "
                    "OR r.client_order_id IS NULL OR r.mode IS NOT o.mode OR r.symbol IS NOT o.symbol OR r.side IS NOT o.side "
                    "OR r.discrepancy IS NOT NULL OR r.stage NOT IN "
                    "('FILLED_VERIFIED','PARTIAL_TERMINAL_VERIFIED')) ORDER BY o.id"
                )
            )
            reconciliation_states = [
                dict(row) for row in connection.execute(
                    "SELECT mode, symbol, status, reason FROM reconciliation_states "
                    "ORDER BY updated_at DESC"
                )
            ]
            live_positions = [
                dict(row) for row in connection.execute(
                    "SELECT symbol, mode, qty, entry_price, entry_ts FROM positions "
                    "WHERE mode='live' ORDER BY symbol"
                )
            ]
            fill_discrepancies = [
                dict(row) for row in connection.execute(
                    "SELECT client_order_id, symbol, discrepancy FROM fill_reconciliation "
                    "WHERE mode='live' AND discrepancy IS NOT NULL ORDER BY checked_at DESC"
                )
            ]
        if checked_version is not None and checked_version != user_version:
            quick_check, integrity_source = None, None
            integrity_error = "live database schema user_version changed during the integrity check"
        return {
            "read_mode": read_mode,
            "kv": kv,
            "kv_corrupt": kv_corrupt,
            "quick_check": quick_check,
            "integrity_error": integrity_error,
            "integrity_source": integrity_source,
            "user_version": user_version,
            "pending_intents": pending_intents,
            "unresolved_intents": unresolved_intents,
            "reconciliation_states": reconciliation_states,
            "live_positions": live_positions,
            "fill_discrepancies": fill_discrepancies,
        }, None
    except _SnapshotUnavailable as exc:
        return None, str(exc)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return None, f"read-only database inspection failed: {_error_detail(exc)}"


_CONTROL_FILE_SOURCE = "authoritative watchdog control file"
_UNREADABLE = "watchdog control state is unreadable"


def resolve_operator_control(
    path: Path, attestation_path: Path | None, *, now: float | None = None,
) -> tuple[str | None, str | None, str]:
    """(state, error, source) for the operator-control condition.

    A control file this process can read is authoritative. When it cannot be read
    (root-only directory), only a root-authored, fresh attestation is accepted; a
    value supplied any other way is never trusted. A readable file that disagrees
    with a valid attestation is UNKNOWN.
    """
    direct, direct_error = read_operator_control(path)
    current = time.time() if now is None else now
    attested, attestation_error = (
        (None, "no attestation path configured") if attestation_path is None
        else attestation.verify(attestation_path, now=current)
    )
    if direct is not None:
        if attested is not None and attested[0] != direct:
            return None, (
                f"root attestation says {attested[0]!r} but the control file says {direct!r}"
            ), _CONTROL_FILE_SOURCE
        return direct, None, _CONTROL_FILE_SOURCE
    if not (direct_error or "").startswith(_UNREADABLE):
        return None, direct_error, _CONTROL_FILE_SOURCE
    if attested is None:
        return None, f"{direct_error}; no valid root attestation ({attestation_error})", "none"
    return attested[0], None, (
        f"root attestation issued {max(0, int(current - attested[1]))}s ago; the control file "
        "itself was not readable by this process; advisory only, re-validated at the enable "
        "boundary by 'operator_control_attestation guard'"
    )


def read_operator_control(path: Path) -> tuple[str | None, str | None]:
    """Mirror scripts/watchdog_control.sh's strict state-file interpretation."""
    try:
        pending = Path(f"{path}.pending")
        if pending.exists() or pending.is_symlink():
            return None, "watchdog control transition is incomplete"
        if path.is_symlink() or not path.is_file():
            return None, "watchdog control state is missing or not a regular file"
        content = path.read_bytes()
    except OSError as exc:
        return None, f"{_UNREADABLE} ({_error_detail(exc)})"
    if content == b"allowed-v1\n":
        return "allowed", None
    if content == b"stopped-v1\n":
        return "stopped", None
    return None, "watchdog control state is invalid"


# ── Read-only exchange evidence (opt-in) ─────────────────────────────────


class _PrefetchedAccountClient:
    """Lets portfolio_snapshot value the exact account payload already fetched."""

    def __init__(self, client: Any, account: Any) -> None:
        self._client = client
        self._account = account

    async def account(self) -> Any:
        return self._account

    async def ticker_price(self, symbol: str) -> Any:
        return await self._client.ticker_price(symbol)


async def collect_exchange_evidence(client: Any, symbol_filters: Any = None) -> ExchangeEvidence:
    """Fetch account, prices, open orders and (optionally) the runtime's symbol
    filters (``app.exchange.filters.SymbolFilters``) through read-only calls."""
    from app.trading.portfolio import portfolio_snapshot

    evidence = ExchangeEvidence()
    try:
        evidence.account = await client.account()
    except Exception as exc:  # noqa: BLE001
        evidence.account_error = f"exchange account request failed ({type(exc).__name__})"
    else:
        try:
            evidence.portfolio = await portfolio_snapshot(
                client=_PrefetchedAccountClient(client, evidence.account), mode="live"
            )
        except ValueError as exc:
            evidence.portfolio_error = str(exc)
        except Exception as exc:  # noqa: BLE001
            evidence.portfolio_error = f"portfolio valuation failed ({type(exc).__name__})"
    try:
        evidence.open_orders = await client.open_orders()
    except Exception as exc:  # noqa: BLE001
        evidence.open_orders_error = f"open-orders request failed ({type(exc).__name__})"
    if symbol_filters is not None:
        try:
            await symbol_filters.load()
        except Exception as exc:  # noqa: BLE001
            evidence.filters_error = f"exchange symbol filters failed to load ({type(exc).__name__})"
        else:
            if symbol_filters.loaded is True:
                evidence.symbol_filters, evidence.filters_error = symbol_filters, None
            else:
                evidence.filters_error = "exchange symbol filters are unavailable"
    return evidence


# ── Classification ───────────────────────────────────────────────────────


def _text(value: Any, limit: int = 160) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _check_configuration(settings: Any) -> Check:
    blocked = []
    if not settings.live_mode:
        blocked.append("LIVE_MODE is false")
    if settings.paper_trading:
        blocked.append("PAPER_TRADING is true")
    if settings.dry_run:
        blocked.append("DRY_RUN is true")
    if not settings.live_buys_enabled:
        blocked.append("LIVE_BUYS_ENABLED is false")
    for name in ("binance_api_key", "binance_api_secret"):
        secret = getattr(settings, name, None)
        try:
            present = bool(secret.get_secret_value())
        except AttributeError:
            present = False
        if not present:
            blocked.append(f"{name.upper()} is not configured")
    if blocked:
        return Check("configuration", BLOCKED, "; ".join(blocked))
    return Check("configuration", READY, "live mode, live BUYs and exchange credentials configured")


def _check_database(snapshot: dict | None, error: str | None, service_state: str = "unknown") -> Check:
    if snapshot is None:
        return Check("database", UNKNOWN, error or "database state unavailable")
    problems = []
    integrity = snapshot.get("quick_check")
    if integrity is None:
        problems.append(snapshot.get("integrity_error") or "integrity not verified")
    elif integrity != ["ok"]:
        problems.append("PRAGMA quick_check on the integrity backup did not return ok: "
                        + _text("; ".join(integrity)))
    version = snapshot["user_version"]
    if not isinstance(version, int) or version > 1:
        problems.append(f"schema user_version {version!r} is newer than supported")
    if snapshot["kv_corrupt"]:
        problems.append("corrupt kv rows: " + ", ".join(sorted(snapshot["kv_corrupt"])))
    if snapshot.get("read_mode") == "immutable" and service_state != "inactive":
        problems.append(
            "live state was read with immutable=1 (no WAL snapshot) while the service is not "
            f"confirmed inactive (service {service_state}); SQLite assumes no concurrent writer "
            "and file identity/size/timestamp checks cannot prove the read was consistent"
        )
    if problems:
        return Check("database", UNKNOWN, "; ".join(problems))
    return Check("database", READY, (
        f"live state read via {snapshot.get('read_mode')} "
        + ("(consistent WAL snapshot)" if snapshot.get("read_mode") == "wal-snapshot"
           else "(immutable, service inactive, no change detected)")
        + "; quick_check ok on backup "
        f"{snapshot.get('integrity_source') or 'unknown'}, which establishes only that backup's "
        "page-level integrity at that time, not the current live database"
    ))


def _check_autopilot_state(kv: dict) -> Check:
    state = kv.get("autopilot_state")
    if not isinstance(state, dict):
        return Check("autopilot_state", UNKNOWN, "persisted autopilot state is missing or invalid")
    if not isinstance(state.get("running"), bool):
        return Check("autopilot_state", UNKNOWN, "persisted autopilot running flag is invalid")
    blocked = []
    if not state["running"]:
        blocked.append("persisted autopilot state is not running")
    if state.get("mode") != "live":
        blocked.append(f"persisted autopilot mode is {_text(state.get('mode'))!r}, not live")
    try:
        financial_decimal(state.get("starting_balance_usdt"), "starting equity", positive=True)
    except ValueError:
        blocked.append("portfolio baseline (starting_balance_usdt) is missing or invalid")
    if blocked:
        return Check("autopilot_state", BLOCKED, "; ".join(blocked))
    return Check("autopilot_state", READY, "persisted autopilot is running in live mode with a baseline")


def _check_halt(kv: dict, key: str) -> Check:
    name = f"halt:{key}"
    value = kv.get(key)
    if not isinstance(value, dict):
        return Check(name, UNKNOWN, f"{key} state is missing or not a record")
    if not isinstance(value.get("active"), bool):
        return Check(name, UNKNOWN, f"{key} active flag is missing or not boolean")
    if value["active"]:
        level = value.get("level")
        suffix = f" (level={_text(level)})" if level else ""
        return Check(
            name, BLOCKED,
            f"{key} is active{suffix}: {_text(value.get('reason') or 'no reason recorded')}",
        )
    return Check(name, READY, f"{key} is inactive")


def _check_failure_markers(kv: dict) -> Check:
    blocked, unknown = [], []
    for key in _OPTIONAL_MARKER_KEYS:
        if key not in kv:
            continue
        value = kv[key]
        if not isinstance(value, dict):
            unknown.append(f"{key} is not a record")
        elif "active" in value and not isinstance(value["active"], bool):
            unknown.append(f"{key} active flag is not boolean")
        elif value.get("active"):
            blocked.append(f"{key}: {_text(value.get('reason') or 'no reason recorded')}")
    if blocked:
        return Check("failure_markers", BLOCKED, "; ".join(blocked + unknown))
    if unknown:
        return Check("failure_markers", UNKNOWN, "; ".join(unknown))
    return Check("failure_markers", READY, "no failure marker is active")


def _check_entry_status(kv: dict) -> Check:
    status = kv.get("entry_status")
    if not isinstance(status, dict):
        return Check("entry_status", UNKNOWN, "entry status is missing or not a record")
    if not isinstance(status.get("entry_halted"), bool):
        return Check("entry_status", UNKNOWN, "entry_halted flag is missing or not boolean")
    if status["entry_halted"]:
        reasons = status.get("reasons")
        if not isinstance(reasons, list) or any(not isinstance(r, str) for r in reasons):
            return Check("entry_status", BLOCKED, "entries are disabled (reasons are invalid)")
        return Check(
            "entry_status", BLOCKED,
            "entries are disabled: " + (_text(", ".join(reasons)) or "no reason recorded"),
        )
    return Check("entry_status", READY, "entries are enabled")


def _check_reconciliation_records(snapshot: dict) -> Check:
    rows = snapshot["reconciliation_states"]
    if rows:
        listed = ", ".join(
            f"{row.get('mode')}/{row.get('symbol')} {row.get('status')}: {_text(row.get('reason'), 80)}"
            for row in rows[:5]
        )
        more = f" (+{len(rows) - 5} more)" if len(rows) > 5 else ""
        return Check("reconciliation_records", BLOCKED, f"{len(rows)} unresolved: {listed}{more}")
    return Check("reconciliation_records", READY, "no unresolved reconciliation records")


def _check_order_intents(snapshot: dict) -> Check:
    problems = []
    unknown_outcome = snapshot["kv"].get("order_outcome_unknown")
    if unknown_outcome:
        if isinstance(unknown_outcome, dict):
            problems.append(
                "order_outcome_unknown recorded for "
                f"{_text(unknown_outcome.get('symbol'))} {_text(unknown_outcome.get('side'))} "
                f"coid={_text(unknown_outcome.get('client_order_id'))}"
            )
        else:
            problems.append("order_outcome_unknown is recorded")
    intents = snapshot.get("unresolved_intents")
    if not isinstance(intents, list):
        return Check("order_intents", BLOCKED if problems else UNKNOWN,
                     "; ".join(problems + ["unresolved order intents unavailable"]))
    if intents:
        listed = ", ".join(
            f"{row.get('symbol')} {row.get('side')} {row.get('status')} coid={row.get('client_order_id')}"
            for row in intents[:5]
        )
        more = f" (+{len(intents) - 5} more)" if len(intents) > 5 else ""
        problems.append(f"{len(intents)} unresolved live order intent(s): {listed}{more}")
    if problems:
        return Check("order_intents", BLOCKED, "; ".join(problems))
    return Check("order_intents", READY, "no unknown or unresolved live order intents")


class HostProcessProbe:
    """Read-only process evidence for lock owners.

    ``os.kill(pid, 0)`` is the same existence probe the runtime uses
    (``app.storage.db._owner_is_alive``); signal 0 is never delivered. All other
    evidence comes from reading ``/proc``. Nothing is signalled, traced or changed.
    """

    def liveness(self, pid: int) -> str:
        if pid <= 0:
            return "error"
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "absent"
        except PermissionError:
            return "unsignalable"
        except OSError:
            return "error"
        return "alive"

    def pid_namespace(self, pid: int | None) -> str | None:
        try:
            return os.readlink(f"/proc/{'self' if pid is None else pid}/ns/pid")
        except OSError:
            return None

    def cmdline(self, pid: int) -> bytes | None:
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None

    def start_time(self, pid: int) -> float | None:
        """Process start as a Unix timestamp (/proc/<pid>/stat field 22 + btime)."""
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            ticks = int(fields[19])
            boot = next(
                int(line.split()[1])
                for line in Path("/proc/stat").read_text().splitlines()
                if line.startswith("btime ")
            )
            return boot + ticks / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, StopIteration):
            return None


# /proc start times have ~1s resolution (integer btime + clock ticks).
_PID_REUSE_TOLERANCE_SECONDS = 2.0
_SERVICE_CMDLINE_MARKER = b"app.main:app"


class _LockOwnerEvidence:
    """Answers "what would the runtime's liveness check conclude?" — or refuses.

    Lock records carry only a PID (no host, boot or start-time identity), so a
    PID observation is only meaningful in the runtime's own PID namespace. That
    is verified by requiring the operator-supplied service MainPID to be the live
    trading service in the checker's PID namespace (same namespace inode implies
    the same kernel, i.e. the same host). Without that, ownership is unverifiable.
    """

    def __init__(self, probe: Any, service_pid: int | None) -> None:
        self._probe = probe
        self._service_pid = service_pid
        self._view: tuple[bool, str] | None = None

    def runtime_view(self) -> tuple[bool, str]:
        if self._view is None:
            self._view = self._verify_runtime_view()
        return self._view

    def _verify_runtime_view(self) -> tuple[bool, str]:
        pid = self._service_pid
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False, "service PID not supplied (--service-pid), so lock-owner PIDs cannot be verified"
        try:
            if self._probe.liveness(pid) != "alive":
                return False, f"supplied service PID {pid} is not a live process visible to this checker"
            cmdline = self._probe.cmdline(pid)
            if not cmdline or _SERVICE_CMDLINE_MARKER not in cmdline:
                return False, f"supplied service PID {pid} is not the trading service"
            mine, theirs = self._probe.pid_namespace(None), self._probe.pid_namespace(pid)
        except Exception as exc:  # noqa: BLE001
            return False, f"process evidence unavailable ({type(exc).__name__})"
        if not mine or not theirs:
            return False, "PID namespace of the checker or service cannot be read"
        if mine != theirs:
            return False, "checker and service run in different PID namespaces; PID evidence is not comparable"
        return True, f"PID namespace shared with service PID {pid}"

    def classify(self, owner: str, acquired_at: float | None) -> tuple[str, str]:
        """Return (kind, description) for a well-formed owner string.

        kind: no_pid | unverified | absent | reused | active | unsignalable | error
        """
        prefix = owner.split("-", 1)[0]
        if not prefix.isdigit() or int(prefix) <= 0:
            return "no_pid", "owner has no verifiable PID"
        pid = int(prefix)
        verified, why = self.runtime_view()
        if not verified:
            return "unverified", f"owner PID {pid}: {why}"
        try:
            liveness = self._probe.liveness(pid)
            started = self._probe.start_time(pid) if liveness == "alive" else None
        except Exception as exc:  # noqa: BLE001
            return "error", f"owner PID {pid} could not be probed ({type(exc).__name__})"
        if liveness == "absent":
            return "absent", f"owner PID {pid} no longer exists in the service's PID namespace"
        if liveness == "unsignalable":
            return "unsignalable", f"owner PID {pid} exists but belongs to another user"
        if liveness != "alive":
            return "error", f"owner PID {pid} liveness could not be determined"
        if (
            started is not None and acquired_at is not None
            and started > acquired_at + _PID_REUSE_TOLERANCE_SECONDS
        ):
            return "reused", f"owner PID {pid} was reused by a process started after the lock was taken"
        who = "the running service" if pid == self._service_pid else f"live process PID {pid}"
        identity = "" if started is not None and acquired_at is not None else " (process start time unverified)"
        return "active", f"held by {who}{identity}"


def _reconciliation_lock_acquired_at(settings: Any, owner: str, expires: float | None) -> float | None:
    parts = owner.split("-")
    if len(parts) >= 4 and parts[1] == "reconciliation" and parts[-1].isdigit():
        return int(parts[-1]) / 1e9
    if expires is not None and len(parts) >= 3 and parts[1:3] == ["live", "buy"]:
        ttl = max(300, int(getattr(settings, "autopilot_tick_timeout_seconds", 50)) + 30)
        return expires - ttl
    return None


def _check_reconciliation_lock(kv: dict, settings: Any, evidence: _LockOwnerEvidence) -> Check:
    name = "reconciliation_lock"
    if _RECONCILIATION_LOCK_KEY not in kv:
        return Check(name, READY, "live BUY/reconciliation lock is free")
    lock = kv[_RECONCILIATION_LOCK_KEY]
    try:
        valid = (
            isinstance(lock, dict)
            and isinstance(lock.get("owner"), str)
            and bool(lock["owner"])
            and math.isfinite(float(lock.get("expires", 0)))
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        return Check(
            name, UNKNOWN,
            "live BUY/reconciliation lock record is malformed; the runtime fails closed and "
            "never takes it over (operator review required)",
        )
    owner = lock["owner"]
    expires = float(lock["expires"]) if "expires" in lock else None
    kind, why = evidence.classify(owner, _reconciliation_lock_acquired_at(settings, owner, expires))
    if kind == "absent":
        return Check(
            name, READY,
            f"stale lock: {why}; the runtime takes it over on the next acquisition",
        )
    if kind == "active":
        return Check(
            name, BLOCKED,
            f"verified active: {why} (reconciliation in progress or a retained unresolved BUY)",
        )
    if kind == "reused":
        return Check(
            name, BLOCKED,
            f"{why}; the runtime treats that PID as the live owner and will not take the lock "
            "over until it exits (operator review required)",
        )
    if kind == "unsignalable":
        return Check(name, BLOCKED, f"{why}; the runtime treats it as live and will not take the lock over")
    if kind == "no_pid":
        return Check(
            name, UNKNOWN,
            f"{why}; the runtime treats it as live and never takes the lock over (operator review required)",
        )
    return Check(name, UNKNOWN, f"lock ownership cannot be verified: {why}")


def _guard_created_at(guard: dict) -> float | None:
    try:
        created = datetime.fromisoformat(str(guard.get("created_at")))
    except (TypeError, ValueError):
        return None
    return created.timestamp() if created.tzinfo is not None else None


def _check_position_quarantine(kv: dict, evidence: _LockOwnerEvidence) -> Check:
    """Live managed-position guards. The runtime never auto-recovers one: a live
    owner keeps it busy, a dead owner makes the next acquisition quarantine it."""
    blocked, unknown = [], []
    for key in sorted(kv):
        if not key.startswith(_LIVE_POSITION_LOCK_PREFIX):
            continue
        symbol = key[len(_LIVE_POSITION_LOCK_PREFIX):]
        guard = kv[key]
        if not isinstance(guard, dict) or not isinstance(guard.get("quarantined"), bool):
            unknown.append(f"{symbol} guard record is malformed")
            continue
        if guard["quarantined"]:
            blocked.append(
                f"{symbol} quarantined: {_text(guard.get('quarantine_reason') or 'no reason recorded', 80)}"
            )
            continue
        try:
            well_formed = (
                isinstance(guard.get("owner"), str) and bool(guard["owner"])
                and math.isfinite(float(guard.get("expires", 0)))
            )
        except (TypeError, ValueError):
            well_formed = False
        if not well_formed:
            unknown.append(f"{symbol} guard metadata is malformed; the runtime fails closed for this position")
            continue
        operation = _text(guard.get("operation") or "unspecified operation", 40)
        kind, why = evidence.classify(guard["owner"], _guard_created_at(guard))
        if kind == "absent":
            blocked.append(
                f"{symbol} orphaned guard: {why}; the runtime will quarantine this position on its "
                "next acquisition (operator recovery required)"
            )
        elif kind == "active":
            blocked.append(f"{symbol} operation in progress ({operation}): {why}")
        elif kind == "reused":
            blocked.append(
                f"{symbol} guard: {why}; the runtime treats it as busy until that process exits, "
                "then quarantines the position"
            )
        elif kind == "unsignalable":
            blocked.append(f"{symbol} guard: {why}; the runtime treats it as busy")
        elif kind == "no_pid":
            unknown.append(f"{symbol} guard: {why}; the runtime treats it as busy indefinitely")
        else:
            unknown.append(
                f"{symbol} guard ownership cannot be verified ({why}); the runtime will either "
                "treat it as busy or quarantine the position"
            )
    if blocked:
        return Check("position_quarantine", BLOCKED, "; ".join(blocked + unknown))
    if unknown:
        return Check("position_quarantine", UNKNOWN, "; ".join(unknown))
    return Check("position_quarantine", READY, "no live position is quarantined or guarded")


def _check_fill_reconciliation(snapshot: dict) -> Check:
    problems = []
    rows = snapshot["fill_discrepancies"]
    if rows:
        listed = ", ".join(
            f"{row.get('symbol')} coid={row.get('client_order_id')}: {_text(row.get('discrepancy'), 60)}"
            for row in rows[:5]
        )
        problems.append(f"{len(rows)} unresolved fill discrepancy record(s): {listed}")
    summary = snapshot["kv"].get("fill_reconciliation_last_run")
    if summary is None:
        if problems:
            return Check("fill_reconciliation", BLOCKED, "; ".join(problems))
        return Check(
            "fill_reconciliation", READY,
            "no fill discrepancy records (no fill reconciliation run summary recorded)",
        )
    if not isinstance(summary, dict) or not isinstance(summary.get("discrepancies"), list):
        detail = "; ".join(problems + ["last fill reconciliation summary is malformed"])
        return Check("fill_reconciliation", BLOCKED if problems else UNKNOWN, detail)
    if summary["discrepancies"]:
        problems.append(
            f"last fill reconciliation reported {len(summary['discrepancies'])} discrepancy(ies)"
        )
    if problems:
        return Check("fill_reconciliation", BLOCKED, "; ".join(problems))
    return Check("fill_reconciliation", READY, "no outstanding fill discrepancies")


def _check_service_runtime(service_state: str) -> Check:
    if service_state == "active":
        return Check("service_runtime", READY, "service reported active (not proof of authorization)")
    if service_state == "unknown":
        return Check("service_runtime", UNKNOWN, "service state was not supplied (--service-state)")
    return Check(
        "service_runtime", UNKNOWN,
        f"service is {service_state}; in-process authorization cannot be verified while not running",
    )


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _check_risk_loop(settings: Any, kv: dict, service_state: str, now: datetime) -> Check:
    if service_state != "active":
        return Check(
            "risk_loop", UNKNOWN,
            "service is not reported active; risk-loop health cannot be verified",
        )
    status = kv.get("risk_loop_status")
    heartbeat_raw = kv.get("risk_loop_last_run")
    if not isinstance(status, dict) or not isinstance(status.get("success"), bool):
        return Check("risk_loop", UNKNOWN, "risk-loop status is missing or malformed")
    if not status["success"]:
        return Check("risk_loop", BLOCKED, "latest risk-loop iteration failed")
    if "risk_loop_last_run" not in kv:
        return Check("risk_loop", UNKNOWN, "risk-loop heartbeat is missing")
    heartbeat = _number(heartbeat_raw)
    if heartbeat is None or heartbeat <= 0:
        return Check("risk_loop", UNKNOWN, "risk-loop heartbeat is malformed")
    current = now.timestamp()
    if heartbeat - current > 60:
        return Check("risk_loop", UNKNOWN, "risk-loop heartbeat is in the future (clock or state contradiction)")
    max_age = max(60, int(getattr(settings, "risk_manager_loop_seconds", 15)) * 6)
    age = current - heartbeat
    if age > max_age:
        return Check("risk_loop", BLOCKED, f"risk-loop heartbeat is stale ({int(age)}s > {max_age}s)")
    return Check("risk_loop", READY, f"risk loop healthy; heartbeat {int(max(age, 0))}s old")


def _check_operator_control(
    control: str | None, control_error: str | None, source: str = _CONTROL_FILE_SOURCE,
) -> Check:
    if control == "allowed":
        return Check("operator_control", READY, f"watchdog operator control allows recovery (from {source})")
    if control == "stopped":
        return Check("operator_control", BLOCKED, f"operator stop is in force (intentional; from {source})")
    return Check("operator_control", UNKNOWN, control_error or "watchdog operator control state unavailable")


def _validated_positions(snapshot: dict | None) -> tuple[list[dict] | None, str | None]:
    if snapshot is None:
        return None, "database state unavailable"
    positions = snapshot["live_positions"]
    try:
        for position in positions:
            live_position_values(position)
    except ValueError as exc:
        return None, f"live position record is invalid: {exc}"
    return positions, None


def _position_caps(settings: Any) -> tuple[int, int]:
    """(lowest, highest) cap RiskManager.evaluate_entry can apply for LIVE entries;
    which one binds depends on aggressive mode, which this checker does not derive."""
    values = [settings.max_open_positions, settings.rollback_max_open_positions]
    if getattr(settings, "aggressive_mode_enabled", True):
        values.append(settings.aggressive_max_open_positions)
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in values):
        raise ValueError("position caps must be positive integers")
    max_open = values[0]
    caps = {min(value, max_open) for value in values[1:]}
    return min(caps), max(caps)


# Mirrors app.trading.reconcile.UNTRACKED_MIN_VALUE_USDT (importing reconcile would
# initialize storage); a test pins the two values together.
_UNTRACKED_MIN_VALUE_USDT = Decimal("5")


def _verified_exchange_view(
    evidence: ExchangeEvidence | None,
) -> tuple[dict[str, Decimal], dict[str, dict]] | None:
    """(total balances, holdings by asset) from a fully validated live snapshot, else None."""
    if evidence is None or evidence.account_error or evidence.portfolio_error:
        return None
    try:
        totals, _free = exchange_balance_maps(evidence.account)
        validate_live_snapshot(evidence.portfolio)
    except (TypeError, ValueError):
        return None
    if evidence.portfolio["all_balances"] != totals:
        return None
    return totals, {holding["asset"]: holding for holding in evidence.portfolio["holdings"]}


def _runtime_position_count(
    positions: list[dict], totals: dict[str, Decimal], holdings: dict[str, dict], symbol_filters: Any,
) -> tuple[list[str], list[str], list[str]]:
    """Apply autopilot._count_non_dust_positions' LIVE rules at inspection prices.

    Returns (counted, dust, unclassified). Where the runtime would raise (missing
    or zero balance, no price) or would silently treat a symbol with no exchange
    filter entry as dust, the position is left unclassified instead.
    """
    counted, dust, unclassified = [], [], []
    for position in positions:
        symbol = str(position["symbol"]).upper()
        base = symbol.removesuffix("USDT")
        qty = totals.get(base)
        if base == symbol or qty is None or qty <= 0:
            unclassified.append(f"{symbol} (no exchange balance)")
            continue
        holding = holdings.get(base)
        if holding is None:
            unclassified.append(f"{symbol} (no verified price)")
            continue
        price = holding["price_usdt"]
        if symbol_filters.diagnostics(symbol, qty, price).get("status") is None:
            unclassified.append(f"{symbol} (no exchange filter entry; the runtime would treat it as dust)")
            continue
        rounded = symbol_filters.round_qty(symbol, qty)
        if rounded > 0 and symbol_filters.meets_min(symbol, rounded, price):
            counted.append(symbol)
        else:
            dust.append(symbol)
    return counted, dust, unclassified


def _check_position_limits(
    settings: Any,
    positions: list[dict] | None,
    error: str | None,
    snapshot: dict | None,
    evidence: ExchangeEvidence | None,
) -> Check:
    name = "position_limits"
    try:
        low, high = _position_caps(settings)
    except (AttributeError, TypeError, ValueError):
        return Check(name, UNKNOWN, "position cap configuration is missing or invalid")
    if positions is None or snapshot is None:
        return Check(name, UNKNOWN, error or "live positions unavailable")
    symbols = [str(position["symbol"]).upper() for position in positions]
    if len(set(symbols)) != len(symbols):
        return Check(name, UNKNOWN, "duplicate live position records for the same symbol")
    tracked = set(symbols)

    pending = {
        str(intent.get("symbol")).upper() for intent in snapshot["pending_intents"]
        if str(intent.get("side")).upper() == "BUY"
    }
    orders = evidence.open_orders if evidence is not None else None
    if isinstance(orders, list):
        pending |= {
            str(order.get("symbol")).upper() for order in orders
            if isinstance(order, dict) and str(order.get("side")).upper() == "BUY"
        }
    pending -= tracked

    notes: list[str] = []
    view = _verified_exchange_view(evidence)
    symbol_filters = evidence.symbol_filters if evidence is not None else None
    if view is not None and symbol_filters is not None:
        try:
            counted, dust, unclassified = _runtime_position_count(positions, *view, symbol_filters)
        except Exception as exc:  # noqa: BLE001
            return Check(name, UNKNOWN, f"position count could not be computed ({type(exc).__name__})")
        lower, upper = len(counted), len(counted) + len(unclassified)
        if dust:
            notes.append("dust (below LOT_SIZE/minimum notional, not counted): " + ", ".join(dust))
        if unclassified:
            notes.append("cannot classify: " + ", ".join(unclassified))
    else:
        lower, upper = 0, len(positions)
        if evidence is None:
            why = "exchange state not verified (run with --verify-exchange)"
        elif view is None:
            why = "exchange balances/prices are unverified"
        else:
            why = evidence.filters_error or "exchange symbol filters are unavailable"
        notes.append(f"dust exclusion not verified: {why}")
    if pending:
        upper += len(pending)
        notes.append("pending BUY entries not yet recorded as positions: " + ", ".join(sorted(pending)))

    count = str(lower) if lower == upper else f"{lower}-{upper}"
    suffix = ("; " + "; ".join(notes)) if notes else ""
    if upper < low:
        return Check(name, READY, f"{count} countable live position(s), below cap {low}{suffix}")
    if lower >= high:
        return Check(
            name, BLOCKED,
            f"{lower} non-dust live position(s) reach the position cap ({high}); new-symbol "
            f"entries are rejected (pyramid adds to held symbols are not capped){suffix}",
        )
    reasons = list(notes)
    if low != high:
        reasons.append(f"cap is {low} or {high} depending on aggressive mode")
    return Check(
        name, UNKNOWN,
        f"{count} countable live position(s) against cap {low if low == high else f'{low}/{high}'}; "
        + "; ".join(reasons),
    )


def _check_position_balances(
    positions: list[dict],
    totals: dict[str, Decimal],
    view: tuple[dict[str, Decimal], dict[str, dict]] | None,
) -> Check:
    """Local live positions vs exchange holdings, in both directions.

    Untracked holdings use reconciliation's own rule: a non-stablecoin holding
    worth at least UNTRACKED_MIN_VALUE_USDT is marked unresolved and halts LIVE.
    """
    from app.exchange.symbols import _is_stable_pair

    name = "exchange_position_balances"
    problems = []
    missing = [
        position["symbol"] for position in positions
        if totals.get(str(position["symbol"]).removesuffix("USDT"), Decimal("0")) <= 0
    ]
    if missing:
        problems.append("local live position(s) without an exchange balance: " + ", ".join(missing))
    if view is None:
        if problems:
            return Check(name, BLOCKED, "; ".join(problems))
        return Check(
            name, UNKNOWN,
            "untracked exchange holdings cannot be checked without a validated portfolio snapshot",
        )
    tracked = {str(position["symbol"]).upper().removesuffix("USDT") for position in positions}
    untracked = sorted(
        f"{asset}USDT" for asset, holding in view[1].items()
        if asset not in tracked
        and not _is_stable_pair(f"{asset}USDT")
        and holding["value_usdt"] >= _UNTRACKED_MIN_VALUE_USDT
    )
    if untracked:
        problems.append(
            "untracked exchange holding(s) worth at least "
            f"{_UNTRACKED_MIN_VALUE_USDT} USDT (reconciliation marks these unresolved and halts LIVE): "
            + ", ".join(untracked)
        )
    if problems:
        return Check(name, BLOCKED, "; ".join(problems))
    return Check(
        name, READY,
        "every local live position has an exchange balance and no meaningful holding is untracked",
    )


def _exchange_checks(
    settings: Any,
    evidence: ExchangeEvidence | None,
    positions: list[dict] | None,
    positions_error: str | None,
) -> list[Check]:
    names = ("financial_snapshot", "available_funds", "exchange_position_balances", "open_orders")
    if evidence is None:
        return [
            Check(name, UNKNOWN, "exchange state not verified (run with --verify-exchange)")
            for name in names
        ]

    totals: dict[str, Decimal] | None = None
    equity = usdt_free = None
    if evidence.account_error:
        financial = Check("financial_snapshot", UNKNOWN, evidence.account_error)
    else:
        try:
            totals, _free = exchange_balance_maps(evidence.account)
        except ValueError as exc:
            financial = Check(
                "financial_snapshot", UNKNOWN,
                f"exchange balances are malformed or non-finite: {exc}",
            )
        else:
            if "USDT" not in totals:
                financial = Check(
                    "financial_snapshot", BLOCKED, "USDT balance is missing from the exchange account"
                )
            elif evidence.portfolio_error:
                financial = Check(
                    "financial_snapshot", UNKNOWN,
                    f"live portfolio snapshot failed validation: {_text(evidence.portfolio_error)}",
                )
            else:
                try:
                    equity, usdt_free, _ = validate_live_snapshot(evidence.portfolio)
                except ValueError as exc:
                    financial = Check(
                        "financial_snapshot", UNKNOWN,
                        f"live portfolio snapshot failed validation: {exc}",
                    )
                else:
                    financial = Check(
                        "financial_snapshot", READY,
                        "exchange balances are complete, finite and fully priced",
                    )

    if financial.status != READY:
        funds = Check("available_funds", UNKNOWN, "requires a verified financial snapshot")
    else:
        blocked = []
        if evidence.portfolio["can_trade"] is not True:
            blocked.append("exchange account cannot trade")
        if equity <= 0:
            blocked.append("portfolio equity is zero")
        if usdt_free <= 0:
            blocked.append("no free USDT is available")
        if equity > 0:
            exposure = float((equity - usdt_free) / equity)
            cap = float(settings.max_long_exposure_pct)
            if exposure >= cap:
                blocked.append(f"long exposure {exposure:.2%} is at or above cap {cap:.2%}")
        funds = (
            Check("available_funds", BLOCKED, "; ".join(blocked))
            if blocked else
            Check("available_funds", READY, "account can trade with free USDT below the exposure cap")
        )

    if totals is None:
        balances = Check("exchange_position_balances", UNKNOWN, "requires valid exchange balances")
    elif positions is None:
        balances = Check("exchange_position_balances", UNKNOWN, positions_error or "live positions unavailable")
    else:
        balances = _check_position_balances(positions, totals, _verified_exchange_view(evidence))

    orders = evidence.open_orders
    if evidence.open_orders_error:
        open_orders = Check("open_orders", UNKNOWN, evidence.open_orders_error)
    elif not isinstance(orders, list) or any(not isinstance(order, dict) for order in orders):
        open_orders = Check("open_orders", UNKNOWN, "open-orders response is malformed")
    elif positions is None:
        open_orders = Check("open_orders", UNKNOWN, positions_error or "live positions unavailable")
    else:
        try:
            _expected, unexpected, missing_stops = classify_open_orders(
                orders, positions, settings,
                exchange_balances=totals, symbol_filters=evidence.symbol_filters,
            )
        except Exception as exc:  # noqa: BLE001
            open_orders = Check("open_orders", UNKNOWN, f"open orders could not be classified ({type(exc).__name__})")
        else:
            problems = []
            if unexpected:
                symbols = sorted({str(order.get("symbol")) for order in unexpected})
                problems.append(
                    f"{len(unexpected)} unexpected open order(s) on {', '.join(symbols)}"
                )
            if missing_stops:
                problems.append(f"{len(missing_stops)} expected protective stop(s) missing or inactive")
            open_orders = (
                Check("open_orders", BLOCKED, "; ".join(problems))
                if problems else
                Check("open_orders", READY, f"{len(orders)} open order(s), all expected protective stops")
            )
    return [financial, funds, balances, open_orders]


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def entry_signal_blockers(settings: Any, scan: Any, *, now: datetime | None = None) -> list[str]:
    """Strategy/signal conditions from the latest scan (informational only)."""
    blockers: list[str] = []
    if not isinstance(scan, dict) or not scan:
        return ["no persisted ProfitStream scan"]
    current_time = now or datetime.now(timezone.utc)
    raw_timestamp = scan.get("timestamp")
    try:
        scan_time = datetime.fromisoformat(str(raw_timestamp))
        if scan_time.tzinfo is None:
            scan_time = scan_time.replace(tzinfo=timezone.utc)
        if current_time - scan_time > _SCAN_MAX_AGE:
            blockers.append(f"ProfitStream scan is stale ({raw_timestamp})")
    except (TypeError, ValueError):
        blockers.append("ProfitStream scan timestamp is missing or invalid")

    actions = scan.get("actions")
    if not isinstance(actions, dict):
        blockers.append("latest scan actions are unavailable or invalid")
        actions = {}
    buy_actions = _integer(actions.get("BUY", 0))
    if buy_actions is None or buy_actions < 0:
        blockers.append("latest scan BUY action count is invalid")
        buy_actions = 0
    qualified_buy_candidates = scan.get("qualified_buy_candidates")
    threshold = _integer(scan.get("score_threshold", settings.profitstream_score_threshold))
    highest_score = _integer(scan.get("highest_score", 0))
    if threshold is None or threshold < 0:
        blockers.append("latest scan score threshold is invalid")
        threshold = settings.profitstream_score_threshold
    if highest_score is None or highest_score < 0:
        blockers.append("latest scan highest score is invalid")
        highest_score = 0
    if buy_actions == 0:
        blockers.append("latest ProfitStream scan produced no BUY actions")
    if qualified_buy_candidates is None:
        blockers.append("latest scan does not record score-qualified BUY candidates")
    else:
        qualified_count = _integer(qualified_buy_candidates)
        if qualified_count is None or qualified_count < 0:
            blockers.append("latest scan qualified BUY candidate count is invalid")
        elif qualified_count == 0:
            blockers.append("no BUY candidate passed the runner score threshold")
    if highest_score < threshold:
        blockers.append(f"highest scan score {highest_score} is below threshold {threshold}")
    if settings.market_regime_gate_enabled and scan.get("market_allowed") is not True:
        blockers.append("BTC market-regime gate is not allowing entries")
    if settings.breadth_gate_enabled:
        breadth = scan.get("breadth")
        if not isinstance(breadth, dict) or breadth.get("allowed") is not True:
            blockers.append("alt-market breadth gate is not allowing entries")
    return blockers


def evaluate_readiness(
    settings: Any,
    snapshot: dict[str, Any] | None,
    *,
    snapshot_error: str | None = None,
    service_state: str = "unknown",
    operator_control: str | None = None,
    operator_control_error: str | None = None,
    operator_control_source: str = _CONTROL_FILE_SOURCE,
    exchange: ExchangeEvidence | None = None,
    now: datetime | None = None,
    service_pid: int | None = None,
    process_probe: Any = None,
) -> ReadinessReport:
    """Classify every mandatory live-BUY safety condition; never mutates state."""
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    if service_state not in _SERVICE_STATES:
        service_state = "unknown"

    checks = [_check_configuration(settings), _check_database(snapshot, snapshot_error, service_state)]
    db_checks = (
        "autopilot_state", "halt:drawdown_halt", "halt:emergency_halt", "halt:tick_protection",
        "failure_markers", "entry_status", "reconciliation_records", "order_intents",
        "reconciliation_lock", "position_quarantine", "fill_reconciliation",
    )
    if snapshot is None:
        unavailable = snapshot_error or "database state unavailable"
        checks.extend(Check(name, UNKNOWN, unavailable) for name in db_checks)
        kv: dict = {}
    else:
        kv = snapshot["kv"]
        checks.append(_check_autopilot_state(kv))
        checks.extend(_check_halt(kv, key) for key in _FINAL_GATE_KEYS)
        checks.append(_check_failure_markers(kv))
        checks.append(_check_entry_status(kv))
        checks.append(_check_reconciliation_records(snapshot))
        checks.append(_check_order_intents(snapshot))
        lock_evidence = _LockOwnerEvidence(process_probe or HostProcessProbe(), service_pid)
        checks.append(_check_reconciliation_lock(kv, settings, lock_evidence))
        checks.append(_check_position_quarantine(kv, lock_evidence))
        checks.append(_check_fill_reconciliation(snapshot))

    checks.append(_check_service_runtime(service_state))
    if snapshot is None:
        checks.append(Check("risk_loop", UNKNOWN, snapshot_error or "database state unavailable"))
    else:
        checks.append(_check_risk_loop(settings, kv, service_state, current_time))
    checks.append(_check_operator_control(operator_control, operator_control_error, operator_control_source))

    positions, positions_error = _validated_positions(snapshot)
    checks.append(_check_position_limits(settings, positions, positions_error, snapshot, exchange))
    checks.extend(_exchange_checks(settings, exchange, positions, positions_error))

    return ReadinessReport(
        checks=checks,
        service_state=service_state,
        operator_control=operator_control or UNKNOWN,
        entry_signal=(
            entry_signal_blockers(settings, kv.get("profitstream_scan"), now=current_time)
            if snapshot is not None else ["database state unavailable"]
        ),
    )


def render_report(report: ReadinessReport) -> str:
    lines = [
        f"LIVE BUY authorization readiness: {report.authorization}",
        f"Service runtime: {report.service}",
        f"Operator control: {report.operator_control}",
        f"Operational recovery: {report.recovery}",
        "Mandatory conditions:",
    ]
    lines.extend(f"  [{check.status}] {check.name}: {check.detail}" for check in report.checks)
    lines.append("Entry signal conditions (informational; not part of authorization):")
    if report.entry_signal:
        lines.extend(f"  - {item}" for item in report.entry_signal)
    else:
        lines.append("  - latest scan reports an eligible BUY candidate")
    lines.append(
        "This read-only report does not start, resume, or authorize trading. READY means "
        "no known safety blocker was found at inspection time; the final submission gate "
        "still applies and no signal or fill is implied."
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--service-state", choices=_SERVICE_STATES, default="unknown",
        help="systemctl is-active result for crypto-bot.service (not queried by this tool)",
    )
    parser.add_argument(
        "--service-pid", type=int, default=None,
        help="MainPID of crypto-bot.service (systemctl show -p MainPID --value); only used to "
             "verify lock-owner PIDs in the service's PID namespace, never signalled",
    )
    parser.add_argument(
        "--watchdog-control-file", type=Path,
        default=Path(os.environ.get("WATCHDOG_CONTROL_STATE_FILE") or _DEFAULT_CONTROL_FILE),
    )
    parser.add_argument(
        "--integrity-db", type=Path, default=None,
        help="recent standalone backup of the trading DB on which quick_check(1) is run; "
             "requires a trusted, stable path; the live database is not intentionally scanned",
    )
    parser.add_argument(
        "--operator-control-attestation", type=Path, default=attestation.DEFAULT_ATTESTATION,
        help="root-issued attestation (python3 -m scripts.operator_control_attestation issue) used "
             "only when the root-only control file is unreadable; it must be root-owned, not "
             "writable by others, and under 60s old",
    )
    parser.add_argument(
        "--verify-exchange", action="store_true",
        help="fetch account balances, prices and open orders read-only from Binance.US",
    )
    args = parser.parse_args([] if argv is None else argv)

    try:
        settings = get_settings()
    except Exception as exc:  # noqa: BLE001
        print(f"LIVE BUY authorization readiness: {UNKNOWN} (settings unavailable: {type(exc).__name__})")
        return 2

    snapshot, error = read_only_state_snapshot(settings.trading_database_path, args.integrity_db)
    control, control_error, control_source = resolve_operator_control(
        args.watchdog_control_file, args.operator_control_attestation,
    )
    exchange = None
    if args.verify_exchange:
        from app.exchange import BinanceUSClient

        from app.exchange.filters import SymbolFilters

        exchange = asyncio.run(collect_exchange_evidence(BinanceUSClient(settings), SymbolFilters()))

    report = evaluate_readiness(
        settings,
        snapshot,
        snapshot_error=error,
        service_state=args.service_state,
        operator_control=control,
        operator_control_error=control_error,
        operator_control_source=control_source,
        exchange=exchange,
        service_pid=args.service_pid,
    )
    print(render_report(report))
    return {READY: 0, BLOCKED: 1}.get(report.authorization, 2)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
