# ProfitStream Recovery Preparation - 2026-12-12

## Current Gates

- Production checkout was `655945d1cab93c241c55309307dc2cdb897710f4` at
  verification. The target must be an independently reviewed, tested, full
  commit hash approved for this deployment and recorded in the approval file.
- The service is stopped, `stopped-v1` is present, and the watchdog timer is
  active. Keep the marker and do not start the service or disable watchdog
  protections without the separately authorized runbook transition.
- `LIVE_BUYS_ENABLED=false`; starting the service can still submit protective
  SELLs. Verify exchange balances, order ownership and protective-stop state
  before any recovery authorization.
- The existing backup `/root/ps-backup-20261212T001204Z/trading.db` has recorded
  SHA-256 `2651a78f8606a39835b678fc98d9c96f8c75f30a64c98589159718091af74125`
  and a successful integrity record, but predates the final operator stop. It
  does not satisfy the required post-stop backup gate.
- At verification the DB was 14,548,066,304 bytes and root had approximately
  34.1 GB free. The runbook's three-times-DB requirement is approximately
  43.6 GB. Provide additional verified storage; do not delete trading or audit
  records to make space. Re-measure immediately before backup and rehearsal.
- A later post-stop attempt created
  `/root/ps-poststop-backup.ZEIbj0uW/trading.db`, but its SSH session ended
  without the backup tool recording `BACKUP OK` or its integrity result. An
  independent immutable `quick_check(1)` returned `ok`; source and candidate
  financial-table row digests matched for orders, closed trades, positions,
  intents, fill reconciliation, reconciliation states and KV. The candidate
  SHA-256 was `7b1c8dda574cd37d0244ee93e267861db74366b58c783f28bc9f79208ef1608f`;
  the live database SHA-256 was different. These observations do not replace
  the required completed backup-tool log or prove all historical evidence.
  Preserve the candidate and investigate before another backup attempt.
- The stopped ledger contained 1,176 live order rows across 57 symbols with no
  fill-reconciliation rows. One sampled order was found on the exchange; this
  is not complete historical reconciliation. Treat those orders as unverified
  until their exchange evidence is checked.
- The effective base URL is HTTP on the public IP. No real domain or approved
  private-access configuration has been established. The Nginx template is
  uninstalled; do not request a certificate for its placeholder.

## Rehearsal and Restore

An isolated development rehearsal used a checksum-matching copy of the existing
backup, not the live DB. Development migrations completed in 0.009 seconds;
`integrity_check` returned `ok`, `user_version` was 1, and all required objects
were present. The copy contained 1,308 orders, 709 closed-trade rows, zero
positions and 7,741,586 audit rows. This does not constitute a target-bound
rehearsal or verify the later production state.

For deployment, follow [the gated fast-forward runbook](DEPLOY_FASTFORWARD_RUNBOOK.md)
using a fresh, post-stop verified backup and the approved target. Rehearse on a
separate copy with no production credentials; record integrity, schema version,
row counts, elapsed time and the exact target. Verify backup SHA-256 independently.

If restoration becomes necessary, keep the service stopped and obtain explicit
restore authorization. Preserve the current DB and all WAL/SHM sidecars as
evidence; do not overwrite or delete them. Restore the verified standalone
backup into a separate isolated path, verify its hash, SQLite integrity and
schema, compare critical row counts, then reconcile subsequent exchange orders,
fills, balances and positions. Any promotion to the live path requires its own
reviewed recovery procedure and approval; an older backup can omit real fills.

## Unit and Rollback

The proposed unit binds Uvicorn to `127.0.0.1:8000`, disables Uvicorn proxy
rewriting, requires exact `allowed-v1`, and sends `SIGTERM`. It is not installed
in production. Verify the effective unit and all drop-ins after an authorized
installation; never remove a guard to make a start succeed. Keep port 8000
closed externally. `FORCE_HTTPS` alone is not TLS.

Rollback requires a separately reviewed recovery plan. Do not reset or discard
production work. Prefer a reviewed revert commit deployed through the same
gates; do not assume older code can read a migrated database or restore an old
ledger over newer exchange activity. Preserve the stop state until reconciliation
and recovery authorization are complete.