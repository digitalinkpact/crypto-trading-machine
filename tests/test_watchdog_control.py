from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scripts import operator_control_attestation as attestation


ROOT = Path(__file__).resolve().parents[1]
CONTROL = ROOT / "scripts" / "watchdog_control.sh"
WATCHDOG = ROOT / "scripts" / "watchdog.sh"


@pytest.fixture
def control_env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        """#!/usr/bin/env bash
set -eu
case "$1" in
  cat) exit 0 ;;
  is-active) echo failed; exit 3 ;;
  stop)
    cat "$WATCHDOG_CONTROL_STATE_FILE" > "$FAKE_STOP_OBSERVED"
    echo "$*" >> "$FAKE_SERVICE_LOG"
    if [[ -n "${FAKE_STOP_STARTED:-}" ]]; then
      touch "$FAKE_STOP_STARTED"
      while [[ ! -e "$FAKE_STOP_RELEASE" ]]; do sleep 0.02; done
    fi
    exit "${FAKE_STOP_RESULT:-0}" ;;
  restart)
    echo "$*" >> "$FAKE_SERVICE_LOG"
    if [[ -n "${FAKE_RESTART_STARTED:-}" ]]; then
      touch "$FAKE_RESTART_STARTED"
      while [[ ! -e "$FAKE_RESTART_RELEASE" ]]; do sleep 0.02; done
    fi
    exit 0 ;;
  *) exit 2 ;;
esac
""",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    sync = bin_dir / "sync"
    sync.write_text(
        """#!/usr/bin/env bash
if [[ -n "${FAKE_SYNC_COUNTER:-}" ]]; then
  n=0
  [[ ! -f "$FAKE_SYNC_COUNTER" ]] || read -r n < "$FAKE_SYNC_COUNTER"
  n=$((n + 1))
  echo "$n" > "$FAKE_SYNC_COUNTER"
  [[ "$n" != "${FAKE_SYNC_FAIL_AT:-0}" ]] || exit 1
fi
if [[ -n "${FAKE_SYNC_STARTED:-}" ]]; then
  touch "$FAKE_SYNC_STARTED"
  while [[ ! -e "$FAKE_SYNC_RELEASE" ]]; do sleep 0.02; done
fi
exec /usr/bin/sync "$@"
""",
        encoding="utf-8",
    )
    sync.chmod(0o755)
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
        "WATCHDOG_CONTROL_STATE_FILE": str(tmp_path / "control-state"),
        "WATCHDOG_RESTART_STATE_FILE": str(tmp_path / "last-restart"),
        "FAKE_STOP_OBSERVED": str(tmp_path / "stop-observed"),
        "FAKE_SERVICE_LOG": str(tmp_path / "service-log"),
    })
    return env


def _run(script, env, *args):
    return subprocess.run(
        ["/bin/bash", str(script), *args], env=env, cwd=ROOT,
        capture_output=True, text=True, timeout=15, check=False,
    )


def _wait_for(path):
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert path.exists(), f"timed out waiting for {path}"


def _calls(env):
    path = Path(env["FAKE_SERVICE_LOG"])
    return path.read_text().splitlines() if path.exists() else []


def test_stop_persists_before_service_stop_and_survives_repeated_watchdogs(control_env):
    assert _run(CONTROL, control_env, "resume").returncode == 0
    assert _run(CONTROL, control_env, "stop").returncode == 0
    assert Path(control_env["FAKE_STOP_OBSERVED"]).read_text() == "stopped-v1\n"
    for _ in range(3):
        result = _run(WATCHDOG, control_env)
        assert result.returncode == 0
        assert "OPERATOR_STOP" in result.stdout
    assert _calls(control_env) == ["stop crypto-bot.service"]


