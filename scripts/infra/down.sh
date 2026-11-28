#!/usr/bin/env bash
# Stop local Flagsmith.
#   scripts/infra/down.sh             # stop containers, KEEP data (pgdata volume)
#   scripts/infra/down.sh --wipe      # also delete the Postgres volume (full reset; re-run bootstrap.py)
#   scripts/infra/down.sh --colima    # also stop the colima VM
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE_FILE="$ROOT/docker/docker-compose.yml"
if docker compose version >/dev/null 2>&1; then DC=(docker compose -f "$COMPOSE_FILE"); else DC=(docker-compose -f "$COMPOSE_FILE"); fi

WIPE=0; STOP_COLIMA=0
for a in "$@"; do
  case "$a" in
    --wipe) WIPE=1 ;;
    --colima) STOP_COLIMA=1 ;;
    *) echo "unknown arg $a" >&2; exit 2 ;;
  esac
done

if docker info >/dev/null 2>&1; then
  if [ "$WIPE" = 1 ]; then "${DC[@]}" down -v; else "${DC[@]}" down; fi
fi
if [ "$STOP_COLIMA" = 1 ] && command -v colima >/dev/null 2>&1; then colima stop; fi
echo "==> down (wipe=$WIPE, colima_stopped=$STOP_COLIMA)"
