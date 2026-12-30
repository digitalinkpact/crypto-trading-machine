# Fast-forward deployment runbook (human-approved, gated)

Operator-run, step by step, as root on the droplet. Paste each step's output
for review before running the next. **Stop at the first failed check.** Nothing
in this runbook enables live BUYs.

## Prohibited methods

- `scripts/deploy-now.sh` is **retired**: it now refuses and performs no action.
  It used to run `git reset --hard`, write trading flags into the repo `.env`,
  append the `copilot-deploy` key to root's `authorized_keys`, overwrite the
  unit and restart without a backup or operator stop.
- `scripts/bootstrap_droplet.sh` is for first-time provisioning only and refuses
  when an installation exists.
- Never run `git reset --hard`, `git clean`, `git checkout -f`, `git stash` or
  `git pull` (non-`--ff-only`) in `/opt/crypto-trading-machine`.
- Never add, remove or edit SSH keys as part of a deployment (see §SSH keys).
- Never deploy with `LIVE_BUYS_ENABLED=true`; enabling live BUYs is a separate,
  explicitly approved change made only after this runbook completes.

## What is verified where

| Check | Status |
|---|---|
| Retired `deploy-now.sh` refuses; `bootstrap_droplet.sh` refuses on existing installs | LOCAL — `tests/test_deploy_tooling_safety.py` |
| `scripts/deploy_gate.py` fails closed on revision, worktree, LIVE_BUYS, operator-stop, `crypto-bot-risk`/process, backup and rehearsal prerequisites; `--verify-running` fails closed unless every safety-critical process started after the fast-forward | LOCAL — same tests (systemd and /proc are simulated) |
| Migration rehearsal procedure (§7) writes only to the copy and applies the release's additive schema | LOCAL — exercised on a temporary database |
| Watchdog control semantics (`stopped-v1` suppresses restarts) | LOCAL — `tests/test_watchdog_control.py`, `tests/test_watchdog_script.py` |
| Deployed revision, env file contents, unit files, whether `crypto-bot-risk` is installed/enabled/active, `RISK_LOOP_IN_PROCESS_ENABLED`, DB size, startup migration time, holdings, SSH keys | **PRODUCTION — UNVERIFIED** until checked in the steps below |

Passing the gate proves only the local prerequisites it checks.

## 0. Approval and preflight (read-only)

Record the approved 40-character commit, the approver and the time before
starting. Do not substitute a branch name, tag or abbreviated hash.

```bash
TARGET=<full 40-char hash approved for deployment>
curl -fsSL "https://raw.githubusercontent.com/digitalinkpact/crypto-trading-machine/$TARGET/scripts/preflight_readonly.sh" -o /root/preflight_readonly.sh
cd /opt/crypto-trading-machine && TARGET=$TARGET bash /root/preflight_readonly.sh 2>&1 | tee /root/preflight-$(date -u +%Y%m%dT%H%M%SZ).log
```

Stop if any of these hold:

- tracked files modified in `git status --porcelain` (lines not starting `??`), or unexplained untracked files;
- more than one `uvicorn app.main:app` process, or port 8000 not owned by `crypto-bot`'s MainPID;
- an unidentified process holds `trading.db` open;
- a required live-state read fails (integrity scans are deferred to the backup in §6, never run against the live DB);
- unresolved order intents or `order_outcome_unknown` present;
- local live positions differ from exchange holdings, or open orders without the `pstop-` prefix are unexplained;
- an active `drawdown_halt` / `emergency_halt` / `tick_protection` without a known reason;
- **`LIVE_BUYS_ENABLED=true`** in `/var/lib/crypto-bot/.env`;
- signed Binance.US calls fail, or `canTrade` is not `True`.

## 1. Variables and backup directory

```bash
set -euo pipefail
APP=/opt/crypto-trading-machine
TARGET=<full 40-char hash approved for deployment>
TS=$(date -u +%Y%m%dT%H%M%SZ)
BK=/root/ps-backup-$TS
REPO_OWNER=$(stat -c %U "$APP/.git")
DB=$APP/data/cache/trading.db
install -d -m 700 "$BK"
echo "$TARGET approved-by=<name> at=$TS" > "$BK/approval.txt"
df -h / "$APP" ; du -h "$DB"* ; echo "backup dir: $BK owner of repo: $REPO_OWNER"
```

