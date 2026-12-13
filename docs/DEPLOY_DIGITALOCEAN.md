# Deploy to DigitalOcean Droplet

This runbook prepares and runs the bot on Ubuntu.

## 1. Create droplet

- Provider: DigitalOcean
- Region: United States
- Image: Ubuntu 24.04 LTS
- Size: 2 vCPU / 4 GB RAM minimum
- Authentication: SSH key preferred

## 2. Connect

Run from your computer after confirming SSH access:

```bash
ssh root@YOUR_PUBLIC_IPV4
```

## 3. Bootstrap app

On a new droplet, the script creates the `cryptobot` account, installs the
application and optional standalone-risk units, provisions the effective
service environment at `/var/lib/crypto-bot/.env`, and enables the external
watchdog timer. It enables `crypto-bot.service`; the separate risk unit stays
disabled because the in-process risk worker is enabled by default. If choosing
standalone risk, explicitly configure `RISK_LOOP_IN_PROCESS_ENABLED=false`,
then enable and verify `crypto-bot-risk.service` before relying on it.

On the droplet:

```bash
git clone https://github.com/digitalinkpact/crypto-trading-machine.git /opt/crypto-trading-machine
cd /opt/crypto-trading-machine
bash scripts/bootstrap_droplet.sh
```

Bootstrap initializes watchdog control to `allowed-v1` only when no existing
control state exists; it refuses if one is already present. If the repo is
already cloned, **do not** re-run `bootstrap_droplet.sh` (it refuses on an
existing installation or control state). Updates follow the gated, human-approved
[fast-forward runbook](DEPLOY_FASTFORWARD_RUNBOOK.md); never use the retired
`scripts/deploy-now.sh`.

## 4. Configure environment

Edit the effective systemd environment file and add fresh API keys. Do not edit
the repository `.env` expecting the service to use it.

```bash
nano /var/lib/crypto-bot/.env
```

Keep these safety settings during testing and deployment:

- DRY_RUN=true
- PAPER_TRADING=true
- LIVE_BUYS_ENABLED=false

## 5. HTTPS prerequisites and controlled recovery

Do not start or restart an existing stopped installation as part of setup.
Follow the approval, backup, rehearsal and control-state gates in
[DEPLOY_FASTFORWARD_RUNBOOK.md](DEPLOY_FASTFORWARD_RUNBOOK.md). Keep
`LIVE_BUYS_ENABLED=false`; starting the app can still place protective SELLs.

Before exposing the dashboard, establish an operator-controlled DNS name and
verify its A record points to the intended server. A placeholder, an IP address,
or the machine's local hostname is not evidence of an owned public domain. Do
not request a certificate until DNS and domain ownership are confirmed. If no
domain is available, leave the public endpoint unavailable and the existing
stop state intact.

The uninstalled [Nginx template](../deploy/nginx/profitstream.conf.template)
is a starting point only. Replace every `__PUBLIC_HOST__` with the verified
hostname and provision the corresponding certificate before testing or
installing the configuration. Validate `nginx -t`, certificate renewal using
the ACME webroot, firewall rules, and the actual public HTTPS endpoint. The
template listens on IPv4 only; do not publish an AAAA record until IPv6 routing,
firewall and listener behavior have been separately reviewed.

Configure the TLS proxy to serve that hostname, overwrite client-supplied
`X-Forwarded-For` and `X-Forwarded-Proto`, preserve the approved `Host`, and
forward only to `127.0.0.1:8000`. Configure the effective service environment
with the matching `https://` `BASE_URL`, `FORCE_HTTPS=true`, and
`AUTH_TRUSTED_PROXIES=127.0.0.1`. The checked-in service disables Uvicorn's
proxy-header rewriting so the application's explicit proxy trust rules see the
actual peer. Limit accepted hosts at the proxy. Permit only required proxy
ports through the firewall; never expose port 8000 publicly.