def test_simulated_reboot_keeps_stop_intent(control_env):
    assert _run(CONTROL, control_env, "stop").returncode == 0
    rebooted_env = {
        key: value for key, value in control_env.items()
        if not key.startswith("FAKE_")
    }
    rebooted_env.update({
        "FAKE_SERVICE_LOG": control_env["FAKE_SERVICE_LOG"],
        "FAKE_STOP_OBSERVED": control_env["FAKE_STOP_OBSERVED"],
    })
    result = _run(WATCHDOG, rebooted_env)
    assert "OPERATOR_STOP" in result.stdout
    assert _calls(control_env) == ["stop crypto-bot.service"]


@pytest.mark.parametrize("contents", [None, "", "allowed-v1", "unknown\n", "allowed-v1\nextra\n"])
def test_missing_or_malformed_control_state_blocks_recovery(control_env, contents):
    if contents is not None:
        Path(control_env["WATCHDOG_CONTROL_STATE_FILE"]).write_text(contents)
    result = _run(WATCHDOG, control_env)
    assert "OPERATOR_STATE_UNAVAILABLE" in result.stdout
    assert _calls(control_env) == []


@pytest.mark.parametrize("target", ["state", "lock"])
def test_control_state_and_lock_symlinks_fail_closed(control_env, tmp_path, target):
    state = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    real = tmp_path / "other"
    real.write_text("allowed-v1\n")
    if target == "state":
        state.symlink_to(real)
    else:
        state.write_text("allowed-v1\n")
        Path(f"{state}.lock").symlink_to(real)
    assert "OPERATOR_STATE_UNAVAILABLE" in _run(WATCHDOG, control_env).stdout
    assert _calls(control_env) == []


def test_explicit_resume_authorizes_failed_service_without_starting_it(control_env):
    assert _run(CONTROL, control_env, "stop").returncode == 0
    result = _run(CONTROL, control_env, "resume")
    assert result.returncode == 0
    assert _calls(control_env) == ["stop crypto-bot.service"]
    result = _run(WATCHDOG, control_env)
    assert result.returncode == 0
    assert _calls(control_env) == ["stop crypto-bot.service", "restart crypto-bot.service"]


def test_stop_recording_failure_does_not_stop_service(control_env):
    mktemp = Path(control_env["PATH"].split(os.pathsep)[0]) / "mktemp"
    mktemp.write_text("#!/usr/bin/env bash\nexit 1\n")
    mktemp.chmod(0o755)
    result = _run(CONTROL, control_env, "stop")
    assert result.returncode != 0
    assert "service stop not attempted" in result.stderr
    assert _calls(control_env) == []


def test_failed_service_stop_keeps_persistent_suppression(control_env):
    control_env["FAKE_STOP_RESULT"] = "1"
    result = _run(CONTROL, control_env, "stop")
    assert result.returncode != 0
    assert "stop intent remains in force" in result.stderr
    assert "OPERATOR_STOP" in _run(WATCHDOG, control_env).stdout
    assert _calls(control_env) == ["stop crypto-bot.service"]


def test_incomplete_resume_after_state_write_remains_fail_closed(control_env, tmp_path):
    assert _run(CONTROL, control_env, "stop").returncode == 0
    failing_env = {
        **control_env, "FAKE_SYNC_COUNTER": str(tmp_path / "sync-count"),
        "FAKE_SYNC_FAIL_AT": "4",
    }
    result = _run(CONTROL, failing_env, "resume")
    assert result.returncode != 0
    assert Path(f"{control_env['WATCHDOG_CONTROL_STATE_FILE']}.pending").exists()
    assert "OPERATOR_STATE_UNAVAILABLE" in _run(WATCHDOG, control_env).stdout
    assert _calls(control_env) == ["stop crypto-bot.service"]
    assert _run(CONTROL, control_env, "resume").returncode == 0
    assert not Path(f"{control_env['WATCHDOG_CONTROL_STATE_FILE']}.pending").exists()