Require free space ≥ 3× the DB size (backup + rehearsal copy + headroom).

## 2. Preserve git state (no changes)

```bash
cd "$APP"
export GIT_OPTIONAL_LOCKS=0
sudo -u "$REPO_OWNER" git rev-parse HEAD | tee "$BK/prev_commit"
sudo -u "$REPO_OWNER" git status --porcelain | tee "$BK/git_status.txt"
sudo -u "$REPO_OWNER" git diff > "$BK/worktree.diff"
sudo -u "$REPO_OWNER" git ls-files --others --exclude-standard > "$BK/untracked.txt"
```

## 3. Preserve service configuration and env file

```bash
mkdir -m 700 "$BK/systemd"
cp -a /etc/systemd/system/crypto-bot* "$BK/systemd/"
for u in crypto-bot crypto-bot-risk crypto-bot-watchdog.service crypto-bot-watchdog.timer; do
  systemctl cat "$u" > "$BK/systemd/$u.effective" 2>&1 || true
  systemctl is-enabled "$u" > "$BK/systemd/$u.enabled" 2>&1 || true
done
cp -a /var/lib/crypto-bot/.env "$BK/env.bak" && chmod 600 "$BK/env.bak"
grep -c '^LIVE_BUYS_ENABLED=' /var/lib/crypto-bot/.env || true   # count only; never print the file
for u in crypto-bot.service crypto-bot-risk.service crypto-bot-watchdog.service crypto-bot-watchdog.timer; do
  printf '%s load=%s enabled=%s active=%s\n' "$u" \
    "$(systemctl show -p LoadState --value "$u")" \
    "$(systemctl is-enabled "$u" 2>/dev/null || echo none)" \
    "$(systemctl show -p ActiveState --value "$u")"
done | tee "$BK/services-before.txt"
pgrep -af 'app.main:app|app.trading.risk_loop' | tee "$BK/processes-before.txt" || true
ls -la "$BK" "$BK/systemd"
```

The env backup is never printed. `services-before.txt` is the operator
evidence the gate uses to decide whether `crypto-bot-risk` must be running
again after the deployment. Stop if `crypto-bot-risk` is anything other than
`active` or `inactive` (for example `failed` or `activating`): resolve that
first. Record whether the in-process risk loop is disabled
(`RISK_LOOP_IN_PROCESS_ENABLED=false`) without printing the env file:
`grep -c '^RISK_LOOP_IN_PROCESS_ENABLED=false' /var/lib/crypto-bot/.env`.

## 4. Fetch the target and fetch the release tooling (read-only)

```bash
cd "$APP"
sudo -u "$REPO_OWNER" git fetch origin main
sudo -u "$REPO_OWNER" git cat-file -t "$TARGET"                     # expect: commit
sudo -u "$REPO_OWNER" git merge-base --is-ancestor HEAD "$TARGET" && echo FAST-FORWARD-OK
sudo -u "$REPO_OWNER" git merge-base --is-ancestor "$TARGET" origin/main && echo TARGET-ON-MAIN
sudo -u "$REPO_OWNER" git diff --stat HEAD "$TARGET"
sudo -u "$REPO_OWNER" git diff --name-only HEAD "$TARGET" -- requirements.txt deploy/ | tee "$BK/deps_units_changed.txt"
git -C "$APP" show "$TARGET:scripts/deploy_gate.py"       > /root/deploy_gate.py
git -C "$APP" show "$TARGET:scripts/watchdog_control.sh"  > /root/watchdog_control.sh
```

Stop unless both `FAST-FORWARD-OK` and `TARGET-ON-MAIN` print and the file
list matches the reviewed change set exactly. If `requirements.txt` changed,
stop: dependency installation needs its own reviewed procedure. Unit changes
listed in `deps_units_changed.txt` are installed in §10.

## 5. Coordinated operator stop

