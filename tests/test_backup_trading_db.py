from __future__ import annotations

import shutil
import sqlite3
import os
import urllib.parse
from contextlib import contextmanager

import pytest
from scripts import check_live_buy_readiness as readiness

from scripts.backup_trading_db import (
    BackupError,
    BackupStalled,
    BackupTimeout,
    _BackupProgress,
    backup_database,
    validate_destination,
    run_supervised_backup,
)


@pytest.mark.parametrize("method", [backup_database, run_supervised_backup])
@pytest.mark.parametrize("alias", ["source", "hardlink", "wal", "shm", "journal"])
def test_backup_refuses_source_or_sidecar_destination(tmp_path, method, alias):
    source = tmp_path / "trading.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE kv(key TEXT)")
        connection.execute("INSERT INTO kv VALUES ('preserved')")
    if alias == "source":
        destination = source
    elif alias == "hardlink":
        destination = tmp_path / "alias.db"
        os.link(source, destination)
    else:
        destination = tmp_path / f"trading.db-{alias}"
    before = source.read_bytes()
    with pytest.raises(BackupError, match="aliases"):
        method(source, destination)
    assert source.read_bytes() == before


@pytest.mark.parametrize("method", [backup_database, run_supervised_backup])
def test_backup_refuses_temporary_file_alias_and_preserves_existing_file(tmp_path, method):
    source = tmp_path / "source.db.tmp"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE kv(key TEXT)")
    before = source.read_bytes()
    with pytest.raises(BackupError, match="aliases"):
        method(source, tmp_path / "source.db")
    assert source.read_bytes() == before

    destination = tmp_path / "backup.db"
    temporary = tmp_path / "backup.db.tmp"
    temporary.write_bytes(b"operator data")
    with pytest.raises(BackupError, match="already exists"):
        method(source, destination)
    assert temporary.read_bytes() == b"operator data"


def test_backup_does_not_overwrite_temporary_file_created_during_snapshot(tmp_path, monkeypatch):
    import scripts.backup_trading_db as backup_module

    source, destination = tmp_path / "source.db", tmp_path / "backup.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE kv(key TEXT)")
    temporary = tmp_path / "backup.db.tmp"
    snapshot = backup_module._snapshot_connection

    @contextmanager
    def competing_snapshot(*args, **kwargs):
        with snapshot(*args, **kwargs) as result:
            temporary.write_bytes(b"operator data")
            yield result

    monkeypatch.setattr(backup_module, "_snapshot_connection", competing_snapshot)
    with pytest.raises(FileExistsError):
        backup_database(source, destination)
    assert temporary.read_bytes() == b"operator data"
    assert not destination.exists()


def test_backup_database_creates_verified_atomic_destination(tmp_path):
    source = tmp_path / "source.db"
    destination = tmp_path / "backup.db"
    connection = sqlite3.connect(source)
    connection.executescript(
        "CREATE TABLE positions (symbol TEXT);"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY);"
        "CREATE TABLE order_intents (id INTEGER PRIMARY KEY);"
        "CREATE TABLE closed_trades (id INTEGER PRIMARY KEY);"
        "CREATE TABLE kv (key TEXT PRIMARY KEY);"
        "INSERT INTO positions VALUES ('BTCUSDT');"
        "INSERT INTO orders DEFAULT VALUES;"
        "INSERT INTO kv VALUES ('x');"
    )
    connection.commit()
    connection.close()

    result = backup_database(source, destination, timeout=5, max_seconds=30)

    assert destination.exists()
    assert result["source_integrity"] is None
    assert "not scanned" in result["source_integrity_note"]
    assert result["destination_integrity"] == "ok"
    assert result["counts"] == {
        "positions": 1,
        "orders": 1,
        "order_intents": 0,
        "closed_trades": 0,
        "kv": 1,
    }
    assert (tmp_path / "backup.db.tmp").exists() is False


