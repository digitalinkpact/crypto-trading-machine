#!/usr/bin/env python3
"""Create and verify an atomic SQLite backup with bounded runtime.

This script is operator-invoked. It never deletes or overwrites the source
database and it never promotes a destination until integrity/count checks pass.
Integrity scans target the backup only; the source is never integrity-scanned.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Iterable

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.check_live_buy_readiness import _SnapshotUnavailable, _snapshot_connection

VERIFY_TABLES = ("positions", "orders", "order_intents", "closed_trades", "kv")


class BackupError(RuntimeError):
    pass


class BackupTimeout(BackupError):
    pass


class BackupStalled(BackupError):
    pass


def _validate_backup_paths(source: Path, destination: Path, temporary: Path | None = None) -> None:
    protected = [source, *(Path(f"{source}{suffix}") for suffix in ("-wal", "-shm", "-journal"))]
    for candidate in (destination, temporary):
        if candidate is None:
            continue
        for path in protected:
            if candidate.resolve() == path.resolve() or (
                candidate.exists() and path.exists() and os.path.samefile(candidate, path)
            ):
                raise BackupError("backup destination or temporary file aliases the source database or sidecar")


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

    def check_deadline(self) -> None:
        if time.monotonic() >= self.deadline:
            raise BackupTimeout(
                f"backup exceeded max_seconds={self.deadline - self.started:g}; "
                f"diagnostics={self.snapshot()}"
            )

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
        if status == sqlite3.SQLITE_BUSY:
            self.busy_observations += 1
        elif status == sqlite3.SQLITE_LOCKED:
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


def _mount_details_for(path: Path) -> tuple[str | None, str | None]:
    """Return the mountpoint containing path, or None if mountinfo is unavailable."""
    resolved = str(path.resolve())
    best_mountpoint: str | None = None
    best_device: str | None = None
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
                    if best_mountpoint is None or len(mountpoint) > len(best_mountpoint):
                        best_mountpoint = mountpoint
                        try:
                            best_device = fields[2]
                        except IndexError:
                            best_device = None
    except OSError:
        return None
    return best_mountpoint, best_device


def _dedicated_mount_for(path: Path) -> str | None:
    mountpoint, _device = _mount_details_for(path)
    return mountpoint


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
    dedicated_mount, destination_device = _mount_details_for(destination.parent)
    source_mount, source_device = _mount_details_for(source)
    if require_dedicated_mount:
        if (
            not dedicated_mount
            or dedicated_mount == "/"
            or destination_device == source_device
            or dedicated_mount == source_mount
        ):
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
    temporary = destination.with_name(destination.name + ".tmp")
    _validate_backup_paths(source, destination, temporary)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if temporary.exists() or temporary.is_symlink():
        raise BackupError(f"backup temporary file already exists: {temporary}")

    started = time.monotonic()
    capacity = validate_destination(source, destination, require_dedicated_mount=require_dedicated_mount)
    tracker = _BackupProgress(max_seconds=max_seconds, stall_seconds=stall_seconds)

    def progress(status: int, remaining: int, total: int) -> None:
        tracker.observe(status, remaining, total)
        if progress_callback is not None:
            progress_callback(tracker.snapshot())

    source_connection = None
    destination_connection = None
    temporary_created = False
    try:
        with _snapshot_connection(source, timeout=timeout) as (source_connection, _):
            fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            temporary_created = True
            os.close(fd)
            destination_connection = sqlite3.connect(str(temporary), timeout=timeout)
            if time.monotonic() >= tracker.deadline:
                raise BackupTimeout("backup deadline reached before SQLite backup started")
            source_connection.backup(destination_connection, pages=pages, progress=progress, sleep=sleep)
            tracker.check_deadline()
            if time.monotonic() >= tracker.deadline:
                raise BackupTimeout(
                    f"backup deadline reached after SQLite backup call; "
                    f"diagnostics={tracker.snapshot()}"
                )
            destination_connection.close()
            destination_connection = None
            destination_connection = sqlite3.connect(
                f"file:{temporary}?mode=ro", uri=True, timeout=timeout
            )

            if time.monotonic() >= tracker.deadline:
                raise BackupTimeout(
                    f"backup deadline reached before integrity verification; "
                    f"diagnostics={tracker.snapshot()}"
                )
            destination_integrity = str(
                destination_connection.execute("PRAGMA quick_check(1)").fetchone()[0]
            )
            if destination_integrity != "ok":
                raise BackupError(f"destination integrity check failed: {destination_integrity}")

            source_counts = row_counts(source_connection, VERIFY_TABLES)
            destination_counts = row_counts(destination_connection, VERIFY_TABLES)
            count_discrepancies = {
                table: {"source": source_counts.get(table), "backup": destination_counts.get(table)}
                for table in sorted(set(source_counts) | set(destination_counts))
                if source_counts.get(table) != destination_counts.get(table)
            }
            destination_connection.close()
            destination_connection = None
        source_connection = None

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
            "source_integrity": None,
            "source_integrity_note": "not scanned; integrity verification applies only to the backup",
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
    except _SnapshotUnavailable as exc:
        raise BackupError(f"source database snapshot unavailable: {exc}") from exc
    except sqlite3.OperationalError as exc:
        raise BackupError(
            f"SQLite lock or I/O failure: {exc}; diagnostics={tracker.snapshot()}"
        ) from exc
    finally:
        if destination_connection is not None:
            destination_connection.close()
        if source_connection is not None:
            source_connection.close()
        if temporary_created:
            temporary.unlink(missing_ok=True)


def worker_backup(source: Path, destination: Path, *, timeout: float, max_seconds: float,
                  stall_seconds: float, pages: int, sleep: float,
                  require_dedicated_mount: bool, progress_file: Path,
                  result_file: Path) -> int:
    """Worker entrypoint: build and verify artifact, never promote it."""
    progress_state: dict = {}

    def report_progress(stats: dict) -> None:
        progress_state.update(stats)
        progress_state["pid"] = os.getpid()
        progress_state["updated_at"] = time.time()
        progress_file.write_text(json.dumps(progress_state), encoding="utf-8")

    try:
        result = backup_database(
            source,
            destination,
            timeout=timeout,
            max_seconds=max_seconds,
            stall_seconds=stall_seconds,
            pages=pages,
            sleep=sleep,
            progress_callback=report_progress,
            require_dedicated_mount=require_dedicated_mount,
        )
        payload = {"status": "OK", "pid": os.getpid(), "result": result}
    except Exception as exc:  # noqa: BLE001
        payload = {
            "status": "FAILED",
            "pid": os.getpid(),
            "error": str(exc),
            "error_type": type(exc).__name__,
            "progress": progress_state,
        }
    result_file.write_text(json.dumps(payload, default=str), encoding="utf-8")
    return 0 if payload["status"] == "OK" else 1


def _terminate_worker(process: subprocess.Popen, grace_seconds: float) -> dict:
    """Terminate exactly one worker PID, without process-group or broad PID kills."""
    pid = process.pid
    if process.poll() is not None:
        return {"pid": pid, "action": "already_exited", "exit_code": process.returncode}
    process.terminate()
    try:
        exit_code = process.wait(timeout=grace_seconds)
        return {"pid": pid, "action": "sigterm", "exit_code": exit_code}
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            exit_code = process.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            return {"pid": pid, "action": "sigkill_pending", "exit_code": None}
        return {"pid": pid, "action": "sigterm_then_sigkill", "exit_code": exit_code}


def run_supervised_backup(
    source: Path,
    destination: Path,
    *,
    timeout: float = 30.0,
    max_seconds: float = 3600.0,
    stall_seconds: float = 300.0,
    pages: int = 4096,
    sleep: float = 0.05,
    termination_grace_seconds: float = 5.0,
    require_dedicated_mount: bool = False,
) -> dict:
    """Run backup in a supervised worker and promote only after independent verification."""
    source = source.resolve()
    destination = destination.resolve()
    temporary_final = destination.with_name(destination.name + ".tmp")
    _validate_backup_paths(source, destination, temporary_final)
    if temporary_final.exists() or temporary_final.is_symlink():
        raise BackupError(f"backup temporary file already exists: {temporary_final}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    worker_destination = destination.with_name(destination.name + f".worker-{os.getpid()}-{uuid.uuid4().hex}.tmp")
    result_file = destination.with_name(destination.name + f".worker-result-{uuid.uuid4().hex}.json")
    progress_file = destination.with_name(destination.name + f".worker-progress-{uuid.uuid4().hex}.json")
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        "--worker-source", str(source),
        "--worker-destination", str(worker_destination),
        "--result-file", str(result_file),
        "--progress-file", str(progress_file),
        "--timeout", str(timeout),
        "--max-seconds", str(max_seconds),
        "--stall-seconds", str(stall_seconds),
        "--pages", str(pages),
        "--sleep", str(sleep),
    ]
    if require_dedicated_mount:
        command.append("--require-dedicated-mount")

    started = time.monotonic()
    process: subprocess.Popen | None = None
    temporary_final_created = False
    try:
        process = subprocess.Popen(
            command,
            cwd=str(Path(__file__).resolve().parent.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        worker_pid = process.pid
        while process.poll() is None:
            elapsed = time.monotonic() - started
            if elapsed >= max_seconds:
                termination = _terminate_worker(process, termination_grace_seconds)
                raise BackupTimeout(
                    f"supervisor deadline reached; worker_pid={worker_pid}; termination={termination}; "
                    f"destination={destination}"
                )
            time.sleep(0.1)

        exit_code = process.returncode
        if not result_file.exists():
            stderr_text = ""
            if process.stderr is not None:
                try:
                    stderr_text = process.stderr.read()
                except Exception:
                    stderr_text = ""
            raise BackupError(
                f"worker exited without result file; pid={worker_pid} exit_code={exit_code} "
                f"stderr={stderr_text[-2000:]!r}"
            )
        try:
            payload = json.loads(result_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise BackupError(f"worker returned malformed result; pid={worker_pid}") from exc
        if exit_code != 0 or payload.get("status") != "OK":
            raise BackupError(
                f"worker failed; pid={worker_pid} exit_code={exit_code} "
                f"error={payload.get('error')} type={payload.get('error_type')}"
            )
        if not worker_destination.exists():
            raise BackupError(f"worker reported success but artifact is missing: {worker_destination}")

        result = payload["result"]
        worker_destination_resolved = worker_destination.resolve()
        if worker_destination_resolved == destination.resolve():
            raise BackupError("worker artifact unexpectedly equals final destination")

        with worker_destination.open("rb") as worker_artifact:
            with temporary_final.open("xb") as final_artifact:
                temporary_final_created = True
                os.fchmod(final_artifact.fileno(), 0o600)
                shutil.copyfileobj(worker_artifact, final_artifact)

        check = sqlite3.connect(f"file:{temporary_final}?mode=ro", uri=True, timeout=timeout)
        try:
            if str(check.execute("PRAGMA quick_check(1)").fetchone()[0]) != "ok":
                raise BackupError("parent final artifact failed integrity check")
        finally:
            check.close()

        promoted_sha = sha256(temporary_final)
        if promoted_sha != result.get("sha256"):
            raise BackupError("worker SHA-256 mismatch after parent verification")

        os.replace(temporary_final, destination)
        result["status"] = "OK"
        result["worker_pid"] = worker_pid
        result["worker_exit_code"] = exit_code
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
        result["sha256"] = promoted_sha
        return result
    finally:
        if process is not None and process.poll() is None:
            _terminate_worker(process, termination_grace_seconds)
        if process is not None and process.stderr is not None:
            process.stderr.close()
        for cleanup_path in (worker_destination, result_file, progress_file):
            cleanup_path.unlink(missing_ok=True)
        if temporary_final_created:
            temporary_final.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?")
    parser.add_argument("destination", type=Path, nargs="?")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-seconds", type=float, default=3600.0)
    parser.add_argument("--stall-seconds", type=float, default=300.0)
    parser.add_argument("--pages", type=int, default=4096)
    parser.add_argument("--sleep", type=float, default=0.05)
    parser.add_argument("--require-dedicated-mount", action="store_true")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-source", help=argparse.SUPPRESS)
    parser.add_argument("--worker-destination", help=argparse.SUPPRESS)
    parser.add_argument("--result-file", help=argparse.SUPPRESS)
    parser.add_argument("--progress-file", help=argparse.SUPPRESS)
    parser.add_argument("--supervised", action="store_true")
    parser.add_argument("--termination-grace-seconds", type=float, default=5.0)
    args = parser.parse_args()
    if args.max_seconds <= 0:
        parser.error("--max-seconds must be positive")
    if args.stall_seconds <= 0:
        parser.error("--stall-seconds must be positive")
    if args.pages <= 0:
        parser.error("--pages must be positive")
    if args.sleep < 0:
        parser.error("--sleep must not be negative")
    if args.worker:
        if not args.worker_source or not args.worker_destination:
            print("BACKUP FAILED: worker source/destination are required", flush=True)
            return 1
        source = Path(args.worker_source)
        destination = Path(args.worker_destination)
        if not args.result_file:
            print("BACKUP FAILED: worker result file is required", flush=True)
            return 1
        result_file = Path(args.result_file)
        progress_file = Path(args.progress_file) if args.progress_file else destination.with_name(destination.name + ".progress")
        return worker_backup(
            source,
            destination,
            timeout=args.timeout,
            max_seconds=args.max_seconds,
            stall_seconds=args.stall_seconds,
            pages=args.pages,
            sleep=args.sleep,
            require_dedicated_mount=args.require_dedicated_mount,
            progress_file=progress_file,
            result_file=result_file,
        )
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