For an already-stopped deployment where the watchdog timer must remain active,
do not run the legacy timer-stop commands below. The updated gate can accept an
active timer only when a root-run `operator_control_attestation guard-stopped`
holds the actual control lock for the entire reviewed deployment transaction,
the marker is exactly `stopped-v1`, the watchdog scripts match the recognized
stop-aware versions, and the effective watchdog unit and environment match the
gate's strict checks. The guarded transaction must run the gate immediately
before the fast-forward and retain the same lock through unit installation and
systemd reload. A gate pass or an environment variable alone does not hold the
lock or authorize deployment. Any mismatch fails closed; do not stop the timer
or bypass the checks to make the gate pass when watchdog protection must remain
active. Recovery authorization remains separate.

The watchdog would otherwise restart `crypto-bot` during the deployment. Older
deployed watchdogs ignore the control state, so the timer is stopped as well.
`watchdog_control.sh stop` records the durable stop intent **before** stopping
the service.

```bash
systemctl stop crypto-bot-watchdog.timer
install -d -m 700 /var/lib/crypto-bot-watchdog      # created by the new unit's StateDirectory later
bash /root/watchdog_control.sh stop                 # writes stopped-v1, then stops crypto-bot
bash /root/watchdog_control.sh status               # expect: stopped
systemctl is-active crypto-bot crypto-bot-watchdog.timer crypto-bot-risk || true
```

While `crypto-bot` is stopped, app-side stop-loss/take-profit/trailing exits
run only if `crypto-bot-risk.service` is active; otherwise positions rely on
exchange-native stops (if enabled). Keep the stop window short.

`crypto-bot-risk` (if it was running) keeps running **the current code** during
the backup and rehearsal. That is consistent: no new code is on disk until §10.
It is stopped in §8, immediately before the gate, because an old process must
never run after the fast-forward (it would ignore the new position guards,
quarantines and reconciliation records, and could lazily import new modules
into old code). From §8 until §11 no app-side exits run at all.

## 6. Online database backup + independent verification

```bash
runuser -u cryptobot -- "$APP/.venv/bin/python" \
  -m scripts.backup_trading_db "$DB" "$BK/trading.db" \
  --timeout 30 --max-seconds 3600 2>&1 | tee "$BK/backup.log"
grep -qx 'BACKUP OK' "$BK/backup.log"
sha256sum "$BK/trading.db" | tee "$BK/trading.db.sha256"
"$APP/.venv/bin/python" - "$BK/trading.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro&immutable=1", uri=True)
print("independent quick_check:", con.execute("PRAGMA quick_check").fetchall()[:3])
PY
```

The utility verifies `quick_check(1)` on the backup only, table counts and SHA-256 before it
atomically promotes the backup. The `sha256sum` and the independent read-only
`quick_check` above are the separate verification; both must succeed.
Neither the backup utility nor preflight runs an integrity scan against the
source/live database. `source_integrity` is reported as `None`, with an explicit
note; a passing backup check establishes only the backup's page-level integrity.

> `runuser -u cryptobot` needs write access to `$BK`; if it fails, run the
> backup as root instead (root can read the DB).

For an existing unexplained backup process: do not terminate it or start
another; record PID, PPID, start time, command, CPU, RSS, open source,
destination and WAL descriptors, destination size and I/O counters; compare
over a bounded interval; escalate if it does not progress.

## 6a. Read-only historical order evidence audit

This audit can run before database writes are approved. It uses the same pinned
SQLite snapshot reader as the readiness checker and performs only Binance.US
order/trade lookups. It does not import the persistence layer, write
`fill_reconciliation`, or alter orders, intents, positions, services, or BUY
controls. Keep the report private because it contains client order IDs.

```bash
umask 077
runuser -u cryptobot -- env APP_ENV_FILE=/var/lib/crypto-bot/.env \
  "$APP/.venv/bin/python" -m scripts.audit_live_order_evidence \
  --database "$DB" --verify-exchange | tee "$BK/order-evidence-audit.json"
```

The command is sequential and rate-limited; allow it to finish. Review every
result, especially `UNVERIFIED`, `NOT_ON_EXCHANGE`, and any `discrepancy`.
`FILLED_VERIFIED` with no discrepancy requires the exchange order identity and
executed quantity to match the order's trade records and local ledger quantity.
An absent order lookup is not treated as proof for an order older than the
retention margin.
This audit is evidence only; it does not authorize or perform reconciliation
writes. Preserve the report alongside the backup and independently review it
before any persistence step.

## 6b. Explicitly approved evidence-only persistence

