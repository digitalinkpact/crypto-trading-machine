"""Root-issued, short-lived attestation of the watchdog operator-control state.

The control file lives in a root-only directory, so the readiness checker (run as
the service user) cannot read it. ``issue`` (run as root) reads that file with the
same strict rules as ``watchdog_control.sh`` and writes a small root-owned,
non-writable-by-others file. ``verify`` accepts it only when the filesystem proves
root authored it (owner, mode, parent directory, no symlinks) and it is fresh, so a
value typed or exported by an unprivileged caller can never satisfy the check.

    python3 -m scripts.operator_control_attestation issue   # as root
    python3 -m scripts.operator_control_attestation guard -- <enable/restart command>
    python3 -m scripts.operator_control_attestation guard-stopped -- <deployment command>

An attestation is advisory evidence for the readiness report only: it can be up to
60s old, so it is never sufficient authorization to enable BUYs. ``guard`` is the
enable/restart boundary: as root it takes the same lock ``watchdog_control.sh``
needs for stop/resume, re-reads the control file, and runs the command only if the
state is still ``allowed``; the lock is held until the command exits, so a stop
cannot interleave. The root-only control directory is never loosened.
The guarded command must not invoke or wait for watchdog control or a watchdog
run: those need the same lock. Inherited guard context makes these calls fail
promptly, but it can be stripped by another process and is not a security
boundary. Keep commands short; stop/resume wait at most 30 seconds and watchdog
runs skip recovery while the lock is held.

``guard-stopped`` requires the exact stopped state and holds the same lock while
its child runs. It is not a deployment gate or authorization to start a service;
the existing gate's watchdog-timer requirements still apply.

Standard library only: this runs as root and must not import application code.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

DEFAULT_CONTROL_FILE = Path("/var/lib/crypto-bot-watchdog/control-state")
DEFAULT_ATTESTATION = Path("/run/crypto-bot-readiness/operator-control.v1")
MAX_AGE_SECONDS = 60
MAX_FUTURE_SKEW_SECONDS = 5
TRUSTED_UID = 0
_MAX_BYTES = 256
_CONTROL_BYTES = {b"allowed-v1\n": "allowed", b"stopped-v1\n": "stopped"}


class AttestationError(Exception):
    pass


def render(state: str, issued_at: float) -> bytes:
    if state not in ("allowed", "stopped"):
        raise AttestationError(f"invalid state {state!r}")
    return f"version=1\nstate={state}\nissued_at={int(issued_at)}\n".encode("ascii")


def parse(data: bytes) -> tuple[str, int]:
    try:
        lines = data.decode("ascii").split("\n")
    except UnicodeDecodeError:
        raise AttestationError("attestation is not ASCII") from None
    if len(lines) != 4 or lines[3] != "" or lines[0] != "version=1":
        raise AttestationError("attestation is malformed")
    if not lines[1].startswith("state=") or not lines[2].startswith("issued_at="):
        raise AttestationError("attestation is malformed")
    state, issued = lines[1][len("state="):], lines[2][len("issued_at="):]
    if state not in ("allowed", "stopped") or not (issued.isascii() and issued.isdigit()):
        raise AttestationError("attestation is malformed")
    return state, int(issued)


def _trusted_node(info: os.stat_result, what: str, kind: str) -> None:
    if not (stat.S_ISREG(info.st_mode) if kind == "file" else stat.S_ISDIR(info.st_mode)):
        raise AttestationError(f"attestation {what} is not a regular {kind} (symlinks are refused)")
    if info.st_uid != TRUSTED_UID:
        raise AttestationError(f"attestation {what} is not owned by root")
    if info.st_mode & 0o022:
        raise AttestationError(f"attestation {what} is writable by group or others")


def verify(path: Path, *, now: float | None = None) -> tuple[tuple[str, int] | None, str | None]:
    """Return ((state, issued_at), None) or (None, reason)."""
    current = time.time() if now is None else now
    try:
        directory_before = os.lstat(path.parent)
        _trusted_node(directory_before, "directory", "dir")
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            directory_opened = os.fstat(directory)
            _trusted_node(directory_opened, "directory", "dir")
            if not os.path.samestat(directory_before, directory_opened):
                raise AttestationError("attestation directory changed during verification")
            before = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            _trusted_node(before, "file", "file")
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory,
            )
            try:
                opened = os.fstat(descriptor)
                _trusted_node(opened, "file", "file")
                if not os.path.samestat(before, opened):
                    raise AttestationError("attestation file changed during verification")
                data = os.read(descriptor, _MAX_BYTES + 1)
                after = os.fstat(descriptor)
                _trusted_node(after, "file", "file")
                if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns,
                ):
                    raise AttestationError("attestation file changed during verification")
            finally:
                os.close(descriptor)
        finally:
            os.close(directory)
        if len(data) > _MAX_BYTES:
            raise AttestationError("attestation is oversized")
        state, issued_at = parse(data)
    except FileNotFoundError:
        return None, "attestation file is missing"
    except (AttestationError, OSError) as exc:
        return None, str(exc)
    age = current - issued_at
    if age < -MAX_FUTURE_SKEW_SECONDS:
        return None, "attestation is dated in the future"
    if age > MAX_AGE_SECONDS:
        return None, f"attestation is stale ({int(age)}s old; limit {MAX_AGE_SECONDS}s)"
    return (state, issued_at), None


def _read_control_state(control_file: Path) -> str:
    """Mirror watchdog_control.sh's strict state interpretation."""
    pending = Path(f"{control_file}.pending")
    if pending.exists() or pending.is_symlink():
        raise AttestationError("watchdog control transition is incomplete")
    if control_file.is_symlink() or not control_file.is_file():
        raise AttestationError("watchdog control state is missing or not a regular file")
    state = _CONTROL_BYTES.get(control_file.read_bytes())
    if state is None:
        raise AttestationError("watchdog control state is invalid")
    return state