def test_backup_does_not_promote_database_substituted_during_source_open(monkeypatch, tmp_path):
    original_directory = tmp_path / "live"
    replacement_directory = tmp_path / "replacement"
    held_directory = tmp_path / "original-held"
    displaced_directory = tmp_path / "replacement-held"
    original_directory.mkdir()
    replacement_directory.mkdir()
    source = original_directory / "trading.db"
    replacement = replacement_directory / "trading.db"
    destination = tmp_path / "backup.db"
    for path, marker in ((source, "validated"), (replacement, "substituted")):
        with sqlite3.connect(path) as connection:
            connection.executescript(
                "CREATE TABLE positions(symbol TEXT);"
                "CREATE TABLE orders(id INTEGER PRIMARY KEY);"
                "CREATE TABLE order_intents(id INTEGER PRIMARY KEY);"
                "CREATE TABLE closed_trades(id INTEGER PRIMARY KEY);"
                "CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT);"
            )
            connection.execute("INSERT INTO kv VALUES('source',?)", (marker,))
    original_identity = os.stat(source).st_ino
    replacement_identity = os.stat(replacement).st_ino
    real_connect = readiness._SQLITE_CONNECT
    opened_identity = None
    sqlite_target_identity = None
    substituted = False

    def swap_during_connect(target, *args, **kwargs):
        nonlocal opened_identity, sqlite_target_identity, substituted
        if not substituted:
            substituted = True
            os.rename(original_directory, held_directory)
            os.rename(replacement_directory, original_directory)
            opened_identity = os.stat(source).st_ino
            target_path = urllib.parse.unquote(urllib.parse.urlsplit(str(target)).path)
            sqlite_target_identity = os.stat(target_path).st_ino
            connection = real_connect(target, *args, **kwargs)
            os.rename(original_directory, displaced_directory)
            os.rename(held_directory, original_directory)
            return connection
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr("scripts.backup_trading_db.sqlite3.connect", swap_during_connect)

    result = backup_database(source, destination, timeout=5, max_seconds=30)

    with sqlite3.connect(destination) as backup:
        copied_marker = backup.execute("SELECT value FROM kv WHERE key='source'").fetchone()[0]
    assert result["status"] == "OK"
    assert copied_marker == "validated"
    assert opened_identity == replacement_identity
    assert sqlite_target_identity == original_identity


@pytest.mark.parametrize("reject_backup_scan", [False, True])
def test_integrity_scans_only_the_backup_and_failure_prevents_promotion(
    tmp_path, monkeypatch, reject_backup_scan,
):
    from urllib.parse import unquote
    import scripts.backup_trading_db as backup_module

    source, destination = tmp_path / "source.db", tmp_path / "backup.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE kv (key TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO kv VALUES ('saved')")
    destination.write_bytes(b"previous backup")
    connect = sqlite3.connect
    scans = []

    def guarded_connect(target, *args, **kwargs):
        path = unquote(str(target).removeprefix("file:").split("?", 1)[0])
        connection = connect(target, *args, **kwargs)

        def authorize(action, pragma, _argument, _database, _trigger):
            if action == sqlite3.SQLITE_PRAGMA and pragma in ("quick_check", "integrity_check"):
                scans.append(path)
                if path == str(source) or reject_backup_scan:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorize)
        return connection

    monkeypatch.setattr(backup_module.sqlite3, "connect", guarded_connect)
    if reject_backup_scan:
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            backup_database(source, destination, timeout=5, max_seconds=30)
        assert destination.read_bytes() == b"previous backup"
    else:
        result = backup_database(source, destination, timeout=5, max_seconds=30)
        assert result["destination_integrity"] == "ok"
        assert result["counts"] == {"kv": 1}
    assert scans == [str(tmp_path / "backup.db.tmp")]
    assert not (tmp_path / "backup.db.tmp").exists()


def test_backup_can_be_restored_and_reopened_by_storage(tmp_path):
    source = tmp_path / "restore-source.db"
    backup = tmp_path / "restore-backup.db"
    restored = tmp_path / "restored" / "trading.db"

    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(
        "CREATE TABLE positions (symbol TEXT, mode TEXT, qty REAL, entry_price REAL, entry_ts TEXT, agents TEXT);"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, ts TEXT, mode TEXT, symbol TEXT, side TEXT, qty REAL, price REAL, fee REAL);"
        "CREATE TABLE order_intents (id INTEGER PRIMARY KEY, client_order_id TEXT);"
        "CREATE TABLE closed_trades (id INTEGER PRIMARY KEY, mode TEXT, symbol TEXT);"
        "CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);"
        "INSERT INTO positions VALUES ('SOLUSDT','live',1,100,'2026-01-01','[]');"
        "INSERT INTO orders(ts,mode,symbol,side,qty,price,fee) VALUES ('2026-01-01','live','SOLUSDT','BUY',1,100,0);"
        "INSERT INTO closed_trades(mode,symbol) VALUES ('live','BTCUSDT');"
        "INSERT INTO kv VALUES ('test','ok');"
    )
    connection.commit()
    connection.close()

    result = backup_database(source, backup, timeout=5, max_seconds=30)
    restored.parent.mkdir(parents=True)
    shutil.copy2(backup, restored)

    with sqlite3.connect(f"file:{restored}?mode=ro", uri=True) as restored_db:
        assert restored_db.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        assert restored_db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1
        assert restored_db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
        assert restored_db.execute("SELECT COUNT(*) FROM closed_trades").fetchone()[0] == 1

    assert len(result["sha256"]) == 64


