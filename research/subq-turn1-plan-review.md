## Verdict up front

The plan is buildable, but its central claim ("priority collisions change labels") does not hold for the oracle as specified, and its "depth 2 forces multiple segments" claim is backwards. The strongest Flagsmith-native product hiding in this repo is an **override auditor / impact planner** using the environment document plus the engine, not a decision-tree compiler.

---

## Claims

### C1. A segment alone changes no flag; you need a segment override. **CONFIRMED**

- `flagsmith segment create/update` only writes the segment and its rules: `flagsmith-cli/internal/cmd/segment.go` (`segmentCreateCmd`, `segmentUpdateCmd` → `api.Segment{Name, Description, Rules, Feature}`). No override is created.
- Overrides are `FeatureSegment` + `FeatureState(feature_segment=…)`: `flagsmith/api/features/models.py` (`FeatureSegment`, `FeatureState.feature_segment`).
- The write path for overrides is `flagsmith flag update <feature> --segment <id|name> [--enable|--disable] [--value] [--type] [--priority N] [--weight]`: `flagsmith-cli/internal/cmd/flag_update.go` (`flagUpdateCmd`, `flagUpdateSegment`, `applyFlagMutation`).
- PLAN.md §3.8 only runs `segment create` / `segment update`; it never creates an override. Confirmed gap.

### C2. Collisions only matter when overlapping overrides differ. **CONFIRMED for the plan (with one nuance)**

- `flagsmith-engine/flag_engine/segments/evaluator.py`: `evaluate_segments` collects overrides; `_wins_over` picks the lowest `priority`; `evaluate_features` emits the winning override's `enabled`, `value`, `variants`.
- PLAN.md §3.5 oracle is `label(traits) -> bool` and every induced segment is a positive leaf ("leaf = match"), so all overrides serve `enabled=True, value=None`. Swapping which one wins changes nothing but the `reason`.
- Nuance: multivariate **variant weights** are a third dimension. Two overrides with the same enabled/value but different `percentage_allocation` do change the returned variant. The plan has no variants, so the claim stands there.

### C3. Depth 2 does not force multiple segments. **CONFIRMED** (the plan is wrong)

- `flagsmith/api/segments/serializers.py`: `SEGMENT_RULES_MAX_DEPTH = 2`, enforced by `_validate_rules_depth` (top level = 1, one nested level = 2).
- A top-level `ANY` rule with nested `ALL` sub-rules is DNF, and any boolean function has a DNF (`flag_engine/segments/utils.py::get_matching_function` gives `any`/`all`/`none`). The only real ceiling is `SEGMENT_RULES_CONDITIONS_LIMIT = 100` (`api/app/settings/common.py`), checked by `SegmentSerializer._validate_rules_condition_count`.
- PLAN.md §3.5's claim that `checkout_v2` "cannot be expressed in one segment" is wrong unless it needs >100 conditions or per-case values (a single override serves one value).

### C4. The winning segment is observable via `reason`. **CONFIRMED, with one exception**

- `flagsmith-cli/internal/cmd/evaluate.go`: `evalFlag.Reason` (`json:"reason,omitempty"`) and `newEvalView` carry the SDK's reason.
- `flag_engine/segments/evaluator.py`: `evaluate_features` sets `reason=f"TARGETING_MATCH; segment={segment_override['segment_name']}"`.
- Exception: `get_flag_result_from_context` overwrites the reason with `SPLIT; weight=<w>` when a variant is selected, so a multivariate override loses the segment name.
- The full matched set is computed (`EvaluationResult.segments`) but dropped: `evalResult` in `evaluate.go` has only `$schema` and `flags`.

### C5. Full matched set is computable offline from the environment document. **CONFIRMED (with a caveat)**

- `flagsmith environment document` exists: `flagsmith-cli/internal/cmd/environment.go::environmentDocumentCmd`, served by `SDKEnvironmentAPIView` via `Environment.get_environment_document`.
- The document is `map_environment_to_sdk_document` (`api/util/mappers/sdk.py`), built by `map_environment_to_engine` (`api/util/mappers/engine.py`), which includes project segments, rules, conditions and segment feature states.
- `flag_engine.segments.evaluator.get_evaluation_result(context)` returns matched `segments` with names.
- Caveat: you must write your own document→`EvaluationContext` mapper (feature contexts with `priority` from `feature_segment.priority`, identity overrides as a synthetic segment, `identity.key` honouring `use_identity_composite_key_for_hashing`). The server's mapping lives in `api/evaluation/mappers.py`; drift from it is the risk.

### C6. `evaluate` without `--persist` is transient. **CONFIRMED**

