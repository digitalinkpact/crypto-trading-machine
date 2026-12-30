"""Deployment tooling cannot destroy work, bypass operator stop or touch SSH access.

Every test runs against temporary git repositories, fake service-manager and
package-manager commands on PATH, and a temporary HOME. Nothing reaches
systemd, SSH files, the network or production.
"""
from __future__ import annotations

import hashlib
import fcntl
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY_NOW = REPO / "scripts" / "deploy-now.sh"
BOOTSTRAP = REPO / "scripts" / "bootstrap_droplet.sh"
GATE = REPO / "scripts" / "deploy_gate.py"
_RECORDED = (
    "git", "systemctl", "apt", "apt-get", "pip", "pip3", "python3", "curl", "sed",
    "cp", "mkdir", "chmod", "ssh", "ssh-keygen", "tee", "rm", "mv", "install",
)
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def test_readonly_preflight_uses_guarded_sqlite_snapshot():
    preflight = (REPO / "scripts" / "preflight_readonly.sh").read_text()

    assert "from scripts.check_live_buy_readiness import _snapshot_connection" in preflight
    assert "with _snapshot_connection(db)" in preflight
    assert 'sqlite3.connect(f"file:{db}?mode=ro"' not in preflight
    assert 'c.execute("PRAGMA journal_mode")' not in preflight
    assert "journal_mode_family_from_header" in preflight
    assert 'PYTHONDONTWRITEBYTECODE=1' in preflight


def test_service_binds_loopback_and_disables_uvicorn_proxy_rewriting():
    unit = (REPO / "deploy/systemd/crypto-bot.service").read_text()
    command = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    assert "--host 127.0.0.1" in command
    assert "--no-proxy-headers" in command


def test_stopped_guard_requires_actual_inherited_lock(tmp_path, monkeypatch):
    from scripts import deploy_gate

    control = tmp_path / "control-state"
    lock_path = tmp_path / "control-state.lock"
    lock_path.touch(mode=0o600)
    with lock_path.open("r+") as lock:
        monkeypatch.setenv("PROFITSTREAM_STOP_GUARD_FD", str(lock.fileno()))
        assert not deploy_gate._stopped_guard_lock_held(control)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        assert deploy_gate._stopped_guard_lock_held(control)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        assert not deploy_gate._stopped_guard_lock_held(control)