This is a production database write, separate from deployment and service
startup. Require explicit operator approval for the exact order set, a current
verified backup, a stopped service, `LIVE_BUYS_ENABLED=false`, and a fresh
read-only audit with no discrepancies. The tested writer refuses stale or
incomplete reports, changed local orders, existing reconciliation rows, and
any result other than `FILLED_VERIFIED`.

Run only from a reviewed, tested code copy containing
`scripts.persist_verified_order_evidence`; do not add unreviewed files to the
production checkout merely to run it. The audit report and backup directory
must remain private.

```bash
test "$(systemctl is-active crypto-bot.service 2>/dev/null || true)" = inactive
test "$(bash /root/watchdog_control.sh status)" = stopped
grep -qx 'LIVE_BUYS_ENABLED=false' /var/lib/crypto-bot/.env
env APP_ENV_FILE=/var/lib/crypto-bot/.env PYTHONPATH="$AUDIT_CODE_ROOT" \
  "$APP/.venv/bin/python" -m scripts.persist_verified_order_evidence \
  --database "$DB" --report "$BK/order-evidence-audit.json" \
  --expected-orders "$EXPECTED_ORDER_COUNT" --apply \
  --confirm-service-stopped --confirm-live-buys-disabled \
  2>&1 | tee "$BK/order-evidence-persistence.log"
```

The command inserts only `FILLED_VERIFIED` rows into `fill_reconciliation` in
one transaction. It does not update orders, intents, positions, halts, KV,
services, or BUY controls. A successful backfill does not authorize a service
start, deployment, or live BUYs; continue through the separate gates below.

## 7. Migration rehearsal on an isolated copy

The target's startup migrations run automatically when the service starts. They
are additive in this release (`reconciliation_states`, four indexes,
`user_version` stays 1) but index creation on a large DB blocks writers and
delays `/healthz`. Measure it on a copy. The command refuses unless the
resolved database is the copy; `env -i` and `APP_ENV_FILE=/dev/null` keep the
live env file and credentials out of the process.

```bash
RH=$(mktemp -d /root/ps-rehearsal.XXXXXX)
install -d -m 700 "$RH/code" "$RH/data/simulation"
git -C "$APP" archive "$TARGET" | tar -x -C "$RH/code"
cp --sparse=always "$BK/trading.db" "$RH/data/simulation/trading.db"
cd "$RH/code"
env -i PATH=/usr/bin:/bin HOME="$RH" APP_ENV_FILE=/dev/null DATA_CACHE_DIR="$RH/data" \
  "$APP/.venv/bin/python" - "$RH/data/simulation/trading.db" "$TARGET" <<'PY' | tee "$BK/migration-rehearsal.txt"
import sqlite3, sys, time
from pathlib import Path
expected, target = Path(sys.argv[1]).resolve(), sys.argv[2]
from app.config import get_settings
actual = get_settings().trading_database_path
if actual != expected:
    sys.exit(f"REHEARSAL REFUSED: settings resolve the database to {actual}, not the copy")
started = time.monotonic()
from app.storage.db import storage  # runs the target's startup migrations on the copy only
elapsed = time.monotonic() - started
con = sqlite3.connect(f"file:{expected}?mode=ro", uri=True)
integrity = [row[0] for row in con.execute("PRAGMA integrity_check")]
version = con.execute("PRAGMA user_version").fetchone()[0]
tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master")}
print(f"startup migration seconds: {elapsed:.1f}")
print(f"integrity_check: {integrity[:3]}  user_version: {version}")
missing = {"reconciliation_states", "ix_tick_runs_status", "ix_tick_runs_mode_started",
           "ix_orders_mode_id", "ix_closed_trades_mode_id"} - tables
print("missing expected objects:", sorted(missing))
if integrity == ["ok"] and version == 1 and not missing:
    print(f"REHEARSAL OK target={target}")
else:
    sys.exit("REHEARSAL FAILED")
PY
cd / && rm -rf "$RH"
```

The expected-object list is specific to this release; update it with the
release's reviewed migrations. If the measured time is long, plan for the
service being unhealthy for that long after start (the watchdog stays stopped
until §13). From §8 to §11 no app-side exit coverage exists; budget the
rehearsed migration time into that window.