- `flagsmith-cli/internal/cmd/evaluate.go::evaluateFlags` sets `transient := !persist` and passes `IdentityEvaluationContext{Transient: &transient}`.
- `api/environments/sdk/serializers.py::IdentifyWithTraitsSerializer.save` routes to `get_identified_transient_identity_and_traits` / `get_transient_identity_and_traits`.
- `api/environments/sdk/services.py`: `get_identified_transient_identity_and_traits` uses `.filter(...).first()` (no create) and `_ensure_transient`; transient traits are never persisted in `Identity.update_traits`.

### C7. Operator gotchas. **CONFIRMED** (semver syntax is `:semver` on the condition value)

- `flag_engine/segments/evaluator.py::context_matches_condition`: for `IN`, `if type(context_value) is int: context_value = str(context_value)`. Bool is `type(...) is bool`, so it is never cast; float is not cast either, so `1.5` never matches string IN values. Values are stringified by `_get_in_values`.
- `_context_value_typed` + `flag_engine/utils/types.py::get_casting_function`: the condition string is cast to the trait's type (`int`, `float`, bool via `v not in ("False","false")`).
- Semver: `flag_engine/utils/semver.py::is_semver` checks `value[-7:] == ":semver"`, applied only when the trait is a string (`_context_value_typed`). So `1.0.0:semver`, exactly as the plan says.
- `_evaluate_modulo`: splits on `"|"` → `divisor|remainder`; non-numeric trait or malformed value returns False.
- `PERCENTAGE_SPLIT`: `object_ids = [segment_key, context_value]`; with a blank property `context_value` is the identity key, so it hashes `[segment_key, identity_key]` (with a property it hashes the trait value instead). `None` → False; comparison is `<=`.
- Also: `CONTAINS` / `NOT_CONTAINS` require a string trait.

### C8. Project-level caps the plan misses. **CONFIRMED**

- `api/projects/models.py`: `max_segments_allowed = 500`, `max_segment_overrides_allowed = 2000`, `max_features_allowed = 1000`.
- Enforced by `api/segments/serializers.py::_validate_project_segment_limit` and `features/feature_segments/limits.py::exceeds_segment_override_limit`.
- PLAN.md §3.6 lists only depth, 100 conditions, 1000-char values.
- Bonus correction: the plan's use of `MAX_AUDIENCE_SEGMENTS` as a general segment limit is wrong. It is `api/experimentation/constants.py::MAX_AUDIENCE_SEGMENTS` (experiment audience only).

### C9. Confirmation prompts. **PARTLY**

- `flagsmith-cli/internal/cmd/prompts.go`: `confirmOrYes` / `confirmed`. `--yes` is a persistent flag (`root.go::yesFlag`); without a TTY it is a usage error naming `--yes`.
- Prompts: `flag update`/`enable`/`disable` (`flag_update.go::applyFlagMutation`), `flag reorder` (`flag_reorder.go::runFlagReorder`), `flag delete`, `feature delete`, `environment delete`, `project delete`, `segment delete`.
- **No prompt** for `segment create` or `segment update` (`segment.go`).
- `--no-input` (`FLAGSMITH_NO_INPUT`) is orthogonal: it disables prompts, it does not authorise.

### C10. Transpiling the policy beats inducing a tree from samples. **CONFIRMED**

When the oracle is code you control (PLAN.md §3.5 says it is a policy module plus pytest suite), exact transpilation to DNF is strictly better than an approximate decision-tree fit. Induction only earns its place when labels come from somewhere you cannot read: logs, an external black-box service, or a legacy targeting system. The plan's own premise undermines its compiler.

---

## Q1. Is the premise real?

Honestly: **almost nobody has a "labeled persona set plus a deterministic oracle"**. That is a hackathon-shaped dataset, not a real artefact. The realistic situations are:

- You have an entitlement/eligibility policy in code and want a Flagsmith mirror so non-engineers can tweak it. Then you transpile, not induce.
- You migrated from a homegrown targeting system and have logs. Then labels exist but the oracle does not.
- You already have a segment tree nobody trusts. Then you want an auditor.

The strongest honest reframing is **(b), the auditor**, optionally fused with **(a)** for the agent flavour:

**`personac audit` / `personac plan`** (Flagsmith-load-bearing, no LLM in the grading path):

1. `flagsmith environment document` → offline engine harness (`get_evaluation_result`).
2. Over a persona sample (or trait-domain corners), compute for each feature the **full matched segment set** and **which override wins**.
3. Report:
   - **Shadowed/dead overrides**: segment B matches, but A always wins with the same value, so B has never served anything. (Only meaningful where overrides differ, per C2.)
   - **Live conflicts**: two matching overrides with different enabled/value/variants; how many personas flip if reordered.
   - **Coercion traps**: `IN` against a boolean trait (can never match), semver condition without `:semver`, `MODULO` malformed, `CONTAINS` on a non-string trait.
   - **Unreachable rules**: a condition that no observed trait value can satisfy.