@pytest.mark.parametrize("change", [None, "script", "dropin", "env", "path", "control_mode"])
def test_guarded_active_watchdog_requires_verified_execution_context(tmp_path, monkeypatch, change):
    from scripts import deploy_gate

    app = tmp_path / "app"
    scripts = app / "scripts"
    scripts.mkdir(parents=True)
    app.chmod(0o755)
    scripts.chmod(0o755)
    for name in ("watchdog.sh", "watchdog_control.sh"):
        shutil.copy2(REPO / "scripts" / name, scripts / name)
        (scripts / name).chmod(0o755 if name == "watchdog.sh" else 0o644)
    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    control = control_dir / "control-state"
    control.write_text("stopped-v1\n")
    control.chmod(0o600)
    expected = str(scripts / "watchdog.sh")
    properties = {
        "ExecStart": f"{{ path={expected} ; argv[]={expected} ; ignore_errors=no ;",
        "User": "root", "WorkingDirectory": str(app),
        "Environment": "APP_ENV_FILE=/var/lib/crypto-bot/.env",
        "FragmentPath": "/etc/systemd/system/crypto-bot-watchdog.service",
    }
    manager_env = ["LANG=C.UTF-8", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/snap/bin"]
    if change == "script":
        (scripts / "watchdog.sh").write_text("#!/bin/sh\nexit 0\n")
    elif change == "dropin":
        properties["DropInPaths"] = "/etc/systemd/system/override.conf"
    elif change == "env":
        properties["Environment"] += " WATCHDOG_CONTROL_STATE_FILE=/tmp/other"
    elif change == "path":
        manager_env.append("BASH_ENV=/tmp/untrusted")
    elif change == "control_mode":
        control.chmod(0o666)
    monkeypatch.setattr(deploy_gate, "_stopped_guard_lock_held", lambda _control: True)
    monkeypatch.setattr(deploy_gate, "_trusted_search_path", lambda _value: True)
    monkeypatch.setattr(
        deploy_gate, "_checked_systemctl",
        lambda *args: "\n".join(manager_env) if args == ("show-environment",) else properties.get(args[2], ""),
    )
    assert deploy_gate._guarded_watchdog_safe(app, control) is (change is None)


def test_active_timer_is_allowed_only_with_verified_guard(monkeypatch, tmp_path):
    from scripts import deploy_gate

    control = tmp_path / "control-state"
    control.write_text("stopped-v1\n")
    states = {
        ("is-active", deploy_gate.SERVICE): "failed",
        ("show", "-p", "MainPID", "--value", deploy_gate.SERVICE): "0",
        ("show", "-p", "SubState", "--value", deploy_gate.SERVICE): "failed",
        ("is-active", deploy_gate.WATCHDOG_TIMER): "active",
        ("is-active", deploy_gate.WATCHDOG_SERVICE): "active",
    }
    monkeypatch.setattr(deploy_gate, "_systemctl", lambda *args: states.get(args, "unknown"))
    monkeypatch.setattr(deploy_gate, "_guarded_watchdog_safe", lambda *_args: True)
    gate = deploy_gate.Gate()
    deploy_gate.check_operator_stop(gate, control, tmp_path)
    assert gate.failures == []
    monkeypatch.setattr(deploy_gate, "_guarded_watchdog_safe", lambda *_args: False)
    gate = deploy_gate.Gate()
    deploy_gate.check_operator_stop(gate, control, tmp_path)
    assert gate.failures


def test_failed_service_with_unstable_substate_is_not_stopped(monkeypatch, tmp_path):
    from scripts import deploy_gate

    control = tmp_path / "control-state"
    control.write_text("stopped-v1\n")
    states = {
        ("is-active", deploy_gate.SERVICE): "failed",
        ("show", "-p", "MainPID", "--value", deploy_gate.SERVICE): "0",
        ("show", "-p", "SubState", "--value", deploy_gate.SERVICE): "auto-restart",
        ("is-active", deploy_gate.WATCHDOG_TIMER): "inactive",
        ("is-active", deploy_gate.WATCHDOG_SERVICE): "inactive",
    }
    monkeypatch.setattr(deploy_gate, "_systemctl", lambda *args: states.get(args, "unknown"))
    gate = deploy_gate.Gate()
    deploy_gate.check_operator_stop(gate, control, tmp_path)
    assert gate.failures


def test_guarded_active_timer_with_real_lock_descriptor(tmp_path, monkeypatch):
    from scripts import deploy_gate, operator_control_attestation

    app = tmp_path / "app"
    scripts = app / "scripts"
    scripts.mkdir(parents=True)
    app.chmod(0o755)
    scripts.chmod(0o755)
    for name in ("watchdog.sh", "watchdog_control.sh"):
        shutil.copy2(REPO / "scripts" / name, scripts / name)
        (scripts / name).chmod(0o755 if name == "watchdog.sh" else 0o644)
    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    control = control_dir / "control-state"
    control.write_text("stopped-v1\n")
    control.chmod(0o600)
    lock_path = Path(str(control) + ".lock")
    lock_path.touch(mode=0o600)
    expected = str(scripts / "watchdog.sh")
    properties = {
        "ExecStart": f"{{ path={expected} ; argv[]={expected} ; ignore_errors=no ;",
        "User": "root", "WorkingDirectory": str(app),
        "Environment": "APP_ENV_FILE=/var/lib/crypto-bot/.env",
        "FragmentPath": "/etc/systemd/system/crypto-bot-watchdog.service",
    }
    manager_env = "LANG=C.UTF-8\nPATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/snap/bin"
    monkeypatch.setattr(
        deploy_gate, "_checked_systemctl",
        lambda *args: manager_env if args == ("show-environment",) else properties.get(args[2], ""),
    )
    states = {
        ("is-active", deploy_gate.SERVICE): "failed",
        ("show", "-p", "MainPID", "--value", deploy_gate.SERVICE): "0",
        ("show", "-p", "SubState", "--value", deploy_gate.SERVICE): "failed",
        ("is-active", deploy_gate.WATCHDOG_TIMER): "active",
        ("is-active", deploy_gate.WATCHDOG_SERVICE): "inactive",
    }
    monkeypatch.setattr(deploy_gate, "_systemctl", lambda *args: states.get(args, "unknown"))
    monkeypatch.setattr(operator_control_attestation, "TRUSTED_UID", os.geteuid())
    monkeypatch.setattr(deploy_gate, "_trusted_search_path", lambda _value: True)
    with operator_control_attestation._control_lock(control, 1) as lock:
        monkeypatch.setenv("PROFITSTREAM_STOP_GUARD_FD", str(lock.fileno()))
        gate = deploy_gate.Gate()
        deploy_gate.check_operator_stop(gate, control, app)
        assert gate.failures == []
    gate = deploy_gate.Gate()
    deploy_gate.check_operator_stop(gate, control, app)
    assert gate.failures


def test_nginx_template_restricts_hosts_and_overwrites_forwarded_headers():
    template = (REPO / "deploy/nginx/profitstream.conf.template").read_text()
    assert "listen 80 default_server;" in template
    assert "listen 443 ssl default_server;" in template
    assert "ssl_reject_handshake on;" in template
    assert "server_name __PUBLIC_HOST__;" in template
    assert "proxy_pass http://127.0.0.1:8000;" in template
    assert "proxy_set_header Host __PUBLIC_HOST__;" in template
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in template
    assert "proxy_set_header X-Forwarded-Proto https;" in template
    assert "proxy_add_x_forwarded_for" not in template


def test_private_nginx_template_is_loopback_only_and_overwrites_forwarding():
    template = (REPO / "deploy/nginx/profitstream-private.conf.template").read_text()
    assert "listen 127.0.0.1:8443 ssl;" in template
    assert "server_name localhost;" in template
    assert "if ($host != localhost)" in template
    assert "proxy_pass http://127.0.0.1:8000;" in template
    assert "proxy_set_header Host localhost:8443;" in template
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in template
    assert "proxy_set_header X-Forwarded-Proto https;" in template
    assert "proxy_add_x_forwarded_for" not in template


@pytest.mark.parametrize("state, allowed", [
    ("allowed-v1\n", True), ("stopped-v1\n", False),
    ("allowed-v1\nstopped-v1\n", False), ("allowed-v1", False),
])
def test_service_guard_requires_exact_control_state(tmp_path, state, allowed):
    unit = (REPO / "deploy/systemd/crypto-bot.service").read_text()
    line = next(line for line in unit.splitlines() if line.startswith("ExecCondition="))
    command = shlex.split(line.removeprefix("ExecCondition=+"))
    control = tmp_path / "control-state"
    control.write_text(state)
    command[-1] = command[-1].replace("/var/lib/crypto-bot-watchdog/control-state", str(control))
    assert (subprocess.run(command, check=False).returncode == 0) is allowed
    (tmp_path / "control-state.pending").symlink_to(tmp_path / "missing")
    assert subprocess.run(command, check=False).returncode != 0


def test_preflight_database_probe_never_integrity_scans_live_state(tmp_path, monkeypatch, capsys):
    from scripts.check_live_buy_readiness import _snapshot_connection

    script = (REPO / "scripts" / "preflight_readonly.sh").read_text()
    probe = script.split('db = Path(s.data_cache_dir)', 1)[1].split('print("\\n-- positions:")', 1)[0]
    db = tmp_path / "trading.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("INSERT INTO kv VALUES ('saved', '{}')")
    connect = sqlite3.connect
    scans = []

    def guarded_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)

        def authorize(action, pragma, _argument, _database, _trigger):
            if action == sqlite3.SQLITE_PRAGMA and pragma in ("quick_check", "integrity_check"):
                scans.append(pragma)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorize)
        return connection

    monkeypatch.setattr(sqlite3, "connect", guarded_connect)
    namespace = {
        "Path": Path, "sqlite3": sqlite3, "_snapshot_connection": _snapshot_connection,
        "s": SimpleNamespace(data_cache_dir=tmp_path, ledger_mode="live"),
    }
    try:
        exec("db = Path(s.data_cache_dir)" + probe, namespace)
    finally:
        if "c" in namespace:
            namespace["c"].close()
    output = capsys.readouterr().out
    assert "integrity_check: NOT CHECKED" in output
    assert "rows kv: 1" in output
    assert scans == []
    assert not Path(f"{db}-wal").exists()
    assert not Path(f"{db}-shm").exists()


