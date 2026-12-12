# Security Hardening Checklist

Use this checklist before exposing the app on a public server.

## 1. Secrets and keys

- Rotate all previously exposed API keys immediately.
- Use Binance keys with no withdrawal permissions.
- Store secrets only in server-side environment files.
- Lock down env file permissions.

```bash
chown root:root /opt/crypto-trading-machine/.env
chmod 600 /opt/crypto-trading-machine/.env
```

## 2. App protection

All routes except /healthz, /health and the /auth/* pages require a login
session (app/auth/middleware.py). **No IP address bypasses this**: the former
`AUTH_IP_ALLOWLIST` bypass was removed because a client could spoof
`X-Forwarded-For` (trusted whenever `FORCE_HTTPS=true`) and because an IP-based
bypass lets any website submit privileged forms from an allow-listed browser.
`AUTH_IP_ALLOWLIST` is now ignored (a startup warning is logged if it is set).
Privileged routes additionally keep their own checks: the manual tick requires
a session, same-origin and `X-Tick-Confirmation`; liquidation and drawdown
recovery require typed confirmations; trading-mode changes are always refused.
The exchange wrapper rejects live BUYs, including native stop BUYs, when
`LIVE_BUYS_ENABLED=false`; protective SELLs remain possible.

Set a long random `SESSION_SECRET` in .env
(`python -c "import secrets; print(secrets.token_urlsafe(48))"`) and `BASE_URL`.
Reset a password with `python -m scripts.reset_password`.

### Reverse proxy (recommended for remote access)

Terminate TLS in a reverse proxy on the same host and keep port 8000 closed
in the firewall:

- `FORCE_HTTPS=true` — HTTPS-only cookies and HTTP→HTTPS redirects. On its own
  it does **not** trust any forwarded header.
- `AUTH_TRUSTED_PROXIES=127.0.0.1` — the proxy's address(es) as seen by the app
  (comma-separated IPs or CIDRs). `X-Forwarded-For` / `X-Forwarded-Proto` are
  honoured only when the TCP peer is listed; the client is the right-most
  untrusted `X-Forwarded-For` hop. Missing, repeated or malformed headers fall
  back to the peer address. Any invalid or catch-all (`0.0.0.0/0`, `::/0`) entry
  disables forwarded-header trust entirely. These addresses are used for audit
  records and the HTTPS redirect only — never to grant access.
- The proxy must overwrite (not append to) client-supplied forwarding headers,
  e.g. nginx `proxy_set_header X-Forwarded-For $remote_addr;` and
  `proxy_set_header X-Forwarded-Proto $scheme;`.
- The checked-in service binds to loopback and passes `--no-proxy-headers`.
  This prevents Uvicorn from rewriting the peer before the application's own
  `AUTH_TRUSTED_PROXIES` checks. Restrict accepted `Host` values at the proxy.
- `BASE_URL` must be the verified public HTTPS origin used in email links.
  `FORCE_HTTPS` does not provide TLS or a certificate. See
  [DEPLOY_DIGITALOCEAN.md](DEPLOY_DIGITALOCEAN.md) for prerequisite checks.

Do not restart a stopped production service outside the documented recovery
authorization gates.

## 3. Host hardening

Run the hardening script once as root:

```bash
cd /opt/crypto-trading-machine
chmod +x scripts/harden_server.sh
SSH_PORT=22 ./scripts/harden_server.sh
```

This script:

- Enables UFW with deny-by-default inbound policy; the app port is **closed**
  unless `ALLOW_APP_PORT=8000` is passed explicitly (direct exposure is not
  recommended — use a TLS reverse proxy). Re-running it resets UFW, so add any
  proxy port (e.g. `ufw allow 443/tcp`) afterwards.
- Enables fail2ban
- Enables unattended security upgrades
- Disables SSH password login and root SSH login

## 4. Non-root app user (recommended)

Create dedicated user and run service under that account.

```bash
adduser --disabled-password --gecos "" cryptobot
chown -R cryptobot:cryptobot /opt/crypto-trading-machine
```

Update service user in deploy/systemd/crypto-bot.service to User=cryptobot, then:

```bash
systemctl daemon-reload
systemctl restart crypto-bot
```

## 5. Access control

- Prefer private access (VPN, SSH tunnel, or a firewall/proxy-level IP
  restriction). Application login is always required in addition.
- If public, place app behind reverse proxy with HTTPS.
- Do not expose admin surface without authentication.

## 6. Monitoring

```bash
systemctl status crypto-bot --no-pager -l
journalctl -u crypto-bot -f
```

Set alerts for service restarts and repeated authentication failures.

## 7. Trading safety

Keep these enabled until fully verified:

- DRY_RUN=true
- PAPER_TRADING=true

Switch to live only after several days of stable paper performance.