4. `personac plan --fix` shows a diff: `flag reorder`, `--priority N` moves, condition edits. Human approves, then it applies with the CLI and re-audits.

The "wow" is a shadowed override that has been silently doing nothing for months, plus a type trap that can never match, fixed live and re-audited clean. That is a real bug class, it is pure Flagsmith semantics, and it is visual.

The **(a)** variant (LLM authors segment+override JSON from a spec, engine grades it) is a fine Track 02 wrapper, but keep the LLM strictly in the authoring path and say so in the video.

---

## Q2. Exact CLI surface needed

All from `flagsmith-cli/internal/cmd/*`.

**Auth / context**
- `flagsmith init [--project <id|name>] [--organisation <id|name>] [--environment <key>] [--create-project <name>] [--create-environment <name>] [--api-url <url>] [--sdk-api-url <url>] [--yes]`
- `flagsmith login [--no-browser]`, `flagsmith logout`, `flagsmith auth status`, `flagsmith auth token`
- `flagsmith config` (provenance of every resolved value)

**Feature / variants**
- `flagsmith feature create <name> [--value <v>] [--enabled] [--description <d>] [--variants @file|-|json]`
- `flagsmith feature variant add <feature> --value <v> [--weight <w>] [--key <k>] [--type string|integer|boolean]`
- `flagsmith feature get <feature>`, `flagsmith feature list [--include-archived]`

**Segments**
- `flagsmith segment create <name> --rules @rules.json [--description <d>] [--feature <id|name>]`
- `flagsmith segment update <segment> --rules @rules.json`
- `flagsmith segment list [--include-feature-specific]`, `flagsmith segment get <segment>`, `flagsmith segment delete <segment> [--yes]`

**Segment override (the step PLAN.md omits)**
- `flagsmith flag update <feature> --segment <id|name> --enable|--disable --value <v> [--type …] [--priority N] [--weight <key|id>=<pct>] [--yes]`
- shorthand: `flagsmith flag enable|disable <feature> --segment <…>`
- `flagsmith flag reorder <feature> <segment>... [--yes]`
- `flagsmith flag delete <feature> --segment <id|name> [--yes]`
- read back: `flagsmith flag list --feature <f>`, `flagsmith flag list --segment <s>`, `flagsmith flag get <f> --segment <s>`

**Inspection**
- `flagsmith environment document [environment] [--jq …]`
- `flagsmith environment list`, `flagsmith environment get <env>`, `flagsmith environment key list|create|delete <env>`
- `flagsmith evaluate [feature] [--identity <id>] [--trait k=v]... [--persist] [--json] [--js] [--jq <expr>] [--test]`

**Forced `flagsmith api` fallbacks**
- Setting traits directly: only `evaluate --persist` or `flagsmith api <path> -X POST -F …`.
- Anything the CLI lacks: no experiment/metric/warehouse commands, no change requests, no release pipelines, no identity CRUD, no compare/diff. None of these are needed for the auditor.
- `flagsmith api <path> [-X METHOD] [-F k=v] [-f k=v] [--input file|-] [-H 'Name: value'] [--sdk] [--include]`.

---

## Q3. Fastest local Flagsmith on macOS

The repo root has a working `docker-compose.yml`:

```bash
curl -o docker-compose.yml https://raw.githubusercontent.com/Flagsmith/flagsmith/main/docker-compose.yml
docker compose up -d
```

It runs `postgres:15.5-alpine`, a one-off `migrate-db`, `flagsmith` (port 8000, `serve`) and `flagsmith-task-processor` (port 8001). Defaults are inline in `x-flagsmith-env` (`DATABASE_URL`, `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS: '*'`, `TASK_RUN_METHOD: TASK_PROCESSOR`, `EXPERIMENTATION_ENABLED: 'true'`). OrbStack or Docker Desktop both work.

**Admin creation:** open `http://localhost:8000`. On a fresh install the dashboard shows "Welcome to Flagsmith" → Get Started → the first account is a superuser. (Alternative: `docker compose exec flagsmith flagsmith createsuperuser`.)

**CLI admin credential:**
- Preferred for local: `flagsmith login --api-url http://localhost:8000` (browser OAuth; the local API serves `/.well-known/oauth-authorization-server`), or
- Organisation Settings → API Access → Create API Key, then `export FLAGSMITH_API_KEY_localhost_8000=<key>` (host-scoped, see `internal/cmd/envcred.go::scopedEnvName`; the unscoped `FLAGSMITH_API_KEY` is only trusted for `api.flagsmith.com`).