def _digest(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink()
    }


def _recording_bin(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir, log = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir()
    for name in _RECORDED:
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 0\n')
        stub.chmod(0o755)
    return bin_dir, log


def _ssh_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    keys = home / ".ssh" / "authorized_keys"
    keys.write_text("ssh-ed25519 AAAAexisting operator\n")
    keys.chmod(0o600)
    return home


def _worktree_with_local_work(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, **_GIT_ENV}
    for args in (["init", "-q"], ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", *args], cwd=work, check=True, env=env)
    (work / "tracked.txt").write_text("v1\n")
    subprocess.run(["git", "add", "."], cwd=work, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "c1"], cwd=work, check=True, env=env)
    (work / "tracked.txt").write_text("uncommitted local change\n")
    (work / "untracked.txt").write_text("operator notes\n")
    return work


# ── retired deploy-now.sh ────────────────────────────────────────────────


def test_retired_deploy_script_contains_only_refusal():
    lines = [
        line.strip() for line in DEPLOY_NOW.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines, "script must exist and refuse"
    for line in lines:
        assert re.fullmatch(r'echo "[^"$`]*" >&2|exit 1', line), line
    text = DEPLOY_NOW.read_text()
    for forbidden in ("ssh-ed25519", "AAAA", "AGENT_PUBKEY"):
        assert forbidden not in text


@pytest.mark.parametrize("invocation", ["file", "stdin"])
@pytest.mark.parametrize("bypass_env", [{}, {"FORCE": "1", "DEPLOY_FORCE": "1", "ALLOW_UNSAFE_DEPLOY": "1",
                                             "LIVE_BUYS_ENABLED": "true", "SKIP_CHECKS": "1"}])
def test_retired_deploy_script_refuses_without_side_effects(tmp_path, invocation, bypass_env):
    bin_dir, log = _recording_bin(tmp_path)
    home = _ssh_home(tmp_path)
    work = _worktree_with_local_work(tmp_path)
    before_home, before_work = _digest(home), _digest(work)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), **bypass_env}
    command = ["bash", str(DEPLOY_NOW)] if invocation == "file" else ["bash"]
    stdin = None if invocation == "file" else DEPLOY_NOW.read_text()

    result = subprocess.run(command, cwd=work, env=env, input=stdin, capture_output=True,
                            text=True, timeout=30)

    assert result.returncode == 1
    assert "REFUSED" in result.stderr and "DEPLOY_FASTFORWARD_RUNBOOK" in result.stderr
    assert not log.exists(), log.read_text()
    assert _digest(home) == before_home
    assert stat.S_IMODE((home / ".ssh" / "authorized_keys").stat().st_mode) == 0o600
    assert _digest(work) == before_work  # modified and untracked files survive
    assert not (work / ".env").exists()


def test_bootstrap_refuses_on_existing_installation_before_any_command(tmp_path):
    bin_dir, log = _recording_bin(tmp_path)
    work = _worktree_with_local_work(tmp_path)
    before = _digest(work)

    result = subprocess.run(
        ["bash", str(BOOTSTRAP)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(_ssh_home(tmp_path)), "APP_DIR": str(work)},
    )

    assert result.returncode == 1 and "REFUSED: existing installation" in result.stderr
    assert not log.exists(), log.read_text()
    assert _digest(work) == before


def test_bootstrap_preserves_existing_watchdog_control_state(tmp_path):
    bin_dir, log = _recording_bin(tmp_path)
    control_state = tmp_path / "watchdog" / "control-state"
    control_state.parent.mkdir()
    control_state.write_text("stopped-v1\n")
    app_dir = tmp_path / "new-install"

    result = subprocess.run(
        ["bash", str(BOOTSTRAP)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(_ssh_home(tmp_path)),
            "APP_DIR": str(app_dir), "WATCHDOG_CONTROL_STATE_FILE": str(control_state),
        },
    )

    assert result.returncode == 1
    assert "watchdog control state" in result.stderr
    assert control_state.read_text() == "stopped-v1\n"
    assert not log.exists()


def test_bootstrap_provisions_service_environment_and_watchdog_components():
    script = BOOTSTRAP.read_text()

    assert "getent passwd cryptobot" in script and "useradd --system" in script
    assert 'install -m 0600 -o cryptobot -g cryptobot "$APP_DIR/.env.example" /var/lib/crypto-bot/.env' in script
    assert 'chown -R cryptobot:cryptobot "$APP_DIR/data" "$APP_DIR/logs"' in script
    assert 'deploy/systemd/crypto-bot-risk.service' in script
    assert 'deploy/systemd/crypto-bot-watchdog.service' in script
    assert 'deploy/systemd/crypto-bot-watchdog.timer' in script
    assert "systemctl enable --now crypto-bot-watchdog.timer" in script
    assert "systemctl enable crypto-bot-risk.service" not in script


@pytest.mark.parametrize("script", [DEPLOY_NOW, BOOTSTRAP, GATE])
def test_deployment_tooling_never_touches_ssh_authorization(script):
    text = script.read_text()
    assert "authorized_keys" not in text
    assert not re.search(r"ssh-(ed25519|rsa|keygen)|\.ssh/", text)


# ── deploy gate ──────────────────────────────────────────────────────────


