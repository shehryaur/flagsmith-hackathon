#!/usr/bin/env bash
# Condition, the whole story (PLAN §6), against the live self-hosted Flagsmith.
# Unattended: the only --yes is in section 6, where the script explicitly stands in for the human.
# Every number printed is computed in this run.
set -euo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a
export PATH="$HOME/.local/bin:$PATH"
CTX_W="womens_campaign"
CAND_W="womens buyers -> womens, else control"

# DEMO_PAUSE=3 scripts/demo/full_demo.sh   -> pause between sections (watch `condition dashboard` update)
h() { [[ -n "${DEMO_PAUSE:-}" ]] && sleep "$DEMO_PAUSE"; printf '\n\033[1;36m══════ %s ══════\033[0m\n' "$*" >&2; }
say() { printf '\033[2m# %s\033[0m\n' "$*" >&2; }
run() { printf '\033[1m$ %s\033[0m\n' "$*" >&2; "$@"; }   # banners on stderr: stdout stays pipeable
expect_rc() {  # expect_rc <rc> <cmd...>: run, assert the exit code
  local want=$1; shift; printf '\033[1m$ %s\033[0m\n' "$*" >&2; set +e; "$@"; local rc=$?; set -e
  [[ $rc == "$want" ]] || { echo "expected exit $want, got $rc" >&2; exit 1; }
  say "exit $rc (expected)"
}

h "0. Preflight: the live instance"
[[ -n "${DEMO_SHORT:-}" ]] || uv run condition rollback >/dev/null 2>&1 || true   # leftovers (record.sh already cleaned)
run flagsmith feature list
say "experiment 1 on email_campaign (64,000 replayed customers):"
curl -s -H "Authorization: Token $FLAGSMITH_ADMIN_TOKEN" \
  "$FLAGSMITH_API_URL/api/v1/environments/$FLAGSMITH_CLIENT_ENVIRONMENT_KEY/experiments/" \
  | jq -c '(.results // .)[] | select(.feature.name == "email_campaign") | {id, name, status, started_at}'

h "1. Global question: which email per customer? (Gate A)"
run uv run condition run --source flagsmith --context global --seed 7 --json \
  | jq -c '{rec: .recommendation.text, rows: [.rows[] | {c: .candidate[0:70], in_sample: .gate_a.train_gain, held_out: .gate_a.gain, v: .verdict}]}' \
  | jq .
say "the overfit fine-cell tree, in-sample vs held-out:"
jq -r '.rows[] | select(.candidate | startswith("fine-cell")) | "\(.verdict): \(.reason)"' run/global/report.json

h "2. Campaign question: who should get the Women's email? (Gate A)"
run uv run condition run --source flagsmith --context "$CTX_W" --seed 7 --json \
  | jq -c '{rec: .recommendation.text, rows: [.rows[] | {c: .candidate[0:70], v: .verdict}]}' | jq .
jq -r --arg c "$CAND_W" '.rows[] | select(.candidate == $c) | "\(.verdict): \(.reason)"' run/$CTX_W/report.json

h "3. A first deploy plan that would break the running experiment (Gate B)"
say "Gate A refuses to plan a non-PASS candidate at all:"
expect_rc 1 uv run condition gate-b --report run/$CTX_W --candidate "$CAND_W" --feature email_campaign --run-dir run/demo-unsafe
say "with the verdict override recorded, the naive plan: fixed-value override on email_campaign"
expect_rc 2 uv run condition gate-b --report run/$CTX_W --candidate "$CAND_W" --feature email_campaign \
  --override-verdict NOT_ENOUGH_DATA --reason "demo: show Gate B on the experiment's feature" \
  --run-dir run/demo-unsafe --json
say "the 'fix F7' variant: keep the 33/33 split in the override -> F1 re-bucketing"
expect_rc 2 uv run condition gate-b --report run/$CTX_W --candidate "$CAND_W" --feature email_campaign --keep-split \
  --override-verdict NOT_ENOUGH_DATA --reason "demo: show F1" --run-dir run/demo-unsafe --json
jq -r '.gate_b.findings[] | select(.code == "F1") | "F1 re-bucketed: \(.count) identities"' run/demo-unsafe/plan.json
say "approve refuses a blocking plan, even with --yes; apply refuses without approval:"
expect_rc 1 uv run condition approve --run-dir run/demo-unsafe --yes --json
expect_rc 1 uv run condition apply --run-dir run/demo-unsafe --json

if [[ -z "${DEMO_SHORT:-}" ]]; then
h "4. The segment path, honestly: overridden verdict, shown in red, dry run only"
expect_rc 0 uv run condition gate-b --report run/$CTX_W --candidate "$CAND_W" \
  --override-verdict NOT_ENOUGH_DATA --reason "pipeline demo; Gate A says it needs ~3.3x the data" \
  --run-dir run/demo-segment --json
say "the script stands in for the human here, for a dry run only:"
run uv run condition approve --run-dir run/demo-segment --yes
run uv run condition apply --run-dir run/demo-segment --dry-run

fi

h "5. The safe deploy: the global recommendation, onto a NEW feature (Gate B)"
expect_rc 0 uv run condition gate-b --report run/global --json
HASH=$(jq -r .plan_hash run/plan.json)

h "6. Human approval  [the script answers 'y' on the human's behalf: --yes]"
run uv run condition approve --yes

h "7. Apply through the flagsmith CLI"
run uv run condition apply --plan-hash "${HASH:0:12}"
say "every write, with its exit code (run/apply_log.jsonl):"
jq -c 'select(.dry_run == false) | {argv: .argv[1:4], rc}' run/apply_log.jsonl | tail -3

h "8. Verify: re-pull, re-audit, offline vs policy on all units, live evaluate parity"
run uv run condition verify --live-sample 50
run flagsmith evaluate email_campaign_policy --identity h00042 --trait womens=true --json
say "the experiment's own feature is untouched:"
run flagsmith evaluate email_campaign --identity h00042 --jq .variant

if [[ -z "${DEMO_SHORT:-}" ]]; then
  h "9. Bonus findings from the same engine"
  run uv run condition findings
fi

h "10. Rollback: remove exactly what the plan created"
run uv run condition rollback
run flagsmith feature list
h "done"
