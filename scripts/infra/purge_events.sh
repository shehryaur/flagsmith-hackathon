#!/usr/bin/env bash
# Delete SDK experimentation events whose identifier starts with a prefix (default: infra-),
# e.g. the smoke-test events written while verifying the stack, so they don't pollute results.
#   scripts/infra/purge_events.sh            # deletes identifier LIKE 'infra-%'
#   scripts/infra/purge_events.sh hill-      # deletes identifier LIKE 'hill-%'
#   scripts/infra/purge_events.sh --all      # deletes every event in the table
set -euo pipefail
PREFIX="${1:-infra-}"
if [ "$PREFIX" = "--all" ]; then
  SQL="delete from experimentation_sdkexperimentationevent"
else
  case "$PREFIX" in *[!A-Za-z0-9_-]*) echo "prefix must be [A-Za-z0-9_-]" >&2; exit 2;; esac
  SQL="delete from experimentation_sdkexperimentationevent where identifier like '${PREFIX}%'"
fi
docker exec flagsmith_postgres psql -U postgres -d flagsmith -c "$SQL" \
  -c "select event, count(*) from experimentation_sdkexperimentationevent group by 1 order by 1"
echo "note: stored exposures/results payloads are recomputed only on the next refresh (scripts/infra/experiment.py --refresh)"