## 8. Stop crypto-bot-risk (no old code may survive the fast-forward)

```bash
systemctl stop crypto-bot-risk.service 2>/dev/null || true
for u in crypto-bot.service crypto-bot-risk.service crypto-bot-watchdog.service crypto-bot-watchdog.timer; do
  echo "$u $(systemctl show -p LoadState --value "$u")/$(systemctl show -p ActiveState --value "$u")"
done
pgrep -af 'app.main:app|app.trading.risk_loop' && { echo "STOP: app process still running" >&2; exit 1; } || echo "no app processes"
```

Every unit must report `inactive` (or `not-found`); do not rely on the exit
status of `systemctl stop`. Any other state, or any listed process, means stop
and investigate. The gate re-checks this from systemd and /proc.

## 9. Deployment gate (read-only, must pass)

```bash
python3 /root/deploy_gate.py --target "$TARGET" --backup-dir "$BK" 2>&1 | tee "$BK/gate.log"
```

It refuses unless: the target is a full hash, exists, is a fast-forward of the
recorded HEAD and is on `origin/main`; no tracked file is modified and no
untracked file is new; the target adds no path that already exists on disk;
`LIVE_BUYS_ENABLED` is not enabled (service env file, repo `.env`, installed
unit, target unit); the operator stop is recorded; `crypto-bot` and
`crypto-bot-risk` are stopped (systemd), and the watchdog is inactive or
satisfies the guarded-timer conditions in §5; no
main, risk or app-directory python process is running (/proc);
`$BK/services-before.txt` records all four units with an unambiguous
`crypto-bot-risk` state (operator evidence); the backup log, SHA-256,
independent checksum and rehearsal record match the target; the backup
postdates the stop. It has no override.

## 10. Fast-forward (tracked files only) and unit installation

```bash
sudo -u "$REPO_OWNER" git merge --ff-only "$TARGET"
sudo -u "$REPO_OWNER" git rev-parse HEAD        # must equal $TARGET
sudo -u "$REPO_OWNER" git status --porcelain    # must equal $BK/git_status.txt
runuser -u cryptobot -- "$APP/.venv/bin/python" -m py_compile app/trading/startup.py app/storage/db.py app/trading/risk_loop.py scripts/check_live_buy_readiness.py && echo COMPILE-OK
```

`merge --ff-only` refuses rather than overwriting local changes. Install only
the unit files listed in `$BK/deps_units_changed.txt`, then reload:

```bash
while read -r f; do case "$f" in deploy/systemd/*) install -m 644 "$APP/$f" "/etc/systemd/system/$(basename "$f")";; esac; done < "$BK/deps_units_changed.txt"
systemctl daemon-reload
systemctl cat crypto-bot-watchdog.service | grep -E 'StateDirectory|APP_ENV_FILE'
systemctl cat crypto-bot-risk.service >/dev/null 2>&1 && systemctl cat crypto-bot-risk.service | grep -E 'ExecStart|WorkingDirectory|APP_ENV_FILE'
```

Do not start the watchdog timer here.

## 11. Controlled start: main service first, then crypto-bot-risk

The repository unit uses `SIGTERM` for a graceful stop. With Uvicorn 0.29,
`SIGINT` is replayed after lifespan shutdown and the Click CLI reports
`Aborted!` with exit status 1. This change is not active until the unit is
reviewed and installed through the deployment gates.

This step requires separate recovery authorization and an approved transition
of the watchdog control state. Do not clear an existing `stopped-v1` marker or
start the service merely because earlier deployment checks passed. For public
access, first satisfy the HTTPS prerequisites in
[DEPLOY_DIGITALOCEAN.md](DEPLOY_DIGITALOCEAN.md); the repo unit binds port 8000
to loopback. `FORCE_HTTPS=true` can make the local HTTP health probe return 308;
`curl -f` accepts that redirect and does not verify the TLS endpoint.

Startup (from `app/main.py` lifespan): single-instance lock; startup migrations
(timed in §7); Binance.US filter preload; `verify_before_trading` (seeds only
missing halt rows, halts entries on pending intents, reconciliation mismatches,
unexpected open orders or missing stops); price stream → risk loop (may
immediately send **protective SELLs**) → scheduler → ticks.