**SDK environment key** (needed by `evaluate`): Environment Settings → SDK Keys → client-side key. Then `-e <key>` or `FLAGSMITH_ENVIRONMENT_KEY_localhost_8000=<key>`. Note `sdkApiUrl` follows a non-default `apiUrl`, so it resolves to `http://localhost:8000` and `evaluate` hits `http://localhost:8000/api/v1/`.

---

## Q4. Top risks in the next 28 hours

1. **No override → no effect.** `segment.go` writes only rules; overrides need `flag_update.go`. PLAN.md §3.8 never does it. The demo would show segments that change nothing.
2. **The collision story is a no-op for boolean labels.** `flag_engine/segments/evaluator.py::_wins_over` + `evaluate_features`; all-positive overrides make the winner irrelevant (C2). Use distinct multivariate values or negated overrides.
3. **The multi-segment premise is wrong.** `api/segments/serializers.py::_validate_rules_depth`; DNF fits one segment. Judges who know Flagsmith will spot the wrong claim in PLAN.md.
4. **Limits bite.** `api/app/settings/common.py`: `SEGMENT_RULES_CONDITIONS_LIMIT=100`, `SEGMENT_CONDITION_VALUE_LIMIT=1000`; `api/projects/models.py`: `max_segments_allowed=500`, `max_segment_overrides_allowed=2000`. PLAN.md §3.6 ignores the project caps.
5. **Operator/type traps silently produce false negatives.** `flag_engine/segments/evaluator.py::context_matches_condition` (bool never matches `IN`), `_matches_context_value`, `_evaluate_modulo` (`divisor|remainder`), `flag_engine/utils/semver.py::is_semver` (`:semver` on the condition value, string traits only).
3. **Credential scoping wastes an hour.** `internal/cmd/resolve.go::sdkEnvironmentKey`, `envcred.go::scopedEnvName`, `auth/kind.go::ValidateMasterKey` (`ErrServerSideKey`): the server-side `ser.` key is rejected as an environment context, and the Admin key must be host-scoped for a self-hosted URL.
7. **Non-interactive prompts fail the run.** `prompts.go::confirmOrYes`; `flag update --segment`, `flag reorder`, deletes all require `--yes` without a TTY.
8. **`evaluate` hides what you need.** `evaluate.go::evalResult` drops `segments`, and `get_flag_result_from_context` overwrites the segment reason with `SPLIT; weight=…` for multivariate flags. Build collision analysis on the environment document + engine (C5), not on `evaluate`.
9. **Old instance or workflow-gated environment rejects writes.** `internal/api/client.go::MinFlagWriteVersion` ("2.263.0"), `classifyFlagWrite`, `ErrWorkflowGated`. Pin the image to a current tag.

---

## Q5. Cut-down scope that finishes and films by Sunday 14:00

**Product:** `personac` (or whatever name), one command group, one demo story.

- `personac audit --environment <key>`: fetch the environment document, evaluate a persona sample offline with `flagsmith-flag-engine`, print shadowed overrides, live conflicts, and coercion traps.
- `personac plan --fix`: render the proposed reorder/priority diff with an impact count ("37 personas currently resolve to segment A; after reorder, 12 flip").
- `personac apply --yes`: call `flagsmith flag reorder` / `flag update --segment --priority`, then re-audit.
- One `skills/flag-segment-compiler/SKILL.md` (or better, `flag-override-auditor`) with `--json --jq` usage and a measured token table.

**Keep**
- Local docker compose instance, one project, one environment.
- ~1,000 seeded mimesis personas, flattened scalars, committed snapshot.
- One multivariate feature with 3 variants and 3 segment overrides at priorities 0/1/2, deliberately containing: a fully shadowed override, a partial conflict, and one `IN`-against-bool trap.
- The engine harness (document → context → `get_evaluation_result`).
- Audit table, fix diff, re-audit clean. Record that.

**Cut**
- Decision-tree induction (replace with exact DNF transpilation only if you need a "compile" verb at all).
- The second policy (`checkout_v2`), the repair loop, the confusion matrix, the Nemotron augmentation, MCP server.
- Any claim about depth 2 forcing multiple segments.

**Schedule**
- Today: compose up, CLI auth, `environment document` round-trip, engine harness mapping (this is the risky part: budget 6 hours).
- Saturday: audit checks (shadowing, conflicts, coercion), persona generator, one multivariate fixture, output tables.
- Saturday night: `plan` + `apply` via CLI, re-audit, tests.
- Sunday morning: SKILL.md, README with honest limitations, token table.
- Sunday 12:00: freeze code; 12:00–14:00 record the 2–3 min video (audit → found shadowed override → fix → reorder → clean), then submit.