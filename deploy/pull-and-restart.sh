#!/bin/bash
set -euo pipefail
ROOT="${SMS_DELIVERY_ROOT:-/opt/sms-delivery}"
cd "$ROOT"
if [[ -d .git ]]; then
  git fetch origin main
  git checkout main
  git pull --ff-only origin main
else
  echo "WARN: no git in $ROOT" >&2
fi
docker compose build --pull sms-delivery 2>/dev/null || docker compose build sms-delivery
docker compose up -d
docker compose ps
curl -sf -o /dev/null -w 'health HTTP %{http_code}\n' http://127.0.0.1:8001/health || true