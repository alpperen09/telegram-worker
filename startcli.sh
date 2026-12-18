#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

mkdir -p data
chmod 700 data 2>/dev/null || true

if ! docker compose ps --status running --services 2>/dev/null | grep -qx "tgworker"; then
  echo "tgworker arka plan servisi başlatılıyor..."
  docker compose up -d --build
fi

for _ in $(seq 1 40); do
  if docker compose exec -T tgworker test -S /app/data/control.sock 2>/dev/null; then
    break
  fi
  sleep 0.5
done

if ! docker compose exec -T tgworker test -S /app/data/control.sock 2>/dev/null; then
  echo "Hata: tgworker arka plan servisi hazır değil. Loglar:" >&2
  docker compose logs --tail=30 tgworker >&2
  exit 1
fi

exec docker compose exec -it tgworker python -m app.cli
