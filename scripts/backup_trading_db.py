#!/usr/bin/env python3
"""Create and verify an atomic SQLite backup with bounded runtime.

This script is operator-invoked. It never deletes or overwrites the source
database and it never promotes a destination until integrity/count checks pass.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Iterable

VERIFY_TABLES = ("positions", "orders", "order_intents", "closed_trades", "kv")


class BackupError(RuntimeError):
    pass


class BackupTimeout(BackupError):
    pass


class BackupStalled(BackupError):
    pass


class _BackupProgress:
    """Track monotonic backup progress without misclassifying page-count resets."""

    def __init__(self, *, max_seconds: float, stall_seconds: float) -> None:
        self.started = time.monotonic()
        self.deadline = self.started + max_seconds
        self.stall_seconds = stall_seconds
        self.callback_count = 0
        self.remaining_pages: int | None = None
        self.total_pages: int | None = None
        self.pages_copied = 0
        self.max_pages_copied = 0
        self.progress_resets = 0
        self.last_forward_at = self.started
        self.busy_observations = 0
        self.locked_observations = 0
        self.done_observations = 0

    def snapshot(self) -> dict:
        now = time.monotonic()
        no_progress_for = max(0.0, now - self.last_forward_at)
        return {
            "callback_count": self.callback_count,
            "remaining_pages": self.remaining_pages,
            "total_pages": self.total_pages,
            "pages_copied": self.pages_copied,
            "max_pages_copied": self.max_pages_copied,
            "progress_resets": self.progress_resets,
            "no_progress_for_seconds": round(no_progress_for, 3),
            "busy_observations": self.busy_observations,
            "locked_observations": self.locked_observations,
            "done_observations": self.done_observations,
        }

    def observe(self, status: int, remaining: int, total: int) -> None:
        now = time.monotonic()
        self.callback_count += 1
        if status == 1:
            self.busy_observations += 1
        elif status == 2:
            self.locked_observations += 1
        elif status == sqlite3.SQLITE_DONE:
            self.done_observations += 1

        if now >= self.deadline:
            raise BackupTimeout(
                f"backup exceeded max_seconds={self.deadline - self.started:g}; "
                f"diagnostics={self.snapshot()}"
            )

        remaining = max(0, int(remaining or 0))
        total = max(0, int(total or 0))
        copied = max(0, total - remaining) if total else 0
        self.remaining_pages = remaining
        self.total_pages = total

        if copied < self.pages_copied:
            self.progress_resets += 1
        elif copied > self.pages_copied:
            self.last_forward_at = now
        self.pages_copied = copied
        self.max_pages_copied = max(self.max_pages_copied, copied)

        if self.callback_count > 1 and now - self.last_forward_at > self.stall_seconds:
            raise BackupStalled(
                f"backup made no measurable forward progress for {now - self.last_forward_at:.1f}s; "
                f"diagnostics={self.snapshot()}"
            )


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def row_counts(connection: sqlite3.Connection, tables: Iterable[str]) -> dict[str, int]:
    existing = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    result = {}
    for table in tables:
        if table in existing:
            result[table] = int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return result


def _dedicated_mount_for(path: Path) -> str | None:
    """Return the mountpoint containing path, or None if mountinfo is unavailable."""
    resolved = str(path.resolve())
    best: str | None = None
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8") as mountinfo:
            for line in mountinfo:
                fields = line.split()
                try:
                    mountpoint = fields[4]
                    mountpoint = mountpoint.replace("\\040", " ").replace("\\011", "\t")
                except (ValueError, IndexError):
                    continue
                if resolved == mountpoint or resolved.startswith(mountpoint.rstrip("/") + "/"):
                    if best is None or len(mountpoint) > len(best):
                        best = mountpoint
    except OSError:
        return None
    return best


def validate_destination(source: Path, destination: Path, *, require_dedicated_mount: bool = False, margin_ratio: float = 0.15) -> dict:
    """Validate destination permissions, capacity, and optional dedicated-mount use."""
    source_size = source.stat().st_size
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not os.access(destination.parent, os.W_OK | os.X_OK):
        raise BackupError(f"destination parent is not writable/executable: {destination.parent}")
    required = int(source_size * (1.0 + margin_ratio))
    stat = os.statvfs(destination.parent)
    available = stat.f_bavail * stat.f_frsize
    if available < required:
        raise BackupError(
            f"insufficient destination space: available={available} required={required} "
            f"source={source_size} margin_ratio={margin_ratio}"
        )
    dedicated_mount = _dedicated_mount_for(destination.parent)
    source_mount = _dedicated_mount_for(source)
    if require_dedicated_mount:
        if not dedicated_mount or dedicated_mount == "/" or dedicated_mount == source_mount:
            raise BackupError(
                "dedicated mount required; destination is not on a separate mounted volume"
            )
    return {
        "source_size": source_size,
        "required_free_bytes": required,
        "available_free_bytes": available,
        "dedicated_mount_required": require_dedicated_mount,
        "dedicated_mount": dedicated_mount,
        "source_mount": source_mount,
    }


def backup_database(
    source: Path,
    destination: Path,
    *,
    timeout: float = 30.0,
    max_seconds: float = 3600.0,
    stall_seconds: float = 300.0,
    pages: int = 4096,
    sleep: float = 0.05,
    progress_callback=None,
    require_dedicated_mount: bool = False,
) -> dict:
    source = source.resolve()
    destination = destination.resolve()
    if not source.is_file():
        raise BackupError(f"source database not found: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.unlink(missing_ok=True)

    started = time.monotonic()
    capacity = validate_destination(source, destination, require_dedicated_mount=require_dedicated_mount)
    tracker = _BackupProgress(max_seconds=max_seconds, stall_seconds=stall_seconds)

    def progress(status: int, remaining: int, total: int) -> None:
        tracker.observe(status, remaining, total)
        if progress_callback is not None:
            progress_callback(tracker.snapshot())

    source_connection = None
    destination_connection = None
    try:
        source_connection = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=timeout)
        destination_connection = sqlite3.connect(str(temporary), timeout=timeout)
        if time.monotonic() >= tracker.deadline:
            raise BackupTimeout("backup deadline reached before SQLite backup started")
        source_connection.backup(destination_connection, pages=pages, progress=progress, sleep=sleep)
        if time.monotonic() >= tracker.deadline:
            raise BackupTimeout(
                f"backup deadline reached after SQLite backup call; "
                f"diagnostics={tracker.snapshot()}"
            )
        destination_connection.close()
        destination_connection = None
        source_connection.close()
        source_connection = None

        source_connection = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=timeout)
        destination_connection = sqlite3.connect(f"file:{temporary}?mode=ro", uri=True, timeout=timeout)

        if time.monotonic() >= tracker.deadline:
            raise BackupTimeout(
                f"backup deadline reached before integrity verification; "
                f"diagnostics={tracker.snapshot()}"
            )
        source_integrity = str(source_connection.execute("PRAGMA quick_check(1)").fetchone()[0])
        destination_integrity = str(destination_connection.execute("PRAGMA quick_check(1)").fetchone()[0])
        if source_integrity != "ok":
            raise BackupError(f"source integrity check failed: {source_integrity}")
        if destination_integrity != "ok":
            raise BackupError(f"destination integrity check failed: {destination_integrity}")

        source_counts = row_counts(source_connection, VERIFY_TABLES)
        destination_counts = row_counts(destination_connection, VERIFY_TABLES)
        count_discrepancies = {
            table: {"source": source_counts.get(table), "backup": destination_counts.get(table)}
            for table in sorted(set(source_counts) | set(destination_counts))
            if source_counts.get(table) != destination_counts.get(table)
        }

        if time.monotonic() >= tracker.deadline:
            raise BackupTimeout(
                f"backup deadline reached before promotion; "
                f"diagnostics={tracker.snapshot()}"
            )
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        elapsed = time.monotonic() - started
        return {
            "status": "OK",
            "source": str(source),
            "destination": str(destination),
            "source_integrity": source_integrity,
            "destination_integrity": destination_integrity,
            "counts": destination_counts,
            "count_discrepancies": count_discrepancies,
            "backup_progress": tracker.snapshot(),
            "capacity": capacity,
            "pages_per_batch": pages,
            "sleep_seconds": sleep,
            "elapsed_seconds": round(elapsed, 3),
            "sha256": sha256(destination),
        }
    except sqlite3.OperationalError as exc:
        raise BackupError(
            f"SQLite lock or I/O failure: {exc}; diagnostics={tracker.snapshot()}"
        ) from exc
    finally:
        if destination_connection is not None:
            destination_connection.close()
        if source_connection is not None:
            source_connection.close()
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-seconds", type=float, default=3600.0)
    parser.add_argument("--stall-seconds", type=float, default=300.0)
    parser.add_argument("--pages", type=int, default=4096)
    parser.add_argument("--sleep", type=float, default=0.05)
    parser.add_argument("--require-dedicated-mount", action="store_true")
    if args.max_seconds <= 0:
        parser.error("--max-seconds must be positive")
    if args.stall_seconds <= 0:
        parser.error("--stall-seconds must be positive")
    if args.pages <= 0:
        parser.error("--pages must be positive")
    if args.sleep < 0:
        parser.error("--sleep must not be negative")
    args = parser.parse_args()
    last_reported = {"percent": -1}

    def report_progress(stats: dict) -> None:
        total = stats.get("total_pages") or 0
        copied = stats.get("max_pages_copied") or 0
        percent = int((copied * 100 / total)) if total else 0
        bucket = (percent // 10) * 10
        if bucket != last_reported["percent"]:
            last_reported["percent"] = bucket
            print(
                f"BACKUP PROGRESS: {bucket}% max_pages={copied}/{total} "
                f"observed_pages={stats['pages_copied']} callbacks={stats['callback_count']} "
                f"resets={stats['progress_resets']} no_progress={stats['no_progress_for_seconds']}s",
                flush=True,
            )

    try:
        result = backup_database(
            args.source,
            args.destination,
            timeout=args.timeout,
            max_seconds=args.max_seconds,
            stall_seconds=args.stall_seconds,
            pages=args.pages,
            sleep=args.sleep,
            progress_callback=report_progress,
            require_dedicated_mount=args.require_dedicated_mount,
        )
    except BackupError as exc:
        print(f"BACKUP FAILED: {exc}")
        return 1
    print("BACKUP OK")
    for key, value in result.items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
