#!/usr/bin/env bash
# One command for the demo video: start from an empty dashboard, run every step slowly, end with the
# live proof against Flagsmith. Keep `uv run condition dashboard --open` on screen while it runs.
#   scripts/demo/record.sh              # 4 s pause between steps
#   DEMO_PAUSE=6 scripts/demo/record.sh # slower
set -euo pipefail
cd "$(dirname "$0")/../.."
export DEMO_PAUSE="${DEMO_PAUSE:-4}"
export DEMO_SHORT=1   # skip the dry-run and known-issues sections: keeps the log short

# 1. Clear this run's results (archived, not deleted) so the dashboard starts empty.
uv run condition dashboard --reset >/dev/null
date -u +%Y-%m-%dT%H:%M:%S+00:00 | python3 -c 'import json,sys; print(json.dumps({"at": sys.stdin.read().strip()}))' > run/demo_started.json
echo "dashboard cleared. Starting in ${DEMO_PAUSE}s..." >&2
sleep "$DEMO_PAUSE"

# 2. The whole pipeline, step by step.
scripts/demo/full_demo.sh

# 3. Live proof: predicted vs Flagsmith's own count, on a throwaway experiment.
printf '\n\033[1;36m══════ 11. Live proof: Condition predicts, Flagsmith counts ══════\033[0m\n' >&2
sleep "$DEMO_PAUSE"
PID="proof-$$"
uv run python -c "from condition.activity import record; record('start', id='$PID', command='proof', argv=['proof'])"
rc=130
trap 'uv run python -c "from condition.activity import record; from condition.narrate import narrate; record(\"end\", id=\"$PID\", command=\"proof\", argv=[\"proof\"], rc=$rc, seconds=0, summary=narrate(\"proof\", [], $rc))"' EXIT
set +e; uv run python scripts/findings/live_f1_excluded.py; rc=$?; set -e
printf '\n\033[1;36m══════ finished ══════\033[0m\n' >&2