class Fixture:
    """A deployable fast-forward with every prerequisite satisfied."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.app = tmp_path / "app"
        self.bk = tmp_path / "bk"
        self.env_file = tmp_path / "service.env"
        self.control = tmp_path / "watchdog" / "control-state"
        self.fake_dir = tmp_path / "systemctl-state"
        self.systemctl_log = tmp_path / "systemctl.log"
        self.app.mkdir()
        self.bk.mkdir()
        self.control.parent.mkdir()
        self.fake_dir.mkdir()
        self.git("init", "-q")
        self.git("config", "commit.gpgsign", "false")
        (self.app / ".gitignore").write_text(".env\n*.log\n")
        self.write("deploy/systemd/crypto-bot.service", "[Service]\nEnvironment=APP_ENV_FILE=/x\n")
        self.write("app/code.py", "v1\n")
        self.prev = self.commit("prev")
        self.write("app/code.py", "v2\n")
        self.write("scripts/new_tool.py", "added by release\n")
        self.target = self.commit("target")
        self.git("update-ref", "refs/remotes/origin/main", self.target)
        self.git("checkout", "-q", "--detach", self.prev)

        (self.bk / "prev_commit").write_text(self.prev + "\n")
        (self.bk / "untracked.txt").write_text("")
        self.env_file.write_text("BINANCE_API_SECRET=super-secret-value\nLIVE_BUYS_ENABLED=false\n")
        self.control.write_bytes(b"stopped-v1\n")
        os.utime(self.control, (1_000_000_000, 1_000_000_000))
        backup = self.bk / "trading.db"
        backup.write_bytes(b"SQLite format 3\x00" + os.urandom(4096))
        sha = hashlib.sha256(backup.read_bytes()).hexdigest()
        (self.bk / "backup.log").write_text(f"BACKUP PROGRESS: 100%\nBACKUP OK\ndestination_integrity: ok\nsha256: {sha}\nstatus: OK\n")
        (self.bk / "trading.db.sha256").write_text(f"{sha}  {backup}\n")
        (self.bk / "migration-rehearsal.txt").write_text(
            f"startup migration seconds: 1.0\nREHEARSAL OK target={self.target}\n"
        )
        for unit in ("crypto-bot.service", "crypto-bot-risk.service",
                     "crypto-bot-watchdog.service", "crypto-bot-watchdog.timer"):
            self.service_state(unit, "inactive")
        self.record_services(risk="active")
        self.proc = tmp_path / "proc"
        self.proc.mkdir()
        (self.proc / "stat").write_text("cpu 0 0 0 0\nbtime 1000000000\n")
        (self.fake_dir / "environment").write_text("PYTHONUNBUFFERED=1 APP_ENV_FILE=/var/lib/crypto-bot/.env\n")
        bin_dir = tmp_path / "fakebin"
        bin_dir.mkdir()
        fake = bin_dir / "systemctl"
        fake.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{self.systemctl_log}"\n'
            'case "$1" in\n'
            f'  is-active) cat "{self.fake_dir}/$2" 2>/dev/null || echo unknown ;;\n'
            '  show) case "$3" in\n'
            f'      Environment) cat "{self.fake_dir}/environment" ;;\n'
            f'      ActiveState) cat "{self.fake_dir}/$5" 2>/dev/null || echo unknown ;;\n'
            f'      LoadState) cat "{self.fake_dir}/$5.load" 2>/dev/null || echo loaded ;;\n'
            f'      MainPID) cat "{self.fake_dir}/$5.mainpid" 2>/dev/null || echo 0 ;;\n'
            f'      SubState) cat "{self.fake_dir}/$5.substate" 2>/dev/null || echo dead ;;\n'
            '      *) echo "unexpected systemctl $*" >&2; exit 99 ;;\n'
            '    esac ;;\n'
            '  *) echo "unexpected systemctl $*" >&2; exit 99 ;;\n'
            "esac\n"
        )
        fake.chmod(0o755)
        self.path = f"{bin_dir}:{os.environ['PATH']}"

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.app, check=True, capture_output=True, text=True,
            env={**os.environ, **_GIT_ENV},
        ).stdout.strip()

    def write(self, rel: str, text: str) -> None:
        path = self.app / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def service_state(self, unit: str, state: str, *, load: str = "loaded", pid: int = 0) -> None:
        (self.fake_dir / unit).write_text(state + "\n")
        (self.fake_dir / f"{unit}.load").write_text(load + "\n")
        (self.fake_dir / f"{unit}.mainpid").write_text(f"{pid}\n")
        (self.fake_dir / f"{unit}.substate").write_text(("dead" if state == "inactive" else state) + "\n")

    def record_services(self, *, risk: str = "active", risk_load: str = "loaded", lines=None) -> None:
        default = [
            "crypto-bot.service load=loaded enabled=enabled active=active",
            f"crypto-bot-risk.service load={risk_load} enabled=enabled active={risk}",
            "crypto-bot-watchdog.service load=loaded enabled=static active=inactive",
            "crypto-bot-watchdog.timer load=loaded enabled=enabled active=active",
        ]
        (self.bk / "services-before.txt").write_text("\n".join(default if lines is None else lines) + "\n")

    def process(self, pid: int, argv: list[str], *, cwd: Path | None = None, started: float) -> None:
        """Simulated /proc/<pid> entry (cmdline, cwd, start time)."""
        base = self.proc / str(pid)
        base.mkdir()
        (base / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (base / "cwd").symlink_to(cwd or self.app)
        ticks = int(round((started - 1_000_000_000) * os.sysconf("SC_CLK_TCK")))
        (base / "stat").write_text(f"{pid} (python3) S " + " ".join(["0"] * 18) + f" {ticks} 0 0\n")

    def run(self, target: str | None = None, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(GATE), "--target", target or self.target,
             "--backup-dir", str(self.bk), "--app-dir", str(self.app),
             "--env-file", str(self.env_file), "--control-file", str(self.control),
             "--proc-root", str(self.proc), *extra],
            capture_output=True, text=True, timeout=120,
            env={"PATH": self.path, "HOME": str(self.tmp), **_GIT_ENV},
        )


@pytest.fixture
def gate(tmp_path):
    return Fixture(tmp_path)


def test_gate_passes_only_when_every_prerequisite_holds_and_changes_nothing(gate):
    before = _digest(gate.tmp)

    result = gate.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"DEPLOY GATE PASSED for {gate.target}" in result.stdout
    assert "FAIL" not in result.stdout
    after = _digest(gate.tmp)
    assert after.pop("systemctl.log")
    assert after == before
    calls = gate.systemctl_log.read_text().splitlines()
    assert calls and all(call.split()[0] in {"is-active", "show"} for call in calls)
    assert gate.git("rev-parse", "HEAD") == gate.prev  # never fast-forwards itself


def _fail(gate, expected: str, target: str | None = None) -> str:
    before = _digest(gate.app)
    result = gate.run(target)
    assert result.returncode == 1, result.stdout + result.stderr
    assert expected in result.stdout, result.stdout
    assert "DEPLOY GATE FAILED" in result.stdout and "PASSED" not in result.stdout
    assert _digest(gate.app) == before
    return result.stdout


@pytest.mark.parametrize("target", ["main", "origin/main", "HEAD", "abc1234", "A" * 40])
def test_ambiguous_target_revision_is_refused(gate, target):
    _fail(gate, "full 40-character", target)


def test_unknown_target_is_refused(gate):
    _fail(gate, "not available locally", "0" * 40)


def test_non_fast_forward_target_is_refused(gate):
    gate.write("app/code.py", "divergent\n")
    divergent = gate.commit("divergent")
    gate.git("update-ref", "refs/remotes/origin/main", divergent)
    gate.git("checkout", "-q", "--detach", gate.target)
    (gate.bk / "prev_commit").write_text(gate.target + "\n")
    _fail(gate, "not a fast-forward", divergent)


def test_target_missing_from_origin_main_is_refused(gate):
    gate.git("update-ref", "refs/remotes/origin/main", gate.prev)
    _fail(gate, "not on the locally fetched origin/main")


def test_head_drift_since_backup_is_refused(gate):
    (gate.bk / "prev_commit").write_text("f" * 40 + "\n")
    _fail(gate, "drifted since backup")


def test_modified_tracked_files_are_refused_and_preserved(gate):
    gate.write("app/code.py", "uncommitted operator fix\n")
    _fail(gate, "tracked file(s) modified")
    assert (gate.app / "app/code.py").read_text() == "uncommitted operator fix\n"


def test_new_untracked_files_are_refused_and_preserved(gate):
    gate.write("notes/hotfix.txt", "keep me\n")
    _fail(gate, "untracked files are unrecorded")
    assert (gate.app / "notes/hotfix.txt").read_text() == "keep me\n"


@pytest.mark.parametrize("ignored", [False, True])
def test_file_the_release_would_overwrite_is_refused(gate, ignored):
    rel = "scripts/new_tool.py"
    if ignored:
        (gate.app / ".git" / "info" / "exclude").write_text("scripts/new_tool.py\n")
    gate.write(rel, "local copy that a checkout would replace\n")
    (gate.bk / "untracked.txt").write_text("" if ignored else rel + "\n")
    _fail(gate, "would overwrite existing untracked/ignored file(s): scripts/new_tool.py")
    assert (gate.app / rel).read_text() == "local copy that a checkout would replace\n"


def test_in_progress_git_operation_is_refused(gate):
    (gate.app / ".git" / "MERGE_HEAD").write_text(gate.target + "\n")
    _fail(gate, "MERGE_HEAD operation is in progress")


@pytest.mark.parametrize(
    ("env_text", "expected"),
    [
        ("LIVE_BUYS_ENABLED=true\n", "is ENABLED in"),
        ("export LIVE_BUYS_ENABLED='YES'\n", "is ENABLED in"),
        ("LIVE_BUYS_ENABLED=false\nLIVE_BUYS_ENABLED=false\n", "more than once"),
        ("LIVE_BUYS_ENABLED=maybe\n", "not a recognised boolean"),
    ],
)
def test_live_buys_must_not_be_enabled_and_secrets_are_not_printed(gate, env_text, expected):
    gate.env_file.write_text("BINANCE_API_SECRET=super-secret-value\n" + env_text)
    output = _fail(gate, expected)
    assert "super-secret-value" not in output and "YES" not in output


def test_missing_service_env_file_is_refused(gate):
    gate.env_file.unlink()
    _fail(gate, "is missing, unreadable")


def test_repo_env_enabling_live_buys_is_refused(gate):
    (gate.app / ".env").write_text("LIVE_BUYS_ENABLED=1\n")
    _fail(gate, "is ENABLED in repo .env")


def test_installed_unit_enabling_live_buys_is_refused(gate):
    (gate.fake_dir / "environment").write_text("APP_ENV_FILE=/x LIVE_BUYS_ENABLED=true\n")
    _fail(gate, "is ENABLED in installed service unit")


def test_target_unit_setting_live_buys_is_refused(gate):
    gate.git("checkout", "-q", gate.target)
    gate.write("deploy/systemd/crypto-bot.service", "[Service]\nEnvironment=LIVE_BUYS_ENABLED=false\n")
    unit_target = gate.commit("unit sets flag")
    gate.git("update-ref", "refs/remotes/origin/main", unit_target)
    gate.git("checkout", "-q", "--detach", gate.prev)
    (gate.bk / "migration-rehearsal.txt").write_text(f"REHEARSAL OK target={unit_target}\n")
    _fail(gate, "target service unit is unreadable or sets LIVE_BUYS_ENABLED", unit_target)


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda g: g.control.write_bytes(b"allowed-v1\n"), "operator stop is not recorded"),
        (lambda g: g.control.unlink(), "operator stop is not recorded"),
        (lambda g: Path(f"{g.control}.pending").write_bytes(b"pending-v1\n"), "transition is incomplete"),
        (lambda g: g.service_state("crypto-bot.service", "active"), "crypto-bot.service is active"),
        (lambda g: g.service_state("crypto-bot.service", "activating"), "crypto-bot.service is activating"),
        (lambda g: g.service_state("crypto-bot-watchdog.timer", "active"), "crypto-bot-watchdog.timer is active"),
    ],
    ids=["allowed", "missing", "pending", "service-active", "service-activating", "timer-active"],
)
def test_coordinated_operator_stop_is_enforced(gate, mutate, expected):
    mutate(gate)
    _fail(gate, expected)


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda g: (g.bk / "trading.db").unlink(), "backup $BK/trading.db is missing"),
        (lambda g: (g.bk / "backup.log").write_text("BACKUP FAILED: timeout\n"), "does not show BACKUP OK"),
        (lambda g: (g.bk / "backup.log").write_text((g.bk / "backup.log").read_text().replace("destination_integrity: ok", "destination_integrity: failed")), "destination_integrity: ok"),
        (lambda g: (g.bk / "backup.log").write_text((g.bk / "backup.log").read_text() + "destination_integrity: ok\n"), "destination_integrity: ok"),
        (lambda g: (g.bk / "trading.db").write_bytes(b"tampered"), "does not match the utility's record"),
        (lambda g: (g.bk / "trading.db.sha256").write_text("0" * 64 + "  x\n"), "trading.db.sha256 is missing or does not match"),
        (lambda g: (g.bk / "trading.db.sha256").unlink(), "trading.db.sha256 is missing or does not match"),
        (lambda g: os.utime(g.control, None), "backup predates the recorded operator stop"),
        (lambda g: (g.bk / "migration-rehearsal.txt").unlink(), "migration rehearsal record"),
        (lambda g: (g.bk / "migration-rehearsal.txt").write_text("REHEARSAL OK target=" + "e" * 40 + "\n"),
         "migration rehearsal record"),
        (lambda g: (g.bk / "migration-rehearsal.txt").write_text("REHEARSAL FAILED\n"), "migration rehearsal record"),
    ],
    ids=["no-backup", "backup-failed", "integrity-failed", "integrity-duplicate", "sha-mismatch", "independent-mismatch", "independent-missing",
         "backup-before-stop", "no-rehearsal", "rehearsal-other-target", "rehearsal-failed"],
)
def test_backup_and_rehearsal_prerequisites_are_enforced(gate, mutate, expected):
    mutate(gate)
    _fail(gate, expected)


def test_multiple_failures_are_all_reported(gate):
    gate.control.write_bytes(b"allowed-v1\n")
    gate.env_file.write_text("LIVE_BUYS_ENABLED=true\n")
    gate.write("app/code.py", "dirty\n")
    output = _fail(gate, "operator stop is not recorded")
    assert "is ENABLED" in output and "tracked file(s) modified" in output


def test_unexpected_error_fails_closed(gate):
    (gate.bk / "migration-rehearsal.txt").write_bytes(b"\xff\xfe not utf-8")
    result = gate.run()
    assert result.returncode == 2
    assert "DEPLOY GATE ERROR" in result.stderr and "PASSED" not in result.stdout


def test_gate_offers_no_way_to_skip_checks():
    result = subprocess.run([sys.executable, str(GATE), "--help"], capture_output=True, text=True, timeout=30)
    options = set(re.findall(r"--[a-z][a-z-]*", result.stdout)) - {"--help"}
    assert options == {"--target", "--backup-dir", "--app-dir", "--env-file", "--control-file",
                       "--proc-root", "--verify-running", "--operator-resumed"}


def test_operator_resumed_cannot_change_predeployment_gate(gate):
    result = gate.run(None, "--operator-resumed")
    assert result.returncode == 2
    assert "--operator-resumed requires --verify-running" in result.stderr
    source = GATE.read_text()
    for mutating in ('"fetch"', '"merge",', '"checkout"', '"reset"', '"clean"', '"stash"', '"restart"',
                     '"start"', '"stop"', "write_text(", "write_bytes(", "unlink(", "os.remove", "shutil"):
        assert mutating not in source


# ── crypto-bot-risk and process coordination (pre-transition gate) ───────

RUNBOOK = REPO / "docs" / "DEPLOY_FASTFORWARD_RUNBOOK.md"
MAIN_ARGV = ["/opt/crypto-trading-machine/.venv/bin/uvicorn", "app.main:app", "--port", "8000"]
RISK_ARGV = ["/opt/crypto-trading-machine/.venv/bin/python", "-m", "app.trading.risk_loop"]


@pytest.mark.parametrize(
    ("state", "load"),
    [("active", "loaded"), ("activating", "loaded"), ("deactivating", "loaded"),
     ("failed", "loaded"), ("unknown", "loaded"), ("inactive", "masked")],
)
def test_risk_service_must_be_verifiably_stopped_before_transition(gate, state, load):
    gate.service_state("crypto-bot-risk.service", state, load=load)
    _fail(gate, "crypto-bot-risk.service must be stopped before the fast-forward")


def test_risk_service_not_installed_is_accepted_when_recorded(gate):
    gate.service_state("crypto-bot-risk.service", "inactive", load="not-found")
    gate.record_services(risk="inactive", risk_load="not-found")
    assert gate.run().returncode == 0


@pytest.mark.parametrize("state", ["active", "activating"])
def test_watchdog_run_in_progress_blocks_transition(gate, state):
    gate.service_state("crypto-bot-watchdog.service", state)
    _fail(gate, "crypto-bot-watchdog.service is " + state)


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda g: (g.bk / "services-before.txt").unlink(), "services-before.txt (operator-recorded unit states) is missing"),
        (lambda g: g.record_services(lines=["garbage"]), "malformed or duplicate line"),
        (lambda g: g.record_services(lines=[
            "crypto-bot.service load=loaded enabled=enabled active=active"] * 2), "malformed or duplicate line"),
        (lambda g: g.record_services(lines=[
            "crypto-bot.service load=loaded enabled=enabled active=active",
            "crypto-bot-risk.service load=loaded enabled=enabled active=active"]), "must record exactly"),
        (lambda g: g.record_services(risk="failed"), "recorded crypto-bot-risk.service state is ambiguous"),
        (lambda g: g.record_services(risk="weird"), "recorded state of crypto-bot-risk.service is unknown"),
        (lambda g: g.record_services(risk_load="masked"), "recorded state of crypto-bot-risk.service is unknown"),
    ],
    ids=["missing", "malformed", "duplicate", "incomplete", "risk-failed", "risk-unknown", "risk-masked"],
)
def test_risk_service_evidence_is_mandatory_and_unambiguous(gate, mutate, expected):
    mutate(gate)
    _fail(gate, expected)


@pytest.mark.parametrize(
    ("argv", "cwd", "kind"),
    [
        (MAIN_ARGV, None, "main"),
        (RISK_ARGV, None, "risk"),
        (["python3", "-m", "scripts.check_live_buy_readiness"], None, "app-python"),
        (["/usr/bin/python3.12", "monitor.py"], "app/sub", "app-python"),
        (RISK_ARGV, "/tmp", "risk"),
    ],
    ids=["main", "risk", "app-script", "app-subdir", "risk-elsewhere"],
)
def test_lingering_app_process_blocks_transition(gate, argv, cwd, kind):
    where = None if cwd is None else (gate.app / cwd if not cwd.startswith("/") else Path(cwd))
    if where is not None:
        where.mkdir(parents=True, exist_ok=True)
    gate.process(4321, argv, cwd=where, started=1_000_000_100)
    _fail(gate, f"{kind} pid 4321")


def test_unrelated_processes_do_not_block_transition(gate, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    gate.process(100, ["/usr/bin/python3", "unrelated.py"], cwd=other, started=1_000_000_100)
    gate.process(101, ["/bin/bash"], cwd=gate.app, started=1_000_000_100)  # operator shell in $APP
    gate.process(102, [""], cwd=Path("/"), started=1_000_000_100)          # kernel thread
    assert gate.run().returncode == 0


def test_unreadable_process_table_fails_closed(gate):
    (gate.proc / "stat").unlink()
    _fail(gate, "process table could not be read reliably")


# ── post-start verification (--verify-running) ───────────────────────────


def _deploy(gate, *, risk_running=True, main_started=None, risk_started=None):
    gate.git("merge", "-q", "--ff-only", gate.target)
    moved = int(gate.git("reflog", "-1", "--date=unix", "--format=%gd", "HEAD").split("{")[1].rstrip("}"))
    gate.service_state("crypto-bot.service", "active", pid=4242)
    gate.process(4242, MAIN_ARGV, started=main_started if main_started is not None else moved + 5)
    if risk_running:
        gate.service_state("crypto-bot-risk.service", "active", pid=4343)
        gate.process(4343, RISK_ARGV, started=risk_started if risk_started is not None else moved + 30)
    return moved


def _verify(gate, target=None):
    return gate.run(target, "--verify-running")


def _verify_fails(gate, expected, target=None):
    before = _digest(gate.app)
    result = _verify(gate, target)
    assert result.returncode == 1, result.stdout + result.stderr
    assert expected in result.stdout, result.stdout
    assert "RUNNING-RELEASE CHECK FAILED" in result.stdout and "PASSED" not in result.stdout
    assert _digest(gate.app) == before
    return result.stdout


@pytest.mark.parametrize("risk_recorded", ["active", "inactive"])
def test_verify_running_passes_when_all_services_run_the_release(gate, risk_recorded):
    gate.record_services(risk=risk_recorded)
    _deploy(gate, risk_running=risk_recorded == "active")
    before = _digest(gate.tmp)

    result = _verify(gate)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"RUNNING-RELEASE CHECK PASSED for {gate.target}" in result.stdout
    assert "operator evidence" in result.stdout
    after = _digest(gate.tmp)
    after.pop("systemctl.log")
    assert after == {k: v for k, v in before.items() if k != "systemctl.log"}
    calls = gate.systemctl_log.read_text().splitlines()
    assert all(call.split()[0] in {"is-active", "show"} for call in calls)


def test_verify_running_requires_the_previously_running_risk_service(gate):
    _deploy(gate, risk_running=False)
    _verify_fails(gate, "crypto-bot-risk.service is not verifiably running the approved release")


@pytest.mark.parametrize("blocker", [None, "pending", "timer", "buys"])
def test_verify_running_explicit_operator_resume_keeps_recovery_and_buys_off(gate, blocker):
    _deploy(gate)
    gate.control.write_bytes(b"allowed-v1\n")
    if blocker == "pending":
        gate.control.with_name(gate.control.name + ".pending").touch()
    elif blocker == "timer":
        gate.service_state("crypto-bot-watchdog.timer", "active")
    elif blocker == "buys":
        gate.env_file.write_text("LIVE_BUYS_ENABLED=true\n")

    result = gate.run(None, "--verify-running", "--operator-resumed")

    assert result.returncode == (0 if blocker is None else 1), result.stdout + result.stderr


def test_verify_running_rejects_unexpected_risk_service(gate):
    gate.record_services(risk="inactive")
    _deploy(gate, risk_running=True)
    _verify_fails(gate, "crypto-bot-risk.service was not running before the deployment")


def test_old_and_new_code_running_together_is_refused(gate):
    moved = _deploy(gate, risk_running=True)
    gate.process(4444, RISK_ARGV, started=moved - 600)  # old risk process survived the fast-forward
    output = _verify_fails(gate, "started before the fast-forward still running: risk pid 4444")
    assert "crypto-bot-risk.service is not verifiably running" in output


def test_old_main_process_is_refused(gate):
    moved = _deploy(gate, risk_running=True, main_started=None)
    (gate.proc / "4242" / "stat").unlink()
    ticks = int(round((moved - 300 - 1_000_000_000) * os.sysconf("SC_CLK_TCK")))
    (gate.proc / "4242" / "stat").write_text("4242 (uvicorn) S " + " ".join(["0"] * 18) + f" {ticks} 0 0\n")
    output = _verify_fails(gate, "main pid 4242")
    assert "crypto-bot.service is not verifiably running the approved release" in output


@pytest.mark.parametrize(
    "mutate",
    [
        lambda g: g.service_state("crypto-bot.service", "active", pid=9999),
        lambda g: g.service_state("crypto-bot.service", "inactive", pid=0),
        lambda g: g.process(4545, MAIN_ARGV, started=2_000_000_000),
    ],
    ids=["mainpid-mismatch", "inactive", "two-main-processes"],
)
def test_main_service_identity_must_match(gate, mutate):
    _deploy(gate)
    mutate(gate)
    _verify_fails(gate, "crypto-bot.service is not verifiably running the approved release")


def test_process_from_another_checkout_is_refused(gate, tmp_path):
    moved = _deploy(gate, risk_running=False)
    gate.record_services(risk="inactive")
    other = tmp_path / "other-checkout"
    other.mkdir()
    (gate.proc / "4242" / "cwd").unlink()
    (gate.proc / "4242" / "cwd").symlink_to(other)
    assert moved
    _verify_fails(gate, "crypto-bot.service is not verifiably running the approved release")


def test_verify_running_requires_head_at_target(gate):
    gate.service_state("crypto-bot.service", "active", pid=4242)
    gate.process(4242, MAIN_ARGV, started=2_000_000_000)
    _verify_fails(gate, "HEAD is not the approved release")


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda g: g.control.write_bytes(b"allowed-v1\n"), "watchdog control is not 'stopped'"),
        (lambda g: g.service_state("crypto-bot-watchdog.timer", "active"), "crypto-bot-watchdog.timer is active"),
        (lambda g: g.service_state("crypto-bot-watchdog.service", "activating"), "crypto-bot-watchdog.service is activating"),
        (lambda g: g.env_file.write_text("LIVE_BUYS_ENABLED=true\n"), "is ENABLED in"),
        (lambda g: (g.bk / "services-before.txt").unlink(), "operator-recorded unit states) is missing"),
        (lambda g: g.record_services(risk="failed"), "recorded crypto-bot-risk.service state is ambiguous"),
        (lambda g: (g.proc / "stat").unlink(), "process table could not be read reliably"),
    ],
    ids=["watchdog-resumed", "timer-active", "watchdog-running", "live-buys", "no-evidence",
         "ambiguous-evidence", "proc-unreadable"],
)
def test_verify_running_fails_closed(gate, mutate, expected):
    _deploy(gate)
    mutate(gate)
    _verify_fails(gate, expected)


def test_verify_running_supports_coordinated_rollback(gate):
    _deploy(gate)
    for pid in (4242, 4343):
        for item in (gate.proc / str(pid)).iterdir():
            item.unlink()
        (gate.proc / str(pid)).rmdir()
    gate.git("switch", "-q", "--detach", gate.prev)
    moved = int(gate.git("reflog", "-1", "--date=unix", "--format=%gd", "HEAD").split("{")[1].rstrip("}"))
    gate.process(5252, MAIN_ARGV, started=moved + 5)
    gate.service_state("crypto-bot.service", "active", pid=5252)
    gate.process(5353, RISK_ARGV, started=moved + 20)
    gate.service_state("crypto-bot-risk.service", "active", pid=5353)

    assert _verify(gate, gate.prev).returncode == 0
    _verify_fails(gate, "HEAD is not the approved release", gate.target)


# ── runbook sequencing ───────────────────────────────────────────────────


def _section(text: str, number: int) -> str:
    start = text.index(f"\n## {number}. ")
    following = re.search(r"\n## (?:\d+\.|SSH|Emergency)", text[start + 1:])
    return text[start: start + 1 + following.start()] if following else text[start:]


def test_runbook_records_risk_state_before_stopping_anything():
    text = RUNBOOK.read_text()
    assert "services-before.txt" in _section(text, 3)
    assert "crypto-bot-risk.service" in _section(text, 3)
    assert "Do not stop `crypto-bot-risk`" not in text


def test_runbook_orders_the_release_transition():
    text = RUNBOOK.read_text()
    steps = [
        "systemctl stop crypto-bot-watchdog.timer",
        "bash /root/watchdog_control.sh stop",
        "systemctl stop crypto-bot-risk.service",
        'python3 /root/deploy_gate.py --target "$TARGET"',
        'git merge --ff-only "$TARGET"',
        "systemctl start crypto-bot\n",
        "systemctl start crypto-bot-risk.service",
        "deploy_gate.py --verify-running --target \"$TARGET\"",
        'watchdog_control.sh" resume',
        "systemctl start crypto-bot-watchdog.timer",
    ]
    recovery = text.index("## 13. Re-enable automatic recovery")
    positions = [text.index(step, recovery if step == 'watchdog_control.sh" resume' else 0)
                 for step in steps]
    assert positions == sorted(positions), list(zip(steps, positions))
    assert text.index("operator_control_attestation guard -- systemctl start") < positions[5]
    assert "pgrep -af 'app.main:app|app.trading.risk_loop'" in _section(text, 8)
    assert "BOT_REVISION" in _section(text, 12) and "not** evidence" in _section(text, 12)


def test_runbook_rollback_moves_every_service_together():
    rollback = _section(RUNBOOK.read_text(), 14)
    steps = [
        "systemctl stop crypto-bot-watchdog.timer",
        "watchdog_control.sh stop",
        "systemctl stop crypto-bot-risk.service",
        "pgrep -af 'app.main:app|app.trading.risk_loop'",
        'git switch --detach "$PREV"',
        "systemctl start crypto-bot ",
        'deploy_gate.py --verify-running --target "$PREV"',
    ]
    positions = [rollback.index(step) for step in steps]
    assert positions == sorted(positions), list(zip(steps, positions))
    assert "LIVE_BUYS_ENABLED=false" in rollback