The main service starts alone so its startup migrations finish before any
other process opens the database.

If the installed unit's `ExecCondition` requires `allowed-v1`, obtain explicit
approval to resume operator control for the buys-off start. With both watchdog
units still inactive, use `bash "$APP/scripts/watchdog_control.sh" resume`, then
start the main service under
`"$APP/.venv/bin/python" -m scripts.operator_control_attestation guard -- systemctl start crypto-bot.service`.
Do not edit or override the systemd condition. Keep the watchdog timer stopped
through postflight and run `--verify-running --operator-resumed` under the same
guard (only wrap the fast running-process check, not the longer readiness scan).

```bash
systemctl start crypto-bot
sleep 20
systemctl show crypto-bot -p ActiveState -p SubState -p MainPID -p NRestarts
grep -E "TRADING MODE|startup initialized missing halt|EMERGENCY HALT|startup|CRITICAL|Traceback" "$APP/logs/uvicorn.log" | tail -n 30
curl -fsS localhost:8000/healthz
```

Continue only when `crypto-bot` is `active`, `/healthz` answers and the log
shows no traceback. Then, **only if `services-before.txt` recorded
`crypto-bot-risk.service ... active=active`**:

```bash
systemctl start crypto-bot-risk.service
sleep 10
systemctl show crypto-bot-risk -p ActiveState -p SubState -p MainPID -p NRestarts
```

If it was not running before, leave it stopped (the in-process loop covers
exits). Never start it without that evidence.

## 12. Post-deployment verification (watchdog still stopped)

```bash
python3 /root/deploy_gate.py --verify-running --target "$TARGET" --backup-dir "$BK" 2>&1 | tee "$BK/running.log"
pgrep -fc "uvicorn app.main:app"                               # must be 1
ss -ltnpH 'sport = :8000'                                      # pid must equal MainPID
TARGET=$TARGET bash /root/preflight_readonly.sh 2>&1 | tee "$BK/postflight.log"
# Hand a cryptobot-readable copy of the step-6 backup over (needs ~13.8 GB free; not /run, which is tmpfs).
install -d -m 0750 -o root -g cryptobot /var/lib/crypto-bot-readiness
install -p -m 0440 -o root -g cryptobot "$BK/trading.db" /var/lib/crypto-bot-readiness/trading.db
# Root issues a fresh attestation of the watchdog state immediately before the check.
"$APP/.venv/bin/python" -m scripts.operator_control_attestation issue
runuser -u cryptobot -- env APP_ENV_FILE=/var/lib/crypto-bot/.env "$APP/.venv/bin/python" -m scripts.check_live_buy_readiness \
  --service-state "$(systemctl is-active crypto-bot.service)" \
  --service-pid "$(systemctl show -p MainPID --value crypto-bot.service)" \
  --integrity-db /var/lib/crypto-bot-readiness/trading.db   # add --verify-exchange for read-only balance/open-order checks
```

`--integrity-db` must be a standalone backup produced by step 6 (no sidecars,
`user_version` equal to the live DB, at most 24 h old, readable by `cryptobot`).
`quick_check` on it establishes only that backup's page-level integrity at its
capture time; it does not prove the live database is currently consistent. The
checker is intended to scan only the backup (subject to the pathname limitation
below); the `database` condition stays `UNKNOWN` without the backup.
The live trading state is sampled after the backup scan. Main service startup
keeps a SQLite connection open without a read transaction so live WAL snapshots
can be taken between writes. For a backup scan longer than 60 seconds, an
operator can run the checker as root with the same `APP_ENV_FILE` and options
so it can read the authoritative watchdog state after the scan rather than
relying on an expired attestation.

The backup path and all its parent directories must be controlled by trusted
operators and must not be changed, replaced, remounted or written during the
check; the backup itself must not be modified. The checker compares path stats
before and after the scan, but SQLite independently opens the pathname. A
replacement and restoration between those checks can cause a different file,
even the live database, to be scanned without detection. The sidecar check is
also only a point-in-time check. Do not rely on this check with concurrent
writers or an untrusted/writable backup path; its results do not prove which
inode SQLite opened under those conditions.

