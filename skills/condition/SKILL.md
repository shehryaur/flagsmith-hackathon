---
name: condition
description: Decide whether and how to target a Flagsmith flag by segment, using experiment data, and deploy only what survives. Use when asked to "segment" or personalise a rollout from A/B results, to turn experiment results into a Flagsmith config, or to check whether a segment/override change is safe. Runs held-out statistics (Gate A) and Flagsmith's own engine over real identities (Gate B), stops for human approval, writes through the flagsmith CLI, verifies live parity, and can roll back.
---

# Condition

Run from the repo root with `.env` loaded (`set -a; . ./.env; set +a`). Always pass `--json` and read
only the `jq` projection shown; never print whole reports or environment documents.

## 1. Vet (Gate A, read-only)

```bash
uv run condition run --source flagsmith --context <global|womens_campaign> --seed 7 --json \
 | jq -c '{rec: .recommendation.text, rows: [.rows[] | {c: .candidate[0:60], v: .verdict}]}'
```
To explain one refusal: `jq -r '.rows[] | select(.verdict != "BASELINE") | "\(.verdict): \(.reason)"' run/<context>/report.json | head -5`.
Never cite an in-sample gain as a reason to ship. `REFUSED`/`NOT_ENOUGH_DATA` are answers, not failures.

## 2. Plan + Gate B (read-only)

The deployable artifact is the run's **recommended action**: a PASS policy (segments) or a baseline
("everyone gets X" = the deploy feature's default). Default target is a NEW feature
`email_campaign_policy`: never deploy onto a feature with a running experiment.
```bash
uv run condition gate-b --report run/<context> --json \
 | jq -c '{plan_hash, feature, new_feature, default, segments, blocking, findings, notes}'
```
Exit 2 = BLOCKED: report `findings` (`F1` = identities re-bucketed inside a running experiment,
`F7` = split stops, `FLIP` = flag changes) and stop. Other candidates need
`--candidate NAME --override-verdict <its verdict> --reason "..."`: only if the human asks.

## 3. STOP: human approval

Show the human: policy, Gate A verdict, target feature, segments, default, Gate B blocking/flips.
Ask "Apply plan <hash[0:12]>?" and **wait**. Do not run `approve --yes` unless the human said yes in
this conversation to this hash. Prefer letting them run `uv run condition approve` (interactive `[y/N]`).
Never pass `--allow-rebucket` on your own.

## 4. Apply, verify (writes)

```bash
uv run condition approve --yes --json | jq -c '{approved, plan_hash}'          # only after explicit yes
uv run condition apply --plan-hash <hash12> --json | jq -c '{applied, created}'
uv run condition verify --json | jq -c '{ok, off: .offline.agreement, reaudit: .reaudit.blocking, live: "\(.live.agree)/\(.live.sampled)"}'
```
`ok:false` or a non-zero exit means the live state disagrees: report it, offer rollback, don't claim success.
Spot-check one identity: `flagsmith evaluate email_campaign_policy --identity <id> --trait k=v --jq .value`.

## 5. Rollback (writes; only on request)

`uv run condition rollback --json | jq -c '{rolled_back, removed, failed}'` removes exactly what apply created
(overrides, segments, feature; restores a changed default).

## Rules

- All writes go through `condition apply` (which shells out to the `flagsmith` CLI, logged in `run/apply_log.jsonl`). No raw API writes, no SQL.
- `apply` refuses: no/edited approved plan, blocking Gate B, a non-completed experiment on the target. Don't work around a refusal; explain it.
- Trap lookup (one line each): `references/flagsmith-traps.md`.