Once separately authorized and deployed, verify the certificate hostname and
chain, HTTPS redirects, login and secure cookies, a real HTTPS `/healthz` 200,
the loopback-only listener, and external port-8000 denial. An HTTP redirect from
`curl -f http://127.0.0.1:8000/healthz` is not a successful HTTPS health check.

### Private SSH tunnel alternative

When a public domain is unavailable, an operator may separately approve a
loopback-only TLS proxy using the uninstalled
[private proxy template](../deploy/nginx/profitstream-private.conf.template).
Provision a certificate valid for `localhost` from a private CA trusted by the
operator's browser, replace both certificate path placeholders, and validate
Nginx before installation. Protect the private key; do not use a browser
certificate-warning bypass as verification. Set `BASE_URL=https://localhost:8443`,
`FORCE_HTTPS=true`, and `AUTH_TRUSTED_PROXIES=127.0.0.1` in the preserved
effective environment only through the approved deployment procedure.

After separately authorized recovery, an authenticated operator can forward
local port 8443 to the server's loopback proxy using SSH local forwarding and
then connect to `https://localhost:8443`. Verify the SSH host key, certificate
chain, login, secure cookies and protected routes. Both ports 8443 and 8000
must remain closed externally. This is a private single-operator access path,
not evidence that public HTTPS or certificate renewal is configured.

## 6. Enable app authentication (required)

Set `SESSION_SECRET` and the proxy settings above in the effective service
environment as part of an authorized deployment. Routes other than `/healthz`,
`/health`, `/auth/*`, `/static/*`, and `/favicon.ico` require a login session.
See [SECURITY_HARDENING.md](SECURITY_HARDENING.md).

## 7. Security checklist

- Rotate all previously exposed API keys.
- Use exchange keys with no withdrawal permission.
- Keep only required ports open; port 8000 must not be public.
- Keep firewall enabled.
- Run host hardening script once: scripts/harden_server.sh
- Follow docs/SECURITY_HARDENING.md

## 8. Update an existing droplet

Follow [DEPLOY_FASTFORWARD_RUNBOOK.md](DEPLOY_FASTFORWARD_RUNBOOK.md): approval,
coordinated operator stop, verified backup, migration rehearsal,
`scripts/deploy_gate.py`, `git merge --ff-only`, controlled start, then
`bash scripts/verify_deploy.sh <TARGET>` (MUST pass before you trust the
deploy). Do not re-run `bootstrap_droplet.sh` or the retired `deploy-now.sh`.
Backup destinations and temporary files must not alias the source database or
its WAL, SHM, or rollback-journal sidecars. Do not remove audit or trading
records to create space; review available capacity and backup duration first.

## 9. Verify the droplet matches the repo

`scripts/verify_deploy.sh [EXPECTED_COMMIT]` is read-only and exits non-zero on
any mismatch. It checks:

1. the checkout is clean and `HEAD` equals `origin/main` (and `EXPECTED_COMMIT`
   when given);
2. the EFFECTIVE value of every win-rate guardrail (`.env` + environment, as the
   app loads it) against the evidence-locked values: `max_open_positions`,
   `aggressive_max_open_positions`, `rollback_max_open_positions` (<= 12),
   `universe_size` (<= 75), `final_pairlist_size` (<= 50), `stop_loss_pct` and
   `atr_stop_min_pct` (>= 0.04), `profitstream_score_threshold` (>= 80),
   `win_rate_position_level` (true), `mean_reversion_exit_enabled` (false), the
   trend/BTC/pullback/breadth gates, and the signal spread cap (the execution order-book spread caps are reported as advisory warnings);
3. `crypto-bot` is active, its unit file equals `deploy/systemd/crypto-bot.service`,
   and the LAST `BOT_REVISION=` line in the journal equals `HEAD` (so the running
   process loaded the code you pulled, not an older commit);
4. `python -m scripts.daily_forensic_report --days 30` runs and prints BOTH the
   position-level (target) and row-level (legacy) win rates.

Win rate is position-level and fee-adjusted. Any historical ~94-95% figure must be
re-validated under that definition before it is used as a target.
