"""Read-only, fail-closed prerequisite gate for a human-approved deployment.

Run as root on the droplet immediately before the fast-forward step of
docs/DEPLOY_FASTFORWARD_RUNBOOK.md, from a copy extracted from the approved
revision (stdlib only, no app imports):

    git -C /opt/crypto-trading-machine show "$TARGET:scripts/deploy_gate.py" > /root/deploy_gate.py
    python3 /root/deploy_gate.py --target "$TARGET" --backup-dir "$BK"

It verifies the target revision, an unambiguous fast-forward that cannot
overwrite local work, LIVE_BUYS_ENABLED not enabled, the coordinated operator
stop, that crypto-bot and crypto-bot-risk are stopped with no app process left
running old code (systemd + /proc), the operator-recorded
pre-deployment unit states, the verified backup and the migration rehearsal.
An active watchdog timer is accepted only with the inherited, held stopped-state
control lock and a verified stop-aware watchdog execution context.

After startup, `--verify-running` checks that crypto-bot (and crypto-bot-risk,
if it was running before the deployment) are active with a MainPID that started
after HEAD moved to the target, from the app directory, that no older app
process survives, and that automatic watchdog recovery is inactive. A logged
revision is not used: the app reads `git rev-parse HEAD` at call time, so an
old process would report the new hash.

It never fetches, merges, checks out, writes files, starts/stops services or
touches SSH files; it only reads git, `systemctl is-active/show`, /proc and the
operator's $BK evidence (reported as such). Exit 0 only when every check
passes; any failure or error exits non-zero. There is deliberately no option to
skip a check. Path options only locate inputs; passing is a precondition, not
proof of production readiness.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

DEFAULT_APP_DIR = Path("/opt/crypto-trading-machine")
DEFAULT_ENV_FILE = Path("/var/lib/crypto-bot/.env")
DEFAULT_CONTROL_FILE = Path("/var/lib/crypto-bot-watchdog/control-state")
DEFAULT_PROC_ROOT = Path("/proc")
SERVICE = "crypto-bot.service"
RISK_SERVICE = "crypto-bot-risk.service"
WATCHDOG_SERVICE = "crypto-bot-watchdog.service"
WATCHDOG_TIMER = "crypto-bot-watchdog.timer"
UNITS = (SERVICE, RISK_SERVICE, WATCHDOG_SERVICE, WATCHDOG_TIMER)
SERVICE_EVIDENCE = "services-before.txt"
_ACTIVE_STATES = {"active", "inactive", "failed", "activating", "deactivating", "reloading"}
_EVIDENCE_LINE = re.compile(r"^(\S+) load=(\S*) enabled=(\S*) active=(\S*)$")
# Command-line markers of the safety-critical app processes.
_MAIN_MARKER = b"app.main:app"
_RISK_MARKER = b"app.trading.risk_loop"
LIVE_BUYS_KEY = "LIVE_BUYS_ENABLED"
# pydantic's boolean spellings; anything else is ambiguous and fails closed.
_FALSE = {"0", "false", "f", "no", "n", "off"}
_TRUE = {"1", "true", "t", "yes", "y", "on"}
_SHA_LINE = re.compile(r"^sha256: ([0-9a-f]{64})$")
_STOP_AWARE_WATCHDOG_HASHES = frozenset({
    "dc3b9dbffae430752d4beced0cce1a929890e0b484ea4f541809e86d727d8367",
    "5da9404bfdf83bb8520d93bb8f30cdfbfcc7c8b37f6aee39d40a08a35063779f",
})
_WATCHDOG_CONTROL_HASH = "205f16fd7f6d0da4397351815084ffffcd2baf33d9358f68252d1e085defa71b"


class Gate:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def result(self, ok: bool, passed: str, failed: str) -> bool:
        if ok:
            print(f"PASS  {passed}")
        else:
            print(f"FAIL  {failed}")
            self.failures.append(failed)
        return ok


def _git(app_dir: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        "HOME": os.environ.get("HOME", "/root"),
    }
    return subprocess.run(
        ["git", "-c", f"safe.directory={app_dir}", "-C", str(app_dir), *args],
        capture_output=True, text=True, timeout=300, env=env, check=False,
    )


def _systemctl(*args: str) -> str:
    proc = subprocess.run(
        ["systemctl", *args], capture_output=True, text=True, timeout=60, check=False,
    )
    return proc.stdout.strip()


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _checked_systemctl(*args: str) -> str:
    result = subprocess.run(["/usr/bin/systemctl", *args], capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise ValueError("systemd properties could not be verified")
    return result.stdout.strip()


def _stopped_guard_lock_held(control_file: Path) -> bool:
    try:
        descriptor = int(os.environ.get("PROFITSTREAM_STOP_GUARD_FD", ""))
        lock_path = Path(f"{control_file}.lock")
        if lock_path.is_symlink():
            return False
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022 or info.st_nlink != 1:
            return False
        if not os.path.samestat(info, os.stat(lock_path, follow_symlinks=False)):
            return False
        text = Path(f"/proc/self/fdinfo/{descriptor}").read_text(encoding="ascii")
        for line in text.splitlines():
            match = re.fullmatch(r"\s*lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+\d+\s+([0-9a-f]+):([0-9a-f]+):(\d+)\s+0\s+EOF", line)
            if match and (int(match[1], 16), int(match[2], 16), int(match[3])) == (
                os.major(info.st_dev), os.minor(info.st_dev), info.st_ino,
            ):
                return True
    except (OSError, ValueError, UnicodeError):
        return False
    return False


def _trusted_search_path(value: str) -> bool:
    for item in value.split(":"):
        path = Path(item)
        if not path.is_absolute():
            return False
        while not path.exists():
            if path == path.parent:
                return False
            path = path.parent
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return False
    return True


def _guarded_watchdog_safe(app_dir: Path, control_file: Path) -> bool:
    try:
        if not _stopped_guard_lock_held(control_file):
            return False
        directory = os.lstat(control_file.parent)
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            return False
        control = os.lstat(control_file)
        if not stat.S_ISREG(control.st_mode) or control.st_uid != os.geteuid() or control.st_mode & 0o077 or control.st_nlink != 1:
            return False
        for parent in (app_dir, app_dir / "scripts"):
            info = os.lstat(parent)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                return False
        for relative, hashes in (
            ("scripts/watchdog.sh", _STOP_AWARE_WATCHDOG_HASHES),
            ("scripts/watchdog_control.sh", {_WATCHDOG_CONTROL_HASH}),
        ):
            path = app_dir / relative
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                return False
            if _sha256(path) not in hashes:
                return False
        def property_value(name: str) -> str:
            return _checked_systemctl("show", "-p", name, "--value", WATCHDOG_SERVICE)

        start = property_value("ExecStart")
        expected = str(app_dir / "scripts/watchdog.sh")
        if not start.startswith(f"{{ path={expected} ; argv[]={expected} ; ignore_errors=no ;"):
            return False
        if property_value("User") != "root" or property_value("WorkingDirectory") != str(app_dir):
            return False
        if property_value("Environment") != "APP_ENV_FILE=/var/lib/crypto-bot/.env":
            return False
        if property_value("FragmentPath") != "/etc/systemd/system/crypto-bot-watchdog.service":
            return False
        if any(property_value(name) for name in (
            "ExecStartPre", "ExecStartPost", "ExecCondition", "ExecStop", "ExecStopPost",
            "EnvironmentFiles", "DropInPaths", "PassEnvironment", "UnsetEnvironment",
            "RootDirectory", "RootImage", "ExecSearchPath",
        )):
            return False
        inherited = _checked_systemctl("show-environment").splitlines()
        if any(line.partition("=")[0] not in {"LANG", "PATH"} for line in inherited):
            return False
        search_path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/snap/bin"
        if f"PATH={search_path}" not in inherited or not _trusted_search_path(search_path):
            return False
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _env_values(text: str, key: str) -> list[str]:
    values = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            value = value.split(" #", 1)[0].strip().strip("'\"").strip()
            values.append(value)
    return values


def _live_buys_disabled(values: list[str], source: str) -> tuple[bool, str]:
    """Never echoes values; only the interpretation."""
    if not values:
        return True, f"{LIVE_BUYS_KEY} not set in {source} (defaults to false)"
    if len(values) > 1:
        return False, f"{LIVE_BUYS_KEY} is set more than once in {source} (ambiguous)"
    value = values[0].lower()
    if value in _TRUE:
        return False, f"{LIVE_BUYS_KEY} is ENABLED in {source}; deployment must run with live BUYs disabled"
    if value not in _FALSE:
        return False, f"{LIVE_BUYS_KEY} in {source} is not a recognised boolean (ambiguous)"
    return True, f"{LIVE_BUYS_KEY} is false in {source}"


def check_revision(gate: Gate, app_dir: Path, target: str, backup_dir: Path) -> None:
    if not gate.result(
        re.fullmatch(r"[0-9a-f]{40}", target) is not None,
        "target is a full 40-character commit hash",
        "target must be a full 40-character lowercase commit hash (no branch, tag or abbreviation)",
    ):
        return
    kind = _git(app_dir, "cat-file", "-t", target)
    if not gate.result(
        kind.returncode == 0 and kind.stdout.strip() == "commit",
        "target commit exists locally",
        "target commit is not available locally (fetch it first) or is not a commit",
    ):
        return
    head = _git(app_dir, "rev-parse", "--verify", "HEAD^{commit}")
    head_sha = head.stdout.strip() if head.returncode == 0 else ""
    recorded = ""
    prev_file = backup_dir / "prev_commit"
    if _regular_file(prev_file):
        recorded = prev_file.read_text(encoding="utf-8").strip()
    gate.result(
        bool(head_sha) and head_sha == recorded,
        "HEAD matches the commit recorded before the backup",
        "HEAD is unreadable or differs from $BK/prev_commit (state drifted since backup)",
    )
    gate.result(head_sha != target, "target differs from HEAD", "target is already HEAD; nothing to deploy")
    gate.result(
        _git(app_dir, "merge-base", "--is-ancestor", "HEAD", target).returncode == 0,
        "target is a fast-forward of HEAD",
        "target is not a fast-forward of HEAD (ambiguous release state)",
    )
    gate.result(
        _git(app_dir, "merge-base", "--is-ancestor", target, "refs/remotes/origin/main").returncode == 0,
        "target is contained in the fetched origin/main",
        "target is not on the locally fetched origin/main",
    )


def check_worktree(gate: Gate, app_dir: Path, target: str, backup_dir: Path) -> None:
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        path = _git(app_dir, "rev-parse", "--git-path", marker).stdout.strip()
        if path and (app_dir / path).exists():
            gate.result(False, "", f"a git {marker} operation is in progress")
            return
    status = _git(app_dir, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if not gate.result(status.returncode == 0, "git status is readable", "git status failed"):
        return
    entries = [entry for entry in status.stdout.split("\0") if entry]
    tracked = [entry[3:] for entry in entries if not entry.startswith("?? ")]
    untracked = {entry[3:] for entry in entries if entry.startswith("?? ")}
    gate.result(
        not tracked,
        "no modified, staged or deleted tracked files",
        f"{len(tracked)} tracked file(s) modified or staged; they must be reviewed, never discarded",
    )
    recorded_file = backup_dir / "untracked.txt"
    recorded = (
        {line for line in recorded_file.read_text(encoding="utf-8").splitlines() if line}
        if _regular_file(recorded_file) else None
    )
    gate.result(
        recorded is not None and untracked <= recorded,
        "untracked files match the list recorded before the backup",
        "untracked files are unrecorded ($BK/untracked.txt missing or new files appeared)",
    )
    if re.fullmatch(r"[0-9a-f]{40}", target):
        added = _git(app_dir, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", "HEAD", target)
        clobbered = sorted(
            path for path in added.stdout.split("\0")
            if path and os.path.lexists(app_dir / path)
        )
        gate.result(
            added.returncode == 0 and not clobbered,
            "target adds no path that already exists on disk",
            "target would overwrite existing untracked/ignored file(s): " + ", ".join(clobbered[:10]),
        )


def check_live_buys(gate: Gate, app_dir: Path, env_file: Path, target: str) -> None:
    if gate.result(
        _regular_file(env_file) and os.access(env_file, os.R_OK),
        f"service env file {env_file} is readable",
        f"service env file {env_file} is missing, unreadable or not a regular file",
    ):
        ok, message = _live_buys_disabled(
            _env_values(env_file.read_text(encoding="utf-8", errors="replace"), LIVE_BUYS_KEY),
            str(env_file),
        )
        gate.result(ok, message, message)
    repo_env = app_dir / ".env"
    if os.path.lexists(repo_env):
        ok, message = _live_buys_disabled(
            _env_values(repo_env.read_text(encoding="utf-8", errors="replace"), LIVE_BUYS_KEY)
            if _regular_file(repo_env) else ["<unreadable>"],
            "repo .env",
        )
        gate.result(ok, message, message)
    unit_env = _systemctl("show", "-p", "Environment", "--value", SERVICE).split()
    ok, message = _live_buys_disabled(
        [item.partition("=")[2] for item in unit_env if item.partition("=")[0] == LIVE_BUYS_KEY],
        "installed service unit",
    )
    gate.result(ok, message, message)
    if re.fullmatch(r"[0-9a-f]{40}", target):
        unit = _git(app_dir, "show", f"{target}:deploy/systemd/crypto-bot.service")
        gate.result(
            unit.returncode == 0 and LIVE_BUYS_KEY not in unit.stdout,
            "target service unit does not set LIVE_BUYS_ENABLED",
            "target service unit is unreadable or sets LIVE_BUYS_ENABLED",
        )


def _unit_state(unit: str) -> tuple[str, str]:
    return (
        _systemctl("show", "-p", "LoadState", "--value", unit),
        _systemctl("show", "-p", "ActiveState", "--value", unit),
    )


def read_service_evidence(backup_dir: Path) -> tuple[dict[str, dict[str, str]] | None, str]:
    """Parse the operator-recorded pre-deployment unit states ($BK/services-before.txt)."""
    path = backup_dir / SERVICE_EVIDENCE
    if not _regular_file(path):
        return None, f"$BK/{SERVICE_EVIDENCE} (operator-recorded unit states) is missing"
    records: dict[str, dict[str, str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        match = _EVIDENCE_LINE.match(line.strip())
        if match is None or match.group(1) in records:
            return None, f"$BK/{SERVICE_EVIDENCE} has a malformed or duplicate line"
        records[match.group(1)] = {"load": match.group(2), "enabled": match.group(3), "active": match.group(4)}
    if set(records) != set(UNITS):
        return None, f"$BK/{SERVICE_EVIDENCE} must record exactly: " + ", ".join(UNITS)
    for unit, record in records.items():
        if record["load"] not in {"loaded", "not-found"} or record["active"] not in _ACTIVE_STATES:
            return None, f"recorded state of {unit} is unknown ({record['load']}/{record['active']})"
    return records, ""


def risk_service_was_running(records: dict[str, dict[str, str]]) -> bool | None:
    """True/False from the recorded pre-deployment state; None when ambiguous."""
    state = records[RISK_SERVICE]["active"]
    return {"active": True, "inactive": False}.get(state)


def _boot_time(proc_root: Path) -> float:
    for line in (proc_root / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return float(line.split()[1])
    raise ValueError("boot time unavailable")


def scan_app_processes(proc_root: Path, app_dir: Path) -> list[dict]:
    """Read-only /proc scan for safety-critical app processes (main, risk, or any
    python/uvicorn running from the app directory). Raises when /proc cannot be
    read reliably so callers fail closed."""
    app = app_dir.resolve()
    boot = _boot_time(proc_root)
    ticks = os.sysconf("SC_CLK_TCK")
    found = []
    for name in os.listdir(proc_root):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        base = proc_root / name
        try:
            argv = (base / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        joined = b" ".join(argv)
        exe = os.path.basename(argv[0].decode("utf-8", "replace")) if argv and argv[0] else ""
        kind = "main" if _MAIN_MARKER in joined else "risk" if _RISK_MARKER in joined else None
        if kind is None and "python" not in exe and "uvicorn" not in exe:
            continue
        try:
            cwd = Path(os.readlink(base / "cwd"))
            fields = (base / "stat").read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if kind is None:
            if cwd != app and app not in cwd.parents:
                continue
            kind = "app-python"
        found.append({
            "pid": int(name), "kind": kind, "cwd": cwd,
            "started": boot + int(fields[19]) / ticks,
        })
    return found


def check_operator_stop(gate: Gate, control_file: Path, app_dir: Path) -> None:
    pending = Path(f"{control_file}.pending")
    gate.result(
        not os.path.lexists(pending),
        "no watchdog control transition is pending",
        "watchdog control transition is incomplete (.pending exists)",
    )
    stopped = _regular_file(control_file) and control_file.read_bytes() == b"stopped-v1\n"
    gate.result(
        stopped,
        "coordinated operator stop is recorded",
        "operator stop is not recorded (run scripts/watchdog_control.sh stop)",
    )
    service = _systemctl("is-active", SERVICE)
    main_pid = _systemctl("show", "-p", "MainPID", "--value", SERVICE)
    substate = _systemctl("show", "-p", "SubState", "--value", SERVICE)
    service_stopped = (service, substate) in {("inactive", "dead"), ("failed", "failed")} and main_pid == "0"
    gate.result(service_stopped, f"{SERVICE} is stopped with no MainPID", f"{SERVICE} is {service or 'unknown'} with MainPID {main_pid or 'unknown'}")
    timer = _systemctl("is-active", WATCHDOG_TIMER)
    guarded = timer == "active" and stopped and _guarded_watchdog_safe(app_dir, control_file)
    gate.result(
        timer == "inactive" or guarded,
        f"{WATCHDOG_TIMER} is inactive or protected by the verified stopped-state lock",
        f"{WATCHDOG_TIMER} is {timer or 'unknown'} without a verified stopped-state lock and watchdog",
    )
    watchdog = _systemctl("is-active", WATCHDOG_SERVICE)
    gate.result(
        watchdog == "inactive" or (guarded and watchdog in {"active", "activating"}),
        f"{WATCHDOG_SERVICE} is inactive or blocked by the verified stopped-state lock",
        f"{WATCHDOG_SERVICE} is {watchdog or 'unknown'}; wait for the current run to finish",
    )


def check_transition_services(gate: Gate, app_dir: Path, backup_dir: Path, proc_root: Path) -> None:
    """No safety-critical process may run (old code) across the fast-forward."""
    records, why = read_service_evidence(backup_dir)
    if gate.result(records is not None, "pre-deployment unit states were recorded (operator evidence)", why):
        gate.result(
            risk_service_was_running(records) is not None,
            f"recorded {RISK_SERVICE} state is unambiguous (operator evidence)",
            f"recorded {RISK_SERVICE} state is ambiguous; resolve it before deploying",
        )
    load, active = _unit_state(RISK_SERVICE)
    gate.result(
        load in {"loaded", "not-found"} and active == "inactive",
        f"{RISK_SERVICE} is inactive (systemd: {load}/{active})",
        f"{RISK_SERVICE} must be stopped before the fast-forward (systemd: {load or 'unknown'}/{active or 'unknown'})",
    )
    try:
        processes = scan_app_processes(proc_root, app_dir)
    except (OSError, ValueError, IndexError) as exc:
        gate.result(False, "", f"process table could not be read reliably ({type(exc).__name__})")
        return
    gate.result(
        not processes,
        "no main, risk or app-directory python process is running (read from /proc)",
        "safety-critical process(es) still running old code: "
        + ", ".join(f"{p['kind']} pid {p['pid']}" for p in processes[:10]),
    )


def check_running(
    gate: Gate, app_dir: Path, target: str, backup_dir: Path, env_file: Path,
    control_file: Path, proc_root: Path, *, operator_resumed: bool = False,
) -> None:
    """After startup: every safety-critical process runs the approved release."""
    if not gate.result(
        re.fullmatch(r"[0-9a-f]{40}", target) is not None,
        "target is a full 40-character commit hash",
        "target must be a full 40-character lowercase commit hash",
    ):
        return
    head = _git(app_dir, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
    gate.result(head == target, "HEAD equals the approved release", "HEAD is not the approved release")
    entry = _git(app_dir, "reflog", "-1", "--date=unix", "--format=%H %gd", "HEAD").stdout.strip()
    match = re.fullmatch(r"([0-9a-f]{40}) HEAD@\{(\d+)\}", entry)
    if not gate.result(
        match is not None and match.group(1) == target,
        "latest HEAD change is the move to the approved release",
        "cannot establish when HEAD moved to the approved release (reflog)",
    ):
        return
    moved_at = int(match.group(2))
    status = _git(app_dir, "status", "--porcelain=v1", "--untracked-files=no")
    gate.result(status.returncode == 0 and not status.stdout.strip(),
                "no modified tracked files", "tracked files are modified or git status failed")
    check_live_buys(gate, app_dir, env_file, target)
    gate.result(
        not os.path.lexists(Path(f"{control_file}.pending")),
        "no watchdog control transition is pending",
        "watchdog control transition is incomplete (.pending exists)",
    )
    if operator_resumed:
        gate.result(
            _regular_file(control_file) and control_file.read_bytes() == b"allowed-v1\n",
            "operator resumed control for the buys-off start",
            "watchdog control is not 'allowed' for the explicitly resumed start",
        )
    else:
        gate.result(
            _regular_file(control_file) and control_file.read_bytes() == b"stopped-v1\n",
            "watchdog recovery is still held stopped during verification",
            "watchdog control is not 'stopped'; resume only after this verification passes",
        )
    for unit in (WATCHDOG_TIMER, WATCHDOG_SERVICE):
        state = _systemctl("is-active", unit)
        gate.result(state == "inactive", f"{unit} is inactive", f"{unit} is {state or 'unknown'}, expected inactive")

    records, why = read_service_evidence(backup_dir)
    risk_expected = risk_service_was_running(records) if records else None
    if not gate.result(risk_expected is not None, "pre-deployment risk-service state is known (operator evidence)",
                       why or f"recorded {RISK_SERVICE} state is ambiguous"):
        return
    try:
        processes = scan_app_processes(proc_root, app_dir)
    except (OSError, ValueError, IndexError) as exc:
        gate.result(False, "", f"process table could not be read reliably ({type(exc).__name__})")
        return
    app = app_dir.resolve()
    stale = [p for p in processes if p["started"] < moved_at]
    gate.result(
        not stale,
        "no app process started before the fast-forward (read from /proc)",
        "process(es) started before the fast-forward still running: "
        + ", ".join(f"{p['kind']} pid {p['pid']}" for p in stale[:10]),
    )
    for unit, kind, expected in ((SERVICE, "main", True), (RISK_SERVICE, "risk", risk_expected)):
        load, active = _unit_state(unit)
        main_pid = _systemctl("show", "-p", "MainPID", "--value", unit)
        matching = [p for p in processes if p["kind"] == kind]
        if expected:
            ok = (
                active == "active" and main_pid.isdigit() and len(matching) == 1
                and matching[0]["pid"] == int(main_pid)
                and matching[0]["started"] >= moved_at and matching[0]["cwd"] == app
            )
            gate.result(
                ok,
                f"{unit} runs the approved release (MainPID started after the fast-forward, from {app})",
                f"{unit} is not verifiably running the approved release "
                f"(systemd {load or 'unknown'}/{active or 'unknown'}, MainPID {main_pid or '?'}, "
                f"{len(matching)} {kind} process(es))",
            )
        else:
            gate.result(
                active == "inactive" and load in {"loaded", "not-found"} and not matching,
                f"{unit} stays stopped as before the deployment",
                f"{unit} was not running before the deployment but is now {active or 'unknown'} "
                f"with {len(matching)} process(es)",
            )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_backup(gate: Gate, backup_dir: Path, control_file: Path, target: str) -> None:
    backup = backup_dir / "trading.db"
    if not gate.result(
        _regular_file(backup) and backup.stat().st_size > 0,
        "backup database exists",
        "backup $BK/trading.db is missing, empty or not a regular file",
    ):
        return
    log_file = backup_dir / "backup.log"
    lines = log_file.read_text(encoding="utf-8").splitlines() if _regular_file(log_file) else []
    shas = [m.group(1) for m in (_SHA_LINE.match(line.strip()) for line in lines) if m]
    if not gate.result(
        "BACKUP OK" in (line.strip() for line in lines) and len(shas) == 1,
        "backup utility reported BACKUP OK with one SHA-256",
        "$BK/backup.log does not show BACKUP OK with exactly one sha256 line",
    ):
        return
    integrity = [line.strip() for line in lines if line.strip().startswith("destination_integrity:")]
    gate.result(
        integrity == ["destination_integrity: ok"],
        "backup utility recorded destination integrity ok",
        "$BK/backup.log does not show exactly one destination_integrity: ok",
    )
    actual = _sha256(backup)
    gate.result(actual == shas[0], "backup SHA-256 matches the utility's record",
                "backup SHA-256 does not match the utility's record")
    independent = backup_dir / "trading.db.sha256"
    recorded = independent.read_text(encoding="utf-8").split()[:1] if _regular_file(independent) else []
    gate.result(recorded == [actual], "independent sha256sum record matches",
                "$BK/trading.db.sha256 is missing or does not match the backup")
    if _regular_file(control_file):
        gate.result(
            backup.stat().st_mtime >= control_file.stat().st_mtime,
            "backup was taken after the operator stop",
            "backup predates the recorded operator stop",
        )
    rehearsal = backup_dir / "migration-rehearsal.txt"
    text = rehearsal.read_text(encoding="utf-8") if _regular_file(rehearsal) else ""
    gate.result(
        f"REHEARSAL OK target={target}" in text.splitlines(),
        "migration rehearsal recorded for this target",
        "migration rehearsal record for this target is missing ($BK/migration-rehearsal.txt)",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--app-dir", type=Path, default=DEFAULT_APP_DIR)
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    parser.add_argument("--control-file", type=Path, default=DEFAULT_CONTROL_FILE)
    parser.add_argument("--proc-root", type=Path, default=DEFAULT_PROC_ROOT)
    parser.add_argument(
        "--verify-running", action="store_true",
        help="post-startup mode: verify the services run the approved release (does not replace the pre-transition gate)",
    )
    parser.add_argument(
        "--operator-resumed", action="store_true",
        help="with --verify-running, verify an explicitly resumed buys-off start while watchdog units remain inactive",
    )
    args = parser.parse_args(argv)
    if args.operator_resumed and not args.verify_running:
        parser.error("--operator-resumed requires --verify-running")
    gate = Gate()
    try:
        if args.verify_running:
            check_running(gate, args.app_dir, args.target, args.backup_dir, args.env_file,
                          args.control_file, args.proc_root, operator_resumed=args.operator_resumed)
        else:
            check_revision(gate, args.app_dir, args.target, args.backup_dir)
            check_worktree(gate, args.app_dir, args.target, args.backup_dir)
            check_live_buys(gate, args.app_dir, args.env_file, args.target)
            check_operator_stop(gate, args.control_file, args.app_dir)
            check_transition_services(gate, args.app_dir, args.backup_dir, args.proc_root)
            check_backup(gate, args.backup_dir, args.control_file, args.target)
    except Exception as exc:  # noqa: BLE001
        print(f"DEPLOY GATE ERROR: {type(exc).__name__}; nothing was changed", file=sys.stderr)
        return 2
    stage = "RUNNING-RELEASE CHECK" if args.verify_running else "DEPLOY GATE"
    if gate.failures:
        print(f"{stage} FAILED: {len(gate.failures)} check(s) failed; do not proceed")
        return 1
    print(f"{stage} PASSED for {args.target} (operator evidence + read-only systemd/proc/git checks; "
          "production verification remains the operator's responsibility)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
