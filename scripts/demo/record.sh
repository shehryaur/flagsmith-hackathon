#!/usr/bin/env bash
# One command for the demo video: start from an empty dashboard, run every step slowly, end with the
# live proof against Flagsmith. Keep `uv run condition dashboard --open` on screen while it runs.
#   scripts/demo/record.sh              # 4 s pause between steps
#   DEMO_PAUSE=6 scripts/demo/record.sh # slower
set -euo pipefail
cd "$(dirname "$0")/../.."
export DEMO_PAUSE="${DEMO_PAUSE:-4}"

# 1. Clear this run's results (archived, not deleted) so the dashboard starts empty.
uv run condition rollback >/dev/null 2>&1 || true
ARCH="run/archive/$(date +%Y%m%d-%H%M%S)"; mkdir -p "$ARCH"
for p in run/global run/womens_campaign run/unsafe run/demo-unsafe run/demo-segment \
         run/plan.json run/approved_plan.json run/applied.json run/verify.json run/apply_log.jsonl \
         run/env_before.json run/env_after_plan.json run/env_after_apply.json run/activity.jsonl; do
  [[ -e "$p" ]] && mv "$p" "$ARCH/"
done
date -u +%Y-%m-%dT%H:%M:%S+00:00 | python3 -c 'import json,sys; print(json.dumps({"at": sys.stdin.read().strip()}))' > run/demo_started.json
echo "dashboard reset (old results in $ARCH). Starting in ${DEMO_PAUSE}s..." >&2
sleep "$DEMO_PAUSE"

# 2. The whole pipeline, step by step.
scripts/demo/full_demo.sh

# 3. Live proof: predicted vs Flagsmith's own count, on a throwaway experiment.
printf '\n\033[1;36m══════ 11. Live proof: Condition predicts, Flagsmith counts ══════\033[0m\n' >&2
sleep "$DEMO_PAUSE"
uv run python -c 'from condition.activity import record; record("start", id="proof", command="proof", argv=["proof"])'
set +e; uv run python scripts/findings/live_f1_excluded.py; rc=$?; set -e
uv run python -c "from condition.activity import record; record('end', id='proof', command='proof', argv=['proof'], rc=$rc, seconds=0)"
printf '\n\033[1;36m══════ finished ══════\033[0m\n' >&2