`cryptobot` cannot read the root-only watchdog control directory and its
permissions must not be loosened. The `issue` step (root only) validates the
control file and writes a root-owned, 60-second attestation to
`/run/crypto-bot-readiness/operator-control.v1`; the checker accepts it only
when the control file is unreadable, and labels the report as a root attestation
rather than the authoritative file. Missing, malformed, stale or contradictory
state is `UNKNOWN`. The attestation is advisory: a `watchdog_control.sh stop`
within its 60 s window is not reflected, so a READY report is never sufficient
to enable BUYs. The enable/restart step itself must be wrapped (as root) so the
state is re-read under the watchdog's own control lock, which blocks stop/resume
until the command exits:

```bash
"$APP/.venv/bin/python" -m scripts.operator_control_attestation guard -- <enable/restart command>
```

`guard` refuses unless the control file is still `allowed` with no pending
transition. It uses `WATCHDOG_CONTROL_STATE_FILE` when set, otherwise the same
default path as the watchdog; if the watchdog uses a custom path, pass the
identical path with `--control-file` **before** `guard` or `issue`. A different
path does not serialize with it. Guard only a short, bounded command that
finishes after the protected action; never wrap or wait for watchdog runs or
`watchdog_control.sh` stop/resume/status inside it, directly or indirectly:
they need the same non-reentrant lock. Guard passes its control path and a
fail-closed guard-context marker to the child; the watchdog control and
attestation scripts refuse nested use when they inherit that marker. It is not
a security boundary: a command can clear its environment, launch a detached
process or otherwise bypass the marker, so nested locking can still block.
While held, watchdog runs skip recovery;
stop/resume wait up to 30 seconds and can fail without recording the requested
transition. The guard does not limit the command's runtime, so it can suppress
recovery indefinitely. A command that starts asynchronous work and exits does not protect
that work after exit; if the guard process is killed, its child may continue
without the lock. The protocol also assumes the root-only control directory and
lock file are not replaced while in use. Live state is only conclusive when read as a WAL snapshot (`-wal` +
`-shm`); an `immutable=1` fallback is `UNKNOWN` unless the service is inactive.
The checker never attaches `logs/uvicorn.log`.

`--verify-running` refuses unless HEAD is the target and the latest HEAD move
was to the target; `crypto-bot` is active with a MainPID that started after
that move, from `$APP`; `crypto-bot-risk` matches its recorded state (running
the same way, or still stopped); no app process older than the move survives;
the watchdog timer and recovery service are inactive, with no pending control
transition; `LIVE_BUYS_ENABLED` is still false. Without `--operator-resumed`,
the marker must still be `stopped-v1`. With it, the marker must be `allowed-v1`
from the separately approved start. A
logged `BOT_REVISION` is **not** evidence of the loaded code — the app reads
`git rev-parse HEAD` when it logs, so an old process would print the new hash.

Also required: the three halt rows are present and previously active ones are
**still active**; backup integrity checks `ok`; positions and open orders identical
to the preflight (except protective SELLs you can account for); no unexpected
quarantine, reconciliation record or unresolved order intent;
`risk_loop_last_run` age < 2 min; ticks advancing; no unexplained
`EMERGENCY HALT`. Any doubt: keep the watchdog stopped and roll back (§14).

## 13. Re-enable automatic recovery

Only after §12 passes (skip `resume` if it was already done in §11):

```bash
bash "$APP/scripts/watchdog_control.sh" resume     # authorizes recovery; does not start anything
systemctl start crypto-bot-watchdog.timer && systemctl is-active crypto-bot-watchdog.timer
```

The watchdog restarts only `crypto-bot`; `crypto-bot-risk` relies on its own
`Restart=always`.

## 14. Rollback (coordinated code + database, all services together)

Rolling back code alone is **not** sufficient after this release: older code
can open the database (the schema change is additive, `user_version` stays 1)
but ignores `reconciliation_states`, managed-position quarantine records and
the newer lock semantics, so it would not enforce those BUY gates. No service
may stay on the newer code while another runs the older code.

Prerequisites: `LIVE_BUYS_ENABLED=false` (verify, never print the file);
the §6 backup and its checksums; a record of current halts, reconciliation
records, quarantines and pending order intents (preflight output).