def test_backup_database_wal_active_writes_and_sha256(tmp_path):
    source = tmp_path / "wal-source.db"
    destination = tmp_path / "wal-backup.db"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(
        "CREATE TABLE positions (symbol TEXT);"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY);"
        "CREATE TABLE order_intents (id INTEGER PRIMARY KEY);"
        "CREATE TABLE closed_trades (id INTEGER PRIMARY KEY);"
        "CREATE TABLE kv (key TEXT PRIMARY KEY);"
    )
    connection.commit()
    connection.execute("INSERT INTO kv VALUES ('before')")
    connection.commit()

    result = backup_database(source, destination, timeout=5, max_seconds=30)

    connection.execute("INSERT INTO kv VALUES ('after')")
    connection.commit()

    with sqlite3.connect(f"file:{destination}?mode=ro", uri=True) as backup:
        assert backup.execute("PRAGMA journal_mode").fetchone()[0] in {"delete", "wal"}
        assert backup.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        assert backup.execute("SELECT COUNT(*) FROM kv").fetchone()[0] >= 1
    assert len(result["sha256"]) == 64
    connection.close()


def test_backup_allows_legitimate_live_write_count_drift(tmp_path):
    source = tmp_path / "drift-source.db"
    destination = tmp_path / "drift-backup.db"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(
        "CREATE TABLE positions (symbol TEXT);"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY);"
        "CREATE TABLE order_intents (id INTEGER PRIMARY KEY);"
        "CREATE TABLE closed_trades (id INTEGER PRIMARY KEY);"
        "CREATE TABLE kv (key TEXT PRIMARY KEY);"
        "INSERT INTO kv VALUES ('before');"
    )
    connection.commit()

    result = backup_database(source, destination, timeout=5, max_seconds=30)

    connection.execute("INSERT INTO kv VALUES ('after')")
    connection.commit()

    assert result["destination_integrity"] == "ok"
    assert destination.exists()
    assert (tmp_path / "drift-backup.db.tmp").exists() is False
    connection.close()


def test_backup_database_timeout_and_cleanup(tmp_path):
    source = tmp_path / "timeout-source.db"
    destination = tmp_path / "timeout-backup.db"
    connection = sqlite3.connect(source)
    connection.executescript(
        "CREATE TABLE positions (symbol TEXT);"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY);"
        "CREATE TABLE order_intents (id INTEGER PRIMARY KEY);"
        "CREATE TABLE closed_trades (id INTEGER PRIMARY KEY);"
        "CREATE TABLE kv (key TEXT PRIMARY KEY);"
    )
    connection.commit()

    try:
        backup_database(source, destination, timeout=0.01, max_seconds=1e-9)
    except BackupError:
        pass
    else:
        raise AssertionError("excessively short max_seconds must fail")
    assert not (tmp_path / "timeout-backup.db.tmp").exists()
    assert not destination.exists()
    connection.close()


def test_failed_backup_preserves_existing_valid_destination(tmp_path):
    source = tmp_path / "missing.db"
    destination = tmp_path / "valid-backup.db"
    destination.write_bytes(b"existing-valid-placeholder")

    try:
        backup_database(source, destination)
    except BackupError:
        pass
    else:
        raise AssertionError("missing source must fail")
    assert destination.read_bytes() == b"existing-valid-placeholder"


def test_progress_tracker_distinguishes_reset_from_forward_progress():
    tracker = _BackupProgress(max_seconds=30, stall_seconds=300)
    tracker.observe(0, 60, 100)
    assert tracker.pages_copied == 40
    tracker.observe(0, 90, 100)
    assert tracker.progress_resets == 1
    assert tracker.pages_copied == 10
    assert tracker.max_pages_copied == 40


def test_progress_tracker_direct_deadline_check():
    tracker = _BackupProgress(max_seconds=1e-9, stall_seconds=300)
    try:
        tracker.check_deadline()
    except BackupTimeout:
        pass
    else:
        raise AssertionError("direct deadline check must fail")


def test_progress_tracker_deadline():
    tracker = _BackupProgress(max_seconds=1e-9, stall_seconds=300)
    try:
        tracker.observe(0, 90, 100)
    except BackupTimeout:
        pass
    else:
        raise AssertionError("deadline must interrupt progress observation")


def test_progress_tracker_stall():
    import time
    tracker = _BackupProgress(max_seconds=30, stall_seconds=1e-9)
    tracker.observe(0, 90, 100)
    time.sleep(0.01)
    try:
        tracker.observe(0, 90, 100)
    except BackupStalled:
        pass
    else:
        raise AssertionError("stall must be detected")


