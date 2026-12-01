#!/usr/bin/env bash
# RETIRED — this script must never deploy.
#
# The former one-shot deploy ran `git reset --hard origin/main`, wrote trading
# flags into the repo .env (the service reads /var/lib/crypto-bot/.env),
# added an SSH key to root's SSH login authorization, overwrote the systemd unit and
# restarted the service without a backup, operator stop, revision check or
# LIVE_BUYS_ENABLED review. It is kept only so that `curl .../deploy-now.sh | bash`
# fails closed instead of deploying. There is intentionally no override.
#
# Use the reviewed, operator-run procedure instead:
#   docs/DEPLOY_FASTFORWARD_RUNBOOK.md
#   (gate: scripts/deploy_gate.py — read-only prerequisite checks)
echo "REFUSED: scripts/deploy-now.sh is retired and performs no actions." >&2
echo "Follow docs/DEPLOY_FASTFORWARD_RUNBOOK.md (human-approved, gated deployment)." >&2
exit 1