```bash
cd /opt/crypto-trading-machine
PREV=$(cat "$BK/prev_commit")
systemctl stop crypto-bot-watchdog.timer
bash scripts/watchdog_control.sh stop                 # records stop intent, stops crypto-bot
systemctl stop crypto-bot-risk.service 2>/dev/null || true
for u in crypto-bot.service crypto-bot-risk.service crypto-bot-watchdog.service crypto-bot-watchdog.timer; do
  echo "$u $(systemctl show -p ActiveState --value "$u")"     # every one must be inactive
done
pgrep -af 'app.main:app|app.trading.risk_loop' && { echo "REFUSING: app process still running" >&2; exit 1; }
sudo -u "$REPO_OWNER" git merge-base --is-ancestor "$PREV" HEAD || { echo "REFUSING: $PREV is not an ancestor of HEAD" >&2; exit 1; }
test -z "$(sudo -u "$REPO_OWNER" git status --porcelain --untracked-files=no)" || { echo "REFUSING: tracked changes present" >&2; exit 1; }
sudo -u "$REPO_OWNER" git switch --detach "$PREV"     # refuses rather than overwrite local changes
for u in crypto-bot.service crypto-bot-risk.service crypto-bot-watchdog.service crypto-bot-watchdog.timer; do
  [ -f "$BK/systemd/$u" ] && install -m 644 "$BK/systemd/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl start crypto-bot                            # main first, as in §11
# only if services-before.txt recorded crypto-bot-risk active=active:
#   systemctl start crypto-bot-risk.service
python3 /root/deploy_gate.py --verify-running --target "$PREV" --backup-dir "$BK"
```

- `--verify-running --target "$PREV"` must pass: both services started after
  the switch to `$PREV` and nothing older survives.
- Keep the live database. Restore `$BK/trading.db` **only** if the live DB
  fails `integrity_check` **and** `orders`, `order_intents`, `closed_trades`
  and `positions` show no activity after the backup; never restore an older
  DB over newer trading activity. Then reconcile from Binance.US.
- Before any later re-enable of live BUYs on the older code, manually review
  every unresolved reconciliation record, quarantine and pending intent that
  the older code does not read.
- Restore `$BK/env.bak` only if the env file was changed.
- The older watchdog (if `$PREV` predates the control state) ignores
  `watchdog_control.sh`; start its timer only after verification.

## SSH keys (review, not part of deployment)

The temporary `copilot-deploy` public-key file has been removed from the
repository. `deploy/k` remains tracked. Keep both fingerprints below for
operator review; deleting a repository file does not revoke host or GitHub access.

| Repository status | Comment | Fingerprint |
|---|---|---|
| Public-key file removed | `copilot-deploy` | `SHA256:SBmCwHtVs7HLScSp6axUyAE4gpnb+BCvAw/u73oyU9o` |
| `deploy/k` still tracked | `profitstream-deploy-20261121` (committed as "temporary") | `SHA256:Vl1fUUpSIpL7CuUERxQhkztHFRauYxlPNNU6VLdmI9M` |

The retired `deploy-now.sh` appended `copilot-deploy` to `/root/.ssh/authorized_keys`
on every host where it ran. No deployment step in this runbook depends on either key.

Owner review (operator, outside any deployment window):

1. List authorized keys with fingerprints, without editing:
   `for f in /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys; do [ -f "$f" ] && ssh-keygen -lf "$f"; done`
2. For each match above, record who holds the private key, its purpose and
   whether it is still needed. Check GitHub deploy keys for the repository too.
3. If a key has no documented owner or need, revoke it: confirm a separate,
   working administrative login first; back up the file; remove exactly that
   line (match the full key, not the comment); `sshd -t`; verify login with the
   remaining key from a second session before closing the first; record the
   change. Rotate any key whose private half may have been shared.
4. Remove the remaining `deploy/k` public-key file from the repository in a
   reviewed commit once its status is decided.

## Emergency: block new BUYs, keep protection

`LIVE_BUYS_ENABLED=false` already blocks every BUY at the exchange wrapper and
the final gate. Do not stop `crypto-bot` or `crypto-bot-risk` merely to stop
BUYs — that also stops app-side stop-loss/take-profit/trailing exits. For a
deliberate full stop that the watchdog will not undo, use
`bash scripts/watchdog_control.sh stop`; resume with `resume` and start the
service explicitly.