def test_progress_tracker_busy_and_locked_observations():
    tracker = _BackupProgress(max_seconds=30, stall_seconds=300)
    tracker.observe(sqlite3.SQLITE_BUSY, 100, 100)
    tracker.observe(sqlite3.SQLITE_LOCKED, 100, 100)
    stats = tracker.snapshot()
    assert stats["busy_observations"] == 1
    assert stats["locked_observations"] == 1


def test_destination_validation_rejects_insufficient_free(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    source.write_bytes(b"0" * 1000)
    destination = tmp_path / "backup.db"

    import scripts.backup_trading_db as backup_module
    monkeypatch.setattr(backup_module.os, "statvfs", lambda _path: type("S", (), {
        "f_bavail": 1,
        "f_frsize": 1,
    })())

    try:
        validate_destination(source, destination, margin_ratio=0.15)
    except BackupError:
        pass
    else:
        raise AssertionError("insufficient free capacity must fail")


def test_destination_validation_rejects_root_for_dedicated_mount(tmp_path):
    source = tmp_path / "source.db"
    source.write_bytes(b"0" * 1000)
    destination = tmp_path / "backup.db"
    try:
        validate_destination(source, destination, require_dedicated_mount=True)
    except BackupError:
        pass
    else:
        raise AssertionError("same filesystem must fail dedicated-mount validation")


def test_backup_continuous_wal_writes(tmp_path):
    import threading

    source = tmp_path / "contention.db"
    destination = tmp_path / "contention-backup.db"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(
        "CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE positions (symbol TEXT);"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY);"
        "CREATE TABLE order_intents (id INTEGER PRIMARY KEY);"
        "CREATE TABLE closed_trades (id INTEGER PRIMARY KEY);"
    )
    connection.commit()

    stop = threading.Event()

    def writer():
        with sqlite3.connect(source) as writer_connection:
            while not stop.is_set():
                writer_connection.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (str(threading.get_ident()), "x"))
                writer_connection.commit()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        result = backup_database(source, destination, timeout=5, max_seconds=30, pages=256, sleep=0)
        assert result["destination_integrity"] == "ok"
    finally:
        stop.set()
        thread.join(timeout=5)
        connection.close()


def test_supervised_backup_success_and_atomic_promotion(tmp_path):
    source = tmp_path / "supervised-source.db"
    destination = tmp_path / "supervised-backup.db"
    connection = sqlite3.connect(source)
    connection.executescript(
        "CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);"
        "CREATE TABLE positions(symbol TEXT);"
        "CREATE TABLE orders(id INTEGER PRIMARY KEY);"
        "CREATE TABLE order_intents(id INTEGER PRIMARY KEY);"
        "CREATE TABLE closed_trades(id INTEGER PRIMARY KEY);"
        "INSERT INTO kv VALUES('key','value');"
    )
    connection.commit()
    connection.close()

    result = run_supervised_backup(
        source,
        destination,
        timeout=5,
        max_seconds=30,
        stall_seconds=10,
        pages=256,
        sleep=0,
        termination_grace_seconds=2,
    )

    assert result["status"] == "OK"
    assert result["worker_pid"] > 1
    assert destination.exists()
    with sqlite3.connect(f"file:{destination}?mode=ro", uri=True) as restored:
        assert restored.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        assert restored.execute("SELECT COUNT(*) FROM kv").fetchone()[0] == 1
    assert not list(destination.parent.glob(destination.name + "*.tmp"))
    assert not list(destination.parent.glob(destination.name + ".worker-*"))


def test_supervised_backup_timeout_preserves_existing_destination(tmp_path):
    source = tmp_path / "timeout-source.db"
    destination = tmp_path / "existing-backup.db"
    destination.write_bytes(b"existing-valid-placeholder")
    connection = sqlite3.connect(source)
    connection.executescript(
        "CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);"
        "CREATE TABLE positions(symbol TEXT);"
        "CREATE TABLE orders(id INTEGER PRIMARY KEY);"
        "CREATE TABLE order_intents(id INTEGER PRIMARY KEY);"
        "CREATE TABLE closed_trades(id INTEGER PRIMARY KEY);"
    )
    connection.commit()
    connection.close()

    try:
        run_supervised_backup(
            source,
            destination,
            timeout=5,
            max_seconds=1e-9,
            stall_seconds=1,
            termination_grace_seconds=0.01,
        )
    except BackupTimeout:
        pass
    else:
        raise AssertionError("supervised deadline must fail")

    assert destination.read_bytes() == b"existing-valid-placeholder"
    assert not list(destination.parent.glob(destination.name + ".worker-*"))


def test_backup_database_rejects_missing_source(tmp_path):
    try:
        backup_database(tmp_path / "missing.db", tmp_path / "backup.db")
    except BackupError as exc:
        assert "source database not found" in str(exc)
    else:
        raise AssertionError("missing source must fail")
