#!/usr/bin/env bash
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/crypto-trading-machine}
REPO_URL=${REPO_URL:-https://github.com/digitalinkpact/crypto-trading-machine.git}
BRANCH=${BRANCH:-main}
SERVICE_SRC=${SERVICE_SRC:-deploy/systemd/crypto-bot.service}
SERVICE_DST=/etc/systemd/system/crypto-bot.service
RISK_SERVICE_SRC=${RISK_SERVICE_SRC:-deploy/systemd/crypto-bot-risk.service}
WATCHDOG_SERVICE_SRC=${WATCHDOG_SERVICE_SRC:-deploy/systemd/crypto-bot-watchdog.service}
WATCHDOG_TIMER_SRC=${WATCHDOG_TIMER_SRC:-deploy/systemd/crypto-bot-watchdog.timer}
WATCHDOG_CONTROL_STATE_FILE=${WATCHDOG_CONTROL_STATE_FILE:-/var/lib/crypto-bot-watchdog/control-state}

# First-time provisioning only. On an existing installation this script would
# reinstall dependencies, overwrite the unit and restart the service without a
# backup, operator stop or revision gate; updates must follow
# docs/DEPLOY_FASTFORWARD_RUNBOOK.md instead.
if [[ -e "$APP_DIR/.git" || -e "$SERVICE_DST" || -e /var/lib/crypto-bot/.env \
    || -e "$WATCHDOG_CONTROL_STATE_FILE" || -L "$WATCHDOG_CONTROL_STATE_FILE" ]]; then
  echo "REFUSED: existing installation or watchdog control state detected." >&2
  echo "Use docs/DEPLOY_FASTFORWARD_RUNBOOK.md for updates; nothing was changed." >&2
  exit 1
fi

if [[ ${EUID} -ne 0 ]]; then
  echo "Please run as root (or with sudo)."
  exit 1
fi

if ! getent group cryptobot >/dev/null; then
  groupadd --system cryptobot
fi
if ! getent passwd cryptobot >/dev/null; then
  useradd --system --gid cryptobot --home-dir /var/lib/crypto-bot \
    --create-home --shell /usr/sbin/nologin cryptobot
fi

echo "Installing system packages..."
apt update
apt install -y git python3-venv python3-pip

echo "Cloning or updating repository..."
mkdir -p "$(dirname "$APP_DIR")"
if [[ ! -d "$APP_DIR/.git" ]]; then
  git clone "$REPO_URL" "$APP_DIR"
fi
cd "$APP_DIR"
git fetch origin "$BRANCH"
git checkout "$BRANCH"
git pull --ff-only origin "$BRANCH"

echo "Creating virtual environment and installing dependencies..."
python3 -m venv .venv
. .venv/bin/activate
pip install -U pip
pip install -r requirements.txt

install -d -o cryptobot -g cryptobot -m 0750 /var/lib/crypto-bot
install -d -o cryptobot -g cryptobot -m 0750 "$APP_DIR/data" "$APP_DIR/logs"
chown -R cryptobot:cryptobot "$APP_DIR/data" "$APP_DIR/logs"
install -m 0600 -o cryptobot -g cryptobot "$APP_DIR/.env.example" /var/lib/crypto-bot/.env
echo "Edit /var/lib/crypto-bot/.env with real API keys before enabling live trading."

echo "Installing systemd services..."
install -m 0644 "$SERVICE_SRC" "$SERVICE_DST"
install -m 0644 "$APP_DIR/$RISK_SERVICE_SRC" /etc/systemd/system/crypto-bot-risk.service
install -m 0644 "$APP_DIR/$WATCHDOG_SERVICE_SRC" /etc/systemd/system/crypto-bot-watchdog.service
install -m 0644 "$APP_DIR/$WATCHDOG_TIMER_SRC" /etc/systemd/system/crypto-bot-watchdog.timer
install -d -o root -g root -m 0700 "$(dirname "$WATCHDOG_CONTROL_STATE_FILE")"
printf 'allowed-v1\n' > "$WATCHDOG_CONTROL_STATE_FILE"
chmod 0600 "$WATCHDOG_CONTROL_STATE_FILE"
systemctl daemon-reload
systemctl enable crypto-bot.service crypto-bot-watchdog.timer
systemctl restart crypto-bot.service
systemctl enable --now crypto-bot-watchdog.timer

echo "Service status:"
systemctl status crypto-bot --no-pager -l || true

echo "Deployed commit: $(git rev-parse HEAD)"
echo "Verify parity (read-only, non-zero exit on mismatch):"
echo "  bash scripts/verify_deploy.sh"
echo "Done. Useful commands:"
echo "  journalctl -u crypto-bot -f"
echo "  systemctl restart crypto-bot"
echo "  systemctl status crypto-bot"
echo "  systemctl status crypto-bot-risk.service  # optional when in-process risk is disabled"