@contextmanager
def _control_lock(control_file: Path, lock_wait: float):
    if os.environ.get("PROFITSTREAM_CONTROL_GUARD_ACTIVE"):
        raise AttestationError("watchdog control cannot be invoked from a guarded command")
    if os.geteuid() != TRUSTED_UID:
        raise AttestationError("must run as root; refusing to use the watchdog control lock")
    lock_path = Path(f"{control_file}.lock")
    if lock_path.is_symlink():
        raise AttestationError("watchdog control lock is unavailable")
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(descriptor, "ab") as lock:
        deadline = time.monotonic() + lock_wait
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise AttestationError("watchdog control lock is busy") from None
                time.sleep(0.1)
        yield lock


def issue(control_file: Path, output: Path, *, now: float | None = None, lock_wait: float = 30.0) -> str:
    """Write the attestation for the current control state; returns the state."""
    with _control_lock(control_file, lock_wait):
        state = _read_control_state(control_file)
        issued_at = time.time() if now is None else now
        created = not output.parent.exists()
        output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        if created:
            os.chmod(output.parent, 0o755)
        _trusted_node(os.lstat(output.parent), "directory", "dir")
        temporary = output.with_name(output.name + ".tmp")
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.write(descriptor, render(state, issued_at))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, output)
    return state


def guard(control_file: Path, command: list[str], *, lock_wait: float = 30.0) -> int:
    """Run ``command`` only while holding the control lock with state still ``allowed``."""
    return _guard_state(control_file, command, "allowed", lock_wait=lock_wait)


def guard_stopped(control_file: Path, command: list[str], *, lock_wait: float = 30.0) -> int:
    """Run a deployment command under the lock only while operator control is stopped."""
    return _guard_state(control_file, command, "stopped", lock_wait=lock_wait)


def _guard_state(control_file: Path, command: list[str], required: str, *, lock_wait: float) -> int:
    if not command:
        raise AttestationError("no command given")
    with _control_lock(control_file, lock_wait) as lock:
        state = _read_control_state(control_file)
        if state != required:
            raise AttestationError(f"operator control is {state}; refusing to run the command")
        env = os.environ.copy()
        env["PROFITSTREAM_CONTROL_GUARD_ACTIVE"] = "1"
        env["WATCHDOG_CONTROL_STATE_FILE"] = str(control_file.absolute())
        if required == "stopped":
            env["PROFITSTREAM_STOP_GUARD_FD"] = str(lock.fileno())
            return subprocess.run(command, check=False, env=env, pass_fds=(lock.fileno(),)).returncode
        env.pop("PROFITSTREAM_STOP_GUARD_FD", None)
        return subprocess.run(command, check=False, env=env).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("issue", "guard", "guard-stopped"))
    parser.add_argument(
        "--control-file", type=Path,
        default=Path(os.environ.get("WATCHDOG_CONTROL_STATE_FILE") or DEFAULT_CONTROL_FILE),
        help="control file (defaults to WATCHDOG_CONTROL_STATE_FILE or the watchdog default); "
             "specify before issue/guard",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_ATTESTATION)
    parser.add_argument("rest", nargs=argparse.REMAINDER, help="guard: -- <command ...>")
    args = parser.parse_args(argv)
    if args.command == "issue" and args.rest:
        parser.error("issue takes no trailing arguments; options must precede issue")
    try:
        if args.command in ("guard", "guard-stopped"):
            rest = args.rest[1:] if args.rest[:1] == ["--"] else args.rest
            operation = guard if args.command == "guard" else guard_stopped
            return operation(args.control_file, rest)
        state = issue(args.control_file, args.output)
    except (AttestationError, OSError) as exc:
        print(f"attestation not issued: {exc}" if args.command == "issue" else f"guard refused: {exc}", file=sys.stderr)
        return 1
    print(f"attested operator control: {state} (valid {MAX_AGE_SECONDS}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
