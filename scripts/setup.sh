#!/bin/sh
# Writes .env with fresh random secrets. Does nothing if .env already exists.
set -eu
cd "$(dirname "$0")/.."
[ -f .env ] && exit 0
b64() { head -c 32 /dev/urandom | base64 | tr -d '\n'; }
urlsafe() { b64 | tr '+/' '-_'; }
umask 077
cat > .env <<EOF
# Created by scripts/setup.sh. Do not commit. See .env.example for all settings.
# If SURGE_ENCRYPTION_KEY is lost, the webhook secrets stored in Postgres cannot be read any more.
SURGE_ENCRYPTION_KEY=$(urlsafe)
SURGE_BOOTSTRAP_API_KEY=srg_$(urlsafe | tr -d '=')
RECEIVER_SECRET=whsec_$(b64)
EOF
echo "created .env with new random secrets"