def test_stop_serializes_resume_and_repeated_watchdogs(control_env, tmp_path):
    assert _run(CONTROL, control_env, "resume").returncode == 0
    stop_env = {**control_env, "FAKE_STOP_STARTED": str(tmp_path / "started"),
                "FAKE_STOP_RELEASE": str(tmp_path / "release")}
    stop = subprocess.Popen(
        ["/bin/bash", str(CONTROL), "stop"], env=stop_env, cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    resume = None
    try:
        _wait_for(tmp_path / "started")
        assert Path(control_env["FAKE_STOP_OBSERVED"]).read_text() == "stopped-v1\n"
        resume = subprocess.Popen(
            ["/bin/bash", str(CONTROL), "resume"], env=control_env, cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2):
            assert "OPERATOR_STATE_UNAVAILABLE" in _run(WATCHDOG, control_env).stdout
        assert resume.poll() is None
        assert _calls(control_env) == ["stop crypto-bot.service"]
    finally:
        (tmp_path / "release").touch()
        stop.communicate(timeout=10)
        if resume is not None:
            resume.communicate(timeout=10)
    assert stop.returncode == 0
    assert resume is not None and resume.returncode == 0
    assert Path(control_env["WATCHDOG_CONTROL_STATE_FILE"]).read_text() == "allowed-v1\n"


def test_watchdog_cannot_restart_while_resume_is_in_progress(control_env, tmp_path):
    assert _run(CONTROL, control_env, "stop").returncode == 0
    resume_env = {**control_env, "FAKE_SYNC_STARTED": str(tmp_path / "sync-started"),
                  "FAKE_SYNC_RELEASE": str(tmp_path / "sync-release")}
    resume = subprocess.Popen(
        ["/bin/bash", str(CONTROL), "resume"], env=resume_env, cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        _wait_for(tmp_path / "sync-started")
        assert "OPERATOR_STATE_UNAVAILABLE" in _run(WATCHDOG, control_env).stdout
        assert _calls(control_env) == ["stop crypto-bot.service"]
    finally:
        (tmp_path / "sync-release").touch()
        resume.communicate(timeout=10)
    assert resume.returncode == 0


def test_stop_waits_for_existing_watchdog_recovery_then_suppresses_later_runs(control_env, tmp_path):
    assert _run(CONTROL, control_env, "resume").returncode == 0
    recovery_env = {
        **control_env, "FAKE_RESTART_STARTED": str(tmp_path / "restart-started"),
        "FAKE_RESTART_RELEASE": str(tmp_path / "restart-release"),
    }
    watchdog = subprocess.Popen(
        ["/bin/bash", str(WATCHDOG)], env=recovery_env, cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    stop = None
    try:
        _wait_for(tmp_path / "restart-started")
        stop = subprocess.Popen(
            ["/bin/bash", str(CONTROL), "stop"], env=control_env, cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.1)
        assert stop.poll() is None
        assert _calls(control_env) == ["restart crypto-bot.service"]
    finally:
        (tmp_path / "restart-release").touch()
        watchdog.communicate(timeout=10)
        if stop is not None:
            stop.communicate(timeout=10)
    assert watchdog.returncode == 0
    assert stop is not None and stop.returncode == 0
    assert _calls(control_env) == ["restart crypto-bot.service", "stop crypto-bot.service"]
    assert "OPERATOR_STOP" in _run(WATCHDOG, control_env).stdout


def test_guard_serializes_actual_stop_and_skips_watchdog_recovery(
    monkeypatch, control_env, tmp_path,
):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    assert _run(CONTROL, control_env, "resume").returncode == 0
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    started, release = tmp_path / "guard-started", tmp_path / "guard-release"
    command = [
        sys.executable, "-c",
        "import pathlib,sys,time; s=pathlib.Path(sys.argv[1]); r=pathlib.Path(sys.argv[2]);"
        " s.touch();\nwhile not r.exists(): time.sleep(0.01)",
        str(started), str(release),
    ]
    stop = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        guarded = pool.submit(attestation.guard, control, command)
        try:
            _wait_for(started)
            stop = subprocess.Popen(
                ["/bin/bash", str(CONTROL), "stop"], env=control_env, cwd=ROOT,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            result = _run(WATCHDOG, control_env)
            assert "OPERATOR_STATE_UNAVAILABLE" in result.stdout
            assert stop.poll() is None
            assert control.read_text() == "allowed-v1\n"
            assert _calls(control_env) == []
        finally:
            release.touch()
            assert guarded.result(timeout=10) == 0
            if stop is not None:
                stop.communicate(timeout=10)
    assert stop is not None and stop.returncode == 0
    assert control.read_text() == "stopped-v1\n"
    assert _calls(control_env) == ["stop crypto-bot.service"]
    assert "OPERATOR_STOP" in _run(WATCHDOG, control_env).stdout


def test_guarded_watchdog_control_cannot_take_the_same_lock(monkeypatch, control_env):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("allowed-v1\n")
    command = [
        "/bin/bash", "-c",
        'source "$1"; WATCHDOG_CONTROL_STATE_FILE="$2"; '
        'WATCHDOG_CONTROL_LOCK_FILE="${WATCHDOG_CONTROL_STATE_FILE}.lock"; watchdog_control_lock 0',
        "probe", str(CONTROL), str(control),
    ]

    assert attestation.guard(control, command) != 0


def test_stopped_guard_keeps_watchdog_and_resume_blocked(monkeypatch, control_env, tmp_path):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    for key, value in control_env.items():
        monkeypatch.setenv(key, value)
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("stopped-v1\n")
    started, release = tmp_path / "deployment-started", tmp_path / "deployment-release"
    command = [
        sys.executable, "-c",
        "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch();\n"
        "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.01)",
        str(started), str(release),
    ]
    with ThreadPoolExecutor(max_workers=1) as pool:
        guarded = pool.submit(attestation.guard_stopped, control, command)
        try:
            _wait_for(started)
            assert "OPERATOR_STATE_UNAVAILABLE" in _run(WATCHDOG, control_env).stdout
            assert _calls(control_env) == []
            assert control.read_text() == "stopped-v1\n"
        finally:
            release.touch()
            assert guarded.result(timeout=10) == 0
    assert control.read_text() == "stopped-v1\n"


def test_stopped_guard_passes_locked_descriptor_to_child(monkeypatch, control_env):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("stopped-v1\n")
    command = [sys.executable, "-c", (
        "import fcntl,os,sys; fd=int(os.environ['PROFITSTREAM_STOP_GUARD_FD']); "
        "assert os.path.samestat(os.fstat(fd),os.stat(sys.argv[1])); "
        "fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)"
    ), str(control) + ".lock"]
    assert attestation.guard_stopped(control, command) == 0


def test_stopped_guard_child_can_verify_inherited_lock(monkeypatch, control_env):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("stopped-v1\n")
    command = [sys.executable, "-c", (
        "import sys; from pathlib import Path; from scripts.deploy_gate import _stopped_guard_lock_held; "
        "sys.exit(0 if _stopped_guard_lock_held(Path(sys.argv[1])) else 1)"
    ), str(control)]
    assert attestation.guard_stopped(control, command) == 0
    assert Path(str(control) + ".lock").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("state", [None, "allowed-v1\n", "stopped-v1\nextra\n"])
def test_stopped_guard_rejects_non_stopped_control(monkeypatch, control_env, state):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    if state is not None:
        control.write_text(state)
    with pytest.raises(attestation.AttestationError):
        attestation.guard_stopped(control, [sys.executable, "-c", "raise SystemExit(0)"])
    assert _calls(control_env) == []


@pytest.mark.parametrize("operation", ["stop", "resume", "status"])
def test_guarded_control_commands_fail_promptly_without_mutation(
    monkeypatch, control_env, operation,
):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    for key, value in control_env.items():
        monkeypatch.setenv(key, value)
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("allowed-v1\n")

    result = attestation.guard(control, ["timeout", "2", "/bin/bash", str(CONTROL), operation])

    assert result != 124, "nested control command blocked on the guard's lock"
    assert result != 0
    assert control.read_text() == "allowed-v1\n"
    assert _calls(control_env) == []


def test_guarded_command_cannot_control_a_different_environment_path(monkeypatch, control_env, tmp_path):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    for key, value in control_env.items():
        monkeypatch.setenv(key, value)
    env_control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    env_control.write_text("allowed-v1\n")
    guarded_control = tmp_path / "explicit-control"
    guarded_control.write_text("allowed-v1\n")

    result = attestation.guard(guarded_control, ["/bin/bash", str(CONTROL), "stop"])

    assert result != 0
    assert env_control.read_text() == "allowed-v1\n"
    assert _calls(control_env) == []


def test_guard_passes_its_absolute_control_path_to_command(monkeypatch, control_env, tmp_path):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    monkeypatch.setenv("WATCHDOG_CONTROL_STATE_FILE", control_env["WATCHDOG_CONTROL_STATE_FILE"])
    guarded_control = tmp_path / "explicit-control"
    guarded_control.write_text("allowed-v1\n")
    output = tmp_path / "inherited-path"

    command = [
        sys.executable, "-c",
        "import os,pathlib,sys; pathlib.Path(sys.argv[1]).write_text(os.environ['WATCHDOG_CONTROL_STATE_FILE'])",
        str(output),
    ]
    assert attestation.guard(guarded_control, command) == 0
    assert output.read_text() == str(guarded_control)


@pytest.mark.parametrize("operation", ["issue", "guard"])
def test_nested_attestation_commands_fail_promptly(monkeypatch, control_env, operation):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    for key, value in control_env.items():
        monkeypatch.setenv(key, value)
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("allowed-v1\n")
    nested = [sys.executable, "-m", "scripts.operator_control_attestation", operation]
    if operation == "guard":
        nested += ["--", "true"]

    result = attestation.guard(control, ["timeout", "2", *nested])

    assert result != 124
    assert result != 0
    assert control.read_text() == "allowed-v1\n"


def test_guard_context_is_not_a_security_boundary(monkeypatch, control_env):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    for key, value in control_env.items():
        monkeypatch.setenv(key, value)
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("allowed-v1\n")

    result = attestation.guard(control, [
        "env", "-u", "PROFITSTREAM_CONTROL_GUARD_ACTIVE",
        "timeout", "1", "/bin/bash", str(CONTROL), "stop",
    ])

    assert result == 124
    assert control.read_text() == "allowed-v1\n"
    assert _calls(control_env) == []


def test_attestation_lock_timeout_then_succeeds_after_release(monkeypatch, tmp_path):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    control = tmp_path / "control-state"
    control.write_text("allowed-v1\n")
    output = tmp_path / "att" / "state"
    with open(f"{control}.lock", "ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(attestation.AttestationError, match="lock is busy"):
            attestation.issue(control, output, lock_wait=0.1)
        assert not output.exists()
    assert attestation.issue(control, output, lock_wait=0.1) == "allowed"


def test_watchdog_recovers_after_guard_releases_lock(monkeypatch, control_env, tmp_path):
    monkeypatch.setattr(attestation, "TRUSTED_UID", os.geteuid())
    control = Path(control_env["WATCHDOG_CONTROL_STATE_FILE"])
    control.write_text("allowed-v1\n")
    started, release = tmp_path / "started", tmp_path / "release"
    command = [
        sys.executable, "-c",
        "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch();"
        "\nwhile not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.01)",
        str(started), str(release),
    ]
    with ThreadPoolExecutor(max_workers=1) as pool:
        guarded = pool.submit(attestation.guard, control, command)
        try:
            _wait_for(started)
            for _ in range(2):
                assert "OPERATOR_STATE_UNAVAILABLE" in _run(WATCHDOG, control_env).stdout
            assert _calls(control_env) == []
        finally:
            release.touch()
            assert guarded.result(timeout=10) == 0
    assert _run(WATCHDOG, control_env).returncode == 0
    assert _calls(control_env) == ["restart crypto-bot.service"]
