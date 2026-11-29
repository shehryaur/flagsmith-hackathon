#!/usr/bin/env bash
# Start local self-hosted Flagsmith (idempotent).
#   scripts/infra/up.sh            # colima + compose up -d + wait for /health
#   FLAGSMITH_IMAGE_TAG=2.295.2 scripts/infra/up.sh   # pin an image tag
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE_FILE="$ROOT/docker/docker-compose.yml"
API_URL="${FLAGSMITH_API_URL:-http://localhost:8000}"

# docker compose plugin lives in Homebrew's dir; fall back to docker-compose.
if docker compose version >/dev/null 2>&1; then
  DC=(docker compose -f "$COMPOSE_FILE")
elif command -v docker-compose >/dev/null 2>&1; then
  DC=(docker-compose -f "$COMPOSE_FILE")
else
  echo "docker compose not found (add /opt/homebrew/lib/docker/cli-plugins to cliPluginsExtraDirs)" >&2
  exit 1
fi

# 1. colima (only if docker isn't reachable already: OrbStack/Docker Desktop also fine)
if ! docker info >/dev/null 2>&1; then
  if command -v colima >/dev/null 2>&1; then
    echo "==> starting colima (4 CPU / 8 GiB / 60 GiB)"
    colima start --cpu 4 --memory 8 --disk 60
  else
    echo "docker daemon not reachable and colima not installed" >&2
    exit 1
  fi
fi
docker info --format '==> docker {{.ServerVersion}} ({{.OperatingSystem}}, {{.NCPU}} CPU, {{.MemTotal}} B)'

# 2. compose up
echo "==> docker compose up -d"
"${DC[@]}" up -d

# 3. wait for API health
echo -n "==> waiting for $API_URL/health/"
for i in $(seq 1 180); do
  if curl -fsS "$API_URL/health/" >/dev/null 2>&1; then
    echo " ok (${i}x2s)"
    break
  fi
  if [ "$i" = 180 ]; then
    echo " TIMEOUT"
    "${DC[@]}" ps
    "${DC[@]}" logs --tail 50 flagsmith
    exit 1
  fi
  echo -n "."
  sleep 2
done

# 4. status
"${DC[@]}" ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}'
echo "==> API version: $(curl -fsS "$API_URL/version/" 2>/dev/null || echo '?')"
echo "==> Postgres: postgresql://postgres:password@localhost:${CONDITION_PG_PORT:-5432}/flagsmith"
