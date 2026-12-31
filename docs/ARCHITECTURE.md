# ProfitStream architecture and trade lifecycle

Derived from the code at `4d3711c`. Line references are approximate anchors;
the function names are authoritative.

## 1. Processes on the droplet

| Unit | Process | Role |
|---|---|---|
| `crypto-bot.service` | `uvicorn app.main:app --workers 1` (port 8000) | API/dashboard, scheduler, autopilot ticks, in-process risk loop, health monitor, price websocket |
| `crypto-bot-risk.service` (optional) | `python -m app.trading.risk_loop` | Same risk loop out-of-process; only meant for `risk_loop_in_process_enabled=false`. Serialized with the in-process loop by the `risk_loop` kv lock |
| `crypto-bot-watchdog.timer` → `.service` | `scripts/watchdog.sh` every 5 min (root) | Uses persistent operator authorization, the main service env file and completed-tick heartbeat |

All three share one SQLite DB: `data/cache/trading.db` (WAL) when the ledger is
live, `data/cache/simulation/trading.db` otherwise.

## 2. Component map

```mermaid
flowchart LR
  subgraph main["crypto-bot (uvicorn, 1 worker)"]
    LIFE[main.lifespan<br/>fcntl lock .crypto-bot.lock] --> START[startup.verify_before_trading]
    LIFE --> WS[exchange.ws_stream<br/>live_prices]
    LIFE --> RL[trading.risk_loop<br/>every 15s]
    LIFE --> SCH[scheduler APScheduler UTC]
    LIFE --> HM[watchdog._health_loop]
    SCH -->|1 min| TICK[Autopilot.tick]
    SCH -->|5 min| MD[refresh_market_data]
    SCH -->|5 min| REC[reconcile_positions]
    SCH -->|6 h| ML[ml_learning_pass / regime.trainer]
    SCH -->|hourly| EQ[equity_snapshot]
    TICK --> RUN[agents.runner.run_all_agents]
    RUN --> STRAT[trading.strategy.ProfitStreamStrategy<br/>daily candles + BTC regime]
    TICK --> EXEC[Autopilot._execute<br/>gate chain]
    EXEC --> RM[trading.risk_manager.RiskManager]
    EXEC --> SUB[Autopilot._submit → _submit_locked]
    SUB --> FINAL[_final_live_buy_safety_check]
    RL --> RG[Autopilot._run_risk_gates<br/>risk.evaluate_exits]
    RG --> SUB
    API[api.routes / auth] --> TICK
  end
  SUB --> CLIENT[exchange.client.BinanceUSClient<br/>dry_run + LIVE_BUYS_ENABLED gate]
  CLIENT --> BUS[(Binance.US REST)]
  WS --> BUSW[(Binance.US websocket)]
  START & TICK & RL & HM & REC --> DB[(SQLite trading.db)]
  WD[watchdog.sh timer] -->|restart| main
  RISK2[crypto-bot-risk.service] -.optional.-> RG
```

`app/exchange/` is the only package that imports `binance`; everything else
talks to `BinanceUSClient`, `filters`, `live_prices`.

## 3. Startup (`app/main.py::lifespan`)

1. `_process_lock` — exclusive non-blocking `fcntl` lock on `data/cache/.crypto-bot.lock`; a second instance raises and exits.
2. Logging, `process_started_at` kv, LLM availability warning, trading-mode banner, expired-session purge.
3. `filters.load()` — Binance.US `exchangeInfo` (LOT_SIZE, MIN_NOTIONAL).
4. `startup.verify_before_trading()` (fatal on exception):
   - `initialize_halt_states()` — inserts **only missing** `drawdown_halt` / `emergency_halt` / `tick_protection` rows as inactive;
   - risk-state migration, interrupted-tick recovery;
   - pending order intents or `order_outcome_unknown` → `emergency_halt` (`order_outcome_unknown`);
   - running state without baseline → `baseline_unavailable`;
   - legacy drawdown state → persistent `drawdown_halt`;
   - `reconcile_positions`; live: open orders vs expected `pstop-` stops; any mismatch → `emergency_halt` (`new_entries_blocked`).
5. Paper seed (paper only), price websocket, **risk loop**, scheduler, health monitor, startup report.

The autopilot's `running` flag is restored from kv `autopilot_state`, so ticks
resume after a restart without an operator action.

## 4. Entry lifecycle (one scheduler tick, every minute)

`Autopilot.tick` → `_tick_once`:

1. In-process lock + cross-process kv lock `autopilot_tick` (prevents two ticks from two processes).
2. Ensure exchange filters loaded (else `exchange_filters_unavailable` entry halt).
3. `_check_circuit_breaker` — persisted `drawdown_halt`, drawdown vs `starting_balance_usdt` (`drawdown_circuit_breaker_pct`), daily loss limit. Failure to check → `circuit_breaker_check_failed` entry halt.
4. `run_all_agents(use_llm=False)`:
   - universe from `exchange.symbol_source.get_symbols` (liquidity-ranked dynamic list, static fallback);
   - BTC daily candles (`DAILY_FETCH_BARS`); on failure the whole pass returns no signals;
   - per symbol `ProfitStreamStrategy.analyze_symbol` on **closed daily** bars → `StrategyDecision(action, score 0–110, reasons, indicators)` and a `tick_audit` row;
   - BUY survives only if `score >= profitstream_score_threshold` (default 80); SELL always survives;
   - writes kv `profitstream_scan` (actions, highest score, BTC regime, breadth);
   - with `profitstream_use_legacy_agents=false` (default) ProfitStream is the **sole** signal source.
5. `_execute(signals, allow_buys=not breaker_tripped)`:
   - ML gate model load (missing/stale/broken artifacts are advisory/fail-open; a valid model's low-probability vote is enforced);
   - `_entry_block_reason()` (baseline, breaker-check, filters, ML, emergency halt, tick protection) → BUYs disabled for the tick;
   - BUY gate chain, in order: confidence floor → ML probability → listed on Binance.US → drawdown/entry block → blocked symbol → already held (pyramid rules) → cooldown → stop-loss cooldown → `RiskManager.evaluate_entry` (max positions, max long exposure, loss-streak pause, sizing) → protective-stop feasibility → correlation basket → **BTC market regime** → **breadth** → per-symbol trend → cash available → funding → on-chain → order book → `_place_buy`.
6. `_place_buy` → `_buy_order_plan` (LOT_SIZE rounding, MIN_NOTIONAL) → `_submit` (cross-process kv lock `order:<mode>:<symbol>:<side>`, refuses while an unresolved intent exists for that symbol/side) → `_submit_locked`:
   - live BUY: `_final_live_buy_safety_check` (kill switch, running live, baseline, filters, the three halt rows readable and inactive, `entry_status`, healthy/fresh protective-risk-loop status, listing/min-notional, live USDT, re-run of `RiskManager`, order ≤ risk budget);
   - `record_order_intent` with a fresh `newClientOrderId`, then `BinanceUSClient.place_order` (MARKET). The client refuses BUYs when `LIVE_BUYS_ENABLED=false` and simulates when `dry_run`;
   - exception → `_resolve_order_after_exception` looks the order up by client ID; unknown outcome → `order_outcome_unknown` emergency halt;
   - only an exchange-confirmed fill is booked: `record_live_fill` at executed qty net of base-asset commission and average fill price; then `_place_protective_stop` (only if exchange-native stops are enabled for the symbol).
7. `entry_status` kv is written in `finally` with the halt reasons for dashboards and the final gate.

On the dashboard, an `EXECUTED` tick with “Scan completed; no eligible BUY
or SELL signals” means the strategy ran, not that an order was placed. Check
the daily scan's candidate counts, BTC regime, and breadth to distinguish
no eligible setup from a failed tick.

### Sizing (`RiskManager.evaluate_entry`)

`notional = min(equity × risk_per_trade_pct ÷ stop_loss_pct, equity × kelly_fraction_cap, equity × position_pct)`
where `position_pct` is `aggressive_position_pct` (default 0.06) when aggressive
mode is active, else `rollback_position_pct` (default 0.03). **`max_position_pct`
is not used by this sizing path.** Open-position cap is
`min(aggressive_|rollback_max_open_positions, max_open_positions)`; new entries
stop at `max_long_exposure_pct` of equity in non-USDT assets.

Live account snapshots require complete, nonnegative free and locked balances,
valid account metadata, and a valid price for every nonzero holding.
Missing, non-finite, contradictory or unsupported financial values reject the
snapshot or entry rather than reducing exposure to zero. A filled market order
requires an actual validated fill price for ledger recording; malformed order
responses remain unknown and require reconciliation rather than a retry.

With defaults (1% risk, 4% stop, 25% Kelly cap) the binding cap is the
position percentage: 3% (or 6% aggressive) of equity per entry, ≤ 12 positions,
≤ 60% total long exposure.

## 5. Exit lifecycle (independent risk loop, every `risk_manager_loop_seconds`, default 15 s)

`risk_loop._run_once` takes the kv lock `risk_loop`, then `Autopilot._run_risk_gates`:

1. Live balances, verified per position. The strict whole-account `portfolio_snapshot` is used when it validates. If it fails (for example, an unrelated holding cannot be priced), each position's own base-asset row is validated in isolation from the raw `account()` payload (`financial.exchange_asset_balance`: exactly one finite row, never read as zero). A position with an invalid record or unverifiable balance is skipped and reported; other positions are still evaluated. Any such failure still engages the `new_entries_blocked` halt and marks the iteration unhealthy, so BUY authorization and account-level decisions keep requiring the complete validated snapshot. A failed `account()` fetch submits **no** SELL.
2. Price (websocket if fresh, else REST) and ATR% per position.
3. `risk.evaluate_exits`, first match wins:
   1. hard stop: ATR-scaled (`atr_stop_multiple × ATR%`, clamped to `[max(atr_stop_min_pct, stop_loss_pct), atr_stop_max_pct]`), else `stop_loss_pct`;
   2. TP1 (`take_profit_1_pct`, sells `take_profit_1_fraction`), then TP2;
   3. trailing stop (`trailing_stop_pct` below high-water mark, armed above `trailing_activation_pct`);
   4. stale "dead money" exit after `stale_exit_hours`;
   5. max hold `max_hold_hours`.
4. If an exchange stop exists for the symbol: detect whether it already filled (record that exit) or cancel it before selling.
5. SELL the real free balance (TP slices sell only their slice); dust/phantom rows are closed without fabricating PnL.
6. `reconcile_protective_stops()` keeps exchange-native stops in line (flag + canary allowlist).
7. Heartbeat kv `risk_loop_last_run` on success.

Strategy SELL signals (mean-reversion exit, momentum deterioration) also flow
through `_execute` → `_place_sell`.

**Stops are app-side unless `exchange_native_stops_enabled=true`** (default
false) and the symbol is in `exchange_native_stops_canary_symbols`. App-side
exits stop working whenever both the main process and the optional risk service
are down.

### Managed-position quarantine and recovery

Live operations acquire a durable per-symbol managed-position guard before
BUY authorization, SELL submission, liquidation or stop management. Cancellation,
an uncertain exchange result, or the guard owner dying before release leaves the
guard in place. A live worker may still be executing after cancellation; its
eventual return does not clear the quarantine. Other symbols remain eligible
for their own stop management. Position guard acquisition precedes order and
BUY/reconciliation locks; fleet stop reconciliation holds only one symbol at a
time. If a quarantined BUY still has an unresolved intent, its shared
BUY/reconciliation lock remains held until the owner exits; the existing unknown
order halt and startup checks still require separate order reconciliation.
Other positions' SELL and stop guards remain independent.

**Recovery is a manual live-money operation, not a balance-only reset.**
The operator must prevent external or manual trading in the affected symbol
throughout verification and recovery, independently verify Binance.US open orders, complete relevant
order history, execution quantities, individual fills and remaining free and
locked balances, and reconcile these against the recorded position and every
order intent. Do not recover if any operation could still be pending at the
exchange or any evidence is incomplete. An absent order response alone is not
proof that a previously submitted request cannot arrive. The tool does not
contact the exchange or establish the truth of the operator's attestation.

1. Use the same environment and working directory as the live service. Inspect
   the quarantine and ledger snapshot with
   `python -m scripts.recover_position_quarantine BTCUSDT`. Confirm the printed
   database path is the actual live ledger. The original owner process must
   have terminated; a live or unverifiable owner is never recoverable by this
   tool, even if its coroutine or worker appears finished. Confirm the owner
   has terminated before collecting any exchange evidence.
2. Independently collect the exchange evidence, then save an operator-reviewed JSON
   evidence file containing `reviewed_by`,
   timezone-aware `verified_at`, `verification_notes`,
   `independently_verified: true`, `open_orders`, `order_history`, `fills`,
   `balance`, and the exact `guard`, `local_position`, and `local_intents`
   objects from the inspection. Do not include credentials. `balance` contains
   `asset`, `free`, and `locked`; order history entries contain `symbol`,
   `orderId`, `clientOrderId`, `status`, and `executedQty`; fill entries contain
   `symbol`, `orderId`, and `qty`. Include the associated client order ID and
   all relevant fills. The tool requires no open orders, terminal orders, fills
   matching executed quantities, no unresolved local intents, zero locked
   balance, and free balance exactly matching the recorded position. A mismatch
   or unavailable associated order requires separate verified reconciliation;
   this tool never modifies positions, intents, fills, or balances.
3. Only after independent verification, run
   `python -m scripts.recover_position_quarantine BTCUSDT --evidence /path/to/evidence.json --confirm 'RECOVER VERIFIED POSITION'`.
   Recovery atomically records the guard and supplied evidence under a new
   `managed_position_recovery:` KV key before removing the guard. If the
   ledger, guard, evidence or owner state has changed, recovery fails closed.
   The command initializes storage using the normal startup migrations; review
   DB backups and migrations before using it. Corrupt guards require a separate
   operator investigation; do not delete them speculatively.

## 6. Protections and where they live

| Protection | Implementation | Blocks |
|---|---|---|
| Single instance | `main._process_lock` (fcntl) | second app process |
| Tick / risk-loop exclusivity | kv locks `autopilot_tick`, `risk_loop` | concurrent ticks / exits across processes |
| Per-symbol order lock | `_submit` kv lock + unresolved intents | duplicate orders |
| Idempotency | `newClientOrderId` + `order_intents` + lookup by client ID | double fills on retry |
| BUY kill switch | `LIVE_BUYS_ENABLED` in `BinanceUSClient.place_order` and final gate | all live BUYs |
| Drawdown halt | `_check_circuit_breaker` → kv `drawdown_halt` (operator recovery only) | new BUYs |
| Emergency halt | `watchdog.trigger_emergency_halt` → kv `emergency_halt` (auto-clear after healthy cycles, never for `order_outcome_unknown`) | new BUYs |
| Tick protection | `watchdog.engage_tick_protection` → kv `tick_protection` | new BUYs |
| Entry safety halts | kv `baseline_unavailable`, `circuit_breaker_check_failed`, `exchange_filters_unavailable`, `ml_gate_unavailable` | new BUYs |
| Final live-BUY gate | `_final_live_buy_safety_check` | the individual order |
| Exits | risk loop (`evaluate_exits`) + optional exchange-native stops | — |

BUY-specific halts do not block protective SELLs. An uncertain or quarantined
position can block its own exits to prevent duplicate execution.

Live risk exits are limited to the managed position and available balance; an
unsellable balance shortfall is quarantined and recorded as unresolved rather
than closed at an invented price. Unmatched stop-prefix orders are preserved
for ownership review. A filled native stop is not booked when trade quantities,
quote totals, or a single-asset commission cannot be verified; the affected
position stays quarantined. Verified SELL recovery likewise requires a
commission that can be valued and does not substitute a modeled fee.
Recorded live orders without matching terminal exchange verification also block
new BUY authorization. Scheduled fill reconciliation checks unresolved legacy
orders in bounded batches across the full available ledger history; missing
client order IDs and inaccessible exchange history still require review.

## 7. Watchdog and health

- In-process `watchdog._health_loop` (started by `start_health_monitor`): checks scheduler, trade loop, risk loop, websocket staleness, Binance REST/account, duplicate orders/positions, failed and open orders, portfolio discrepancy (with `reconcile_positions`), memory/CPU; records component heartbeats and `health_status`; engages/clears emergency halt and tick protection.
- External `scripts/watchdog.sh` reads the effective DB path from the same `APP_ENV_FILE` as the main service and uses `autopilot_last_completed_tick`, not `autopilot_last_success`, for liveness. With operator authorization, a failed service, failed health check, or verified stale completed-tick heartbeat can trigger a restart, subject to the existing cooldown. An inactive service, invalid or conflicting timestamps, market conditions, data/risk status, and intentional stops do not trigger recovery.
- `GET /healthz` is pure liveness. `GET /health` is a readiness summary and writes a `healthz_probe` kv row.
- `scripts.check_live_buy_readiness` reads one consistent committed snapshot and never initializes storage, runs migrations, checkpoints, changes the journal mode, or changes state. With no `-wal` it uses an `immutable=1` read (no sidecars are created) and rejects the read if the file changes; with `-wal` and `-shm` present (service running) it uses a `mode=ro` connection inside a single read transaction with `NO_CKPT_ON_CLOSE`. The only on-disk side effect of the WAL path is SQLite's reader protocol refreshing a stale reader slot (`aReadMark`, `-shm` bytes 100–119); the main DB, WAL, WAL-index headers, hash tables and checkpoint counter are untouched. A WAL without `-shm`, a rollback `-journal`, or sidecars that appear, disappear or are replaced during the read yield `UNKNOWN`. The checker sets `PROFITSTREAM_NO_LOG_FILE=1` before importing app modules so it never attaches or rotates the shared `logs/uvicorn.log`. It classifies LIVE BUY authorization as `READY`, `BLOCKED` or `UNKNOWN`; any `BLOCKED` or `UNKNOWN` mandatory condition prevents `READY` (exit codes 0/1/2). Mandatory conditions mirror the final live-BUY gate and startup checks: mode/kill-switch/credential configuration, DB integrity (`PRAGMA quick_check(1)` targets a standalone, sidecar-free, ≤24 h-old backup passed with `--integrity-db` that contains the required tables; see the pathname limitation below; the backup's `user_version` must match the live DB; a passing check establishes only that backup's page-level integrity at its capture time, not that the live database is currently consistent; without `--integrity-db` the `database` condition is `UNKNOWN`; a live read that falls back to `immutable=1` (no `-wal`) is `UNKNOWN` unless the service is reported `inactive`, because SQLite assumes no concurrent writer and file identity/size/timestamp checks cannot prove consistency (only a `-wal`+`-shm` read-transaction snapshot is treated as consistent); the live read is also rejected as `UNKNOWN` if the file's identity, size, mtime or ctime changes during it, which cannot detect a change within timestamp granularity; SQLite errors are reported with class, code and message), persisted autopilot state and baseline, the three halt rows, failure markers, `entry_status`, `reconciliation_states`, unresolved/unknown live `order_intents` and `order_outcome_unknown`, the live-BUY/reconciliation lock, managed-position quarantines, fill discrepancies, risk-loop health and heartbeat, watchdog operator control (the root-only control file is authoritative when readable; otherwise only a root-owned, non-group/other-writable attestation under 60 s old written by `python3 -m scripts.operator_control_attestation issue` is accepted, the report names which source was used, a caller-supplied value is never trusted, an attestation is advisory only and the enable/restart step must run under `operator_control_attestation guard` (root; holds the watchdog's own control lock, re-reads the control file and runs the command only while it is `allowed`), and any missing, malformed, stale, future-dated or contradictory state is `UNKNOWN`), position limits, and (only with `--verify-exchange`, read-only) the validated live portfolio snapshot, free USDT/exposure, exchange balances for local positions, and open-order conflicts. Without `--verify-exchange`, or when the DB is missing, corrupt, or no consistent snapshot can be read, the result is `UNKNOWN`. Service runtime (`--service-state`, not queried by the tool), operator control, and operational recovery are reported separately; an inactive service makes runtime checks `UNKNOWN`, not failures. Scan/signal conditions are informational only.
- Position capacity mirrors the final live-BUY gate: the count is `autopilot._count_non_dust_positions`' LIVE rule (local live positions whose exchange balance, rounded down to `LOT_SIZE`, meets `minQty`/minimum notional at the current price per the runtime `SymbolFilters`) against `RiskManager`'s cap (`min(rollback|aggressive cap, max_open_positions)`). The checker reports a count range: positions it cannot classify (no balance, no verified price, or no exchange filter entry — which the runtime would silently treat as dust) and pending live BUY entries for unheld symbols (unresolved/partially filled intents, open BUY orders) widen the upper bound; without verified dust evidence the lower bound is 0. `READY` only when the upper bound is below the lowest possible cap, `BLOCKED` when the verified non-dust count reaches the highest possible cap, otherwise `UNKNOWN` (including the aggressive-mode-dependent band, duplicate records, and missing/invalid cap settings). `exchange_position_balances` also applies reconciliation's untracked-holding rule (non-stablecoin holding ≥ `UNTRACKED_MIN_VALUE_USDT` without a local position → `BLOCKED`).
- Lock-owner diagnostics mirror `Storage.try_acquire_lock` without touching locks. Lock records carry only `<pid>-…` owners (no host, boot or start-time identity), so a PID observation is trusted only when `--service-pid` (systemd `MainPID`) is the live `app.main:app` process in the checker's PID namespace; otherwise ownership is `UNKNOWN`. Evidence is read-only: signal-0 existence probes (the runtime's own liveness test) and `/proc` reads. Live-BUY/reconciliation lock: absent owner → `READY` (stale; the runtime takes it over on the next acquisition); live owner → `BLOCKED` (verified active, or a reused PID detected when the process started after the lock was taken, which the runtime still treats as live); other-user owner → `BLOCKED`; malformed metadata (runtime fails closed), non-PID owner (runtime never takes over) or unverifiable evidence → `UNKNOWN`. Managed-position guards are never auto-recovered by the runtime: quarantined → `BLOCKED`; live owner → `BLOCKED` (operation in progress); absent owner → `BLOCKED` (orphaned — the next acquisition quarantines the position and operator recovery is required); malformed, non-PID or unverifiable → `UNKNOWN`.

The integrity backup, its path and parent directories must be trusted and stable
throughout the check: SQLite opens the pathname independently, so a replacement
and restoration between the path-stat checks can redirect the scan, including
to the live database. Sidecars are checked only before the scan. These checks do
not prove SQLite opened the validated inode in the presence of concurrent changes.

### Coordinated operator stop and resume

The watchdog and `scripts/watchdog_control.sh` serialize recovery, stop and
resume using the same lock. The control file is persisted in the watchdog's
root-only systemd state directory, `/var/lib/crypto-bot-watchdog`. Missing,
unreadable or invalid state disables automatic recovery; installation does not
automatically authorize it. The state survives watchdog restarts and reboots.

After reviewing the live system, initialize the directory if needed and stop
the main service using:

```bash
sudo install -d -o root -g root -m 0700 /var/lib/crypto-bot-watchdog
sudo bash /opt/crypto-trading-machine/scripts/watchdog_control.sh stop
sudo bash /opt/crypto-trading-machine/scripts/watchdog_control.sh status
```

The stop command durably records `stopped` before invoking systemd. If recording
fails it does not attempt the stop; if systemd's stop fails, suppression remains
in force and the operator must investigate. If recovery is already in progress,
stop waits for it to finish before recording intent and stopping the service.

After independently reviewing service health, startup safety, reconciliation,
quarantines and outstanding exchange orders, an operator may explicitly
authorize watchdog recovery again:

```bash
sudo bash /opt/crypto-trading-machine/scripts/watchdog_control.sh resume
sudo bash /opt/crypto-trading-machine/scripts/watchdog_control.sh status
```

`resume` does not start the service or change any trading safety gate. An
inactive service is not started by the watchdog; if desired, start it separately
with `sudo systemctl start crypto-bot.service` and verify its health. Normal
startup safeguards still apply. An interrupted or failed resume can leave a
pending transition that blocks recovery; retry `resume` only after authorizing
it. If resume reports a durability error, check `status` rather than assuming
authorization failed. Use the coordinated `stop` again if suppression is
required; do not delete control files manually.

Ordinary `systemctl stop crypto-bot.service` does **not** participate in this
lock or record durable intent, and cannot guarantee suppression across races or
reboots. Always use the coordinated stop command. The marker controls the
external watchdog only: systemd's boot-time service enablement, a separate risk
service, manual starts, and already-open exchange orders are not disabled by it.

## 8. Stop and liquidation

- `POST /autopilot/stop` stops strategy ticks only. The independent risk loop and protective exits continue to manage existing positions.
- Liquidation is a separate operator action requiring the exact confirmation `LIQUIDATE MANAGED POSITIONS` after strategy ticks are stopped. It considers only live positions with ProfitStream ownership evidence and a matching filled ProfitStream BUY order; it reconciles managed quantity against free/locked exchange balances and blocks on open orders, unresolved intents, missing filters, or mismatches.
- The exchange and paper `liquidate_all` methods are disabled. The operator path sells no more than the reconciled managed quantity, does not retry partial/ambiguous outcomes, and reports failures without claiming overall success.

## 9. Reconciliation

- `reconcile_positions` — at startup, every 5 min (scheduler), and from the health loop.
- `reconcile_protective_stops` — inside each risk-loop iteration.
- `fill_reconcile.reconcile_fills` — **manual only** (`python -m scripts.reconcile_fills`); not scheduled (see `docs/PROFITSTREAM_DEPLOYMENT_PACKAGE_2026-11-13.md`).

## 10. Notes for reviewers

- Breadth (`runner.run_all_agents`) fails closed unless **every** non-BTC universe symbol produced usable daily data, there are ≥ `breadth_min_symbols`, and the fraction above the breadth EMA ≥ `breadth_min_fraction`.
- `_market_gate` blocks all new longs at BTC regime score ≤ −1 and on missing data; score 0 (sideways) is allowed but `_execute` raises the required entry score by `market_regime_sideways_score_bonus`.
- `max_position_pct` is reported by `scripts/inspect_trading_mode.py` but does not size entries; `rollback_position_pct` / `aggressive_position_pct` do.
