# NOTES

## Infra

_Written by the infra agent, 2026-11-28. Every command below was actually run. Outputs are trimmed, and secrets are redacted as `abcd…xy`._

### Stack

| Piece | Version / value |
|---|---|
| Docker runtime | colima 0.10.3 (`colima start --cpu 4 --memory 8 --disk 60`), Docker 29.10.1, compose plugin via `cliPluginsExtraDirs` in `~/.docker/config.json` |
| Flagsmith image | `docker.flagsmith.com/flagsmith/flagsmith:latest` = **2.295.2** (`/version/`: `experimentation_enabled: true, is_saas: false`), the same version as `vendor/src/flagsmith`. Pin it with `FLAGSMITH_IMAGE_TAG=2.295.2` |
| Compose | `docker/docker-compose.yml` (a copy of the vendor file). Changes: project name `condition`; Postgres published on **127.0.0.1:5432**; task processor bound to 127.0.0.1:8001; image tag variable. The task processor is required (`TASK_RUN_METHOD: TASK_PROCESSOR`) because exposures/results are computed as queued tasks |
| CLI | `flagsmith` v2.0.0 at `~/.local/bin/flagsmith` (`curl -fsSL https://get.flagsmith.com \| sh -s -- --no-modify-path`) |
| API | http://localhost:8000. Postgres DSN `postgresql://postgres:password@localhost:5432/flagsmith` |

### Commands

```bash
scripts/infra/up.sh                                   # idempotent: colima, compose up -d, wait /health/, print status + /version/
uv run python scripts/infra/bootstrap.py [-v]         # idempotent: admin user, org, keys, project, env, feature, warehouse -> .env
uv run python scripts/infra/experiment.py --create    # metrics visit/conversion/spend + experiment (status created)
uv run python scripts/infra/experiment.py --start     # created -> running, writes FLAGSMITH_EXPERIMENT_STARTED_AT
uv run python scripts/infra/experiment.py --status [--json]   # experiment + email_campaign feature states from the env document
uv run python scripts/infra/experiment.py --refresh   # queue exposures+results recompute (throttle: once per 5 min each)
uv run python scripts/infra/experiment.py --results   # stored exposures/results payloads
uv run python scripts/infra/experiment.py --probe 300 --label X [--against Y]  # live variants of transient ids probe-0..N-1, diff
scripts/infra/purge_events.sh [prefix|--all]          # delete events by identifier prefix (default infra-)
scripts/infra/down.sh [--wipe] [--colima]             # stop; --wipe drops the pgdata volume (then re-run bootstrap)
set -a; . ./.env; set +a                              # load the CLI env vars into the shell
```

### `.env` keys (written by bootstrap.py / experiment.py, mode 600, gitignored)

| Var | Meaning |
|---|---|
| `FLAGSMITH_API_URL` | `http://localhost:8000` (the CLI's Admin API URL; the SDK URL follows it automatically) |
| `FLAGSMITH_API_KEY_localhost_8000` | **Organisation (master) API key**, the CLI's Admin credential (host-scoped name, required for non-default hosts). Header `Authorization: Api-Key <key>` |
| `FLAGSMITH_ENVIRONMENT_KEY_localhost_8000` | **server-side key** `ser.…`, the CLI's SDK credential (`environment document`, `evaluate`). Host-scoped too: the unscoped `FLAGSMITH_ENVIRONMENT_KEY` is ignored for localhost |
| `FLAGSMITH_ENVIRONMENT` | client-side env key: the CLI's environment context for Admin commands (a `ser.` key is refused here) |
| `FLAGSMITH_ORGANISATION`, `FLAGSMITH_PROJECT` | CLI context (ids) |
| `FLAGSMITH_CLIENT_ENVIRONMENT_KEY`, `FLAGSMITH_SERVER_KEY` | the same two env keys under plain names, for Python (`X-Environment-Key` header) |
| `FLAGSMITH_ORG_ID`, `FLAGSMITH_PROJECT_ID`, `FLAGSMITH_ENVIRONMENT_ID`, `FLAGSMITH_FEATURE_ID`, `FLAGSMITH_FEATURE_NAME` | ids (all `1` on a fresh volume), `email_campaign` |
| `FLAGSMITH_VARIANT_OPTION_IDS` | `mens:1,womens:2` (multivariate option ids, keyed by variant key) |
| `FLAGSMITH_WAREHOUSE_CONNECTION_ID` | Flagsmith-database warehouse connection |
| `FLAGSMITH_ADMIN_EMAIL`, `FLAGSMITH_ADMIN_PASSWORD`, `FLAGSMITH_ADMIN_TOKEN` | superuser `admin@condition.local`; DRF token, header `Authorization: Token <key>` (used for experiments) |
| `FLAGSMITH_EXPERIMENT_ID`, `FLAGSMITH_EXPERIMENT_STARTED_AT`, `FLAGSMITH_METRIC_IDS` | from experiment.py (`visit:1,conversion:2,spend:3`) |
| `CONDITION_PG_DSN`, `CONDITION_EVENTS_TABLE` | `postgresql://postgres:password@localhost:5432/flagsmith`, `experimentation_sdkexperimentationevent` |

### How bootstrap.py does each step (verified against `vendor/src/flagsmith/api`)

| Step | Call | Source |
|---|---|---|
| Admin user | `docker exec -i condition-flagsmith-1 python manage.py shell` with a script on **stdin** (password never in argv): `FFAdminUser.objects.create_superuser(..., sign_up_type="NO_INVITE")` or `set_password` if it already exists | `users/models.py` |
| Token | `POST /api/v1/auth/login/ {"email","password"}` → `{"key"}` | `custom_auth/urls.py` |
| Org | `POST /api/v1/organisations/ {"name":"condition"}` | |
| Org API key | `POST /api/v1/organisations/{id}/master-api-keys/ {"name","is_admin":true}` → `key` (shown only once; reused while it still authenticates) | `api_keys/serializers.py` |
| Project / env | `POST /api/v1/projects/ {"name","organisation"}`, `POST /api/v1/environments/ {"name","project"}` → `api_key` | |
| Server key | `POST /api/v1/environments/{key}/api-keys/ {"name":"condition-server"}` → `ser.…` | `environments/serializers.py::EnvironmentAPIKeySerializer` |
| Feature | `POST /api/v1/projects/{pid}/features/ {"name":"email_campaign","type":"MULTIVARIATE","initial_value":"none","default_enabled":true}` | |
| Variants | `POST /api/v1/projects/{pid}/features/{fid}/mv-options/ {"feature":fid,"type":"unicode","string_value":"mens","key":"mens","default_percentage_allocation":33.33}` (same for womens). **`key` can only be set here**, not in the nested feature-create options. Exposure `value` must be the variant **key**; control's key is the reserved `"control"` | `features/multivariate/serializers.py`, `experimentation/services.py::_expected_variant_shares` |
| Warehouse | `POST /api/v1/environments/{key}/warehouse-connections/ {"warehouse_type":"postgres","config":{"source":"flagsmith_database"}}` → 201, `status: "connected"`. One per environment (409 otherwise). Self-hosted only: refused on SaaS or a non-Postgres DB | `experimentation/warehouses/postgres.py::_validate_flagsmith_database_config`, `views.py::SDKExperimentationEventsView` (404 without it) |

### Verification outputs

```
$ flagsmith auth status
Instance            http://localhost:8000
Identity            Master API key
Organisations       condition (1)
Credential source   $FLAGSMITH_API_KEY_localhost_8000

$ flagsmith feature list
NAME             ID   TYPE           DEFAULT VALUE   DESCRIPTION
email_campaign   1    multivariate   none            Hillstrom replay: control=none (no email), variants mens/womens
1 feature

$ flagsmith environment document > run/env.json   # rc=0
keys: allow_client_traits api_key feature_states hide_disabled_flags hide_sensitive_data id identity_overrides name
      project updated_at use_identity_composite_key_for_hashing use_identity_overrides_in_local_eval
email_campaign env default: django_id=1, value "none", mv values {mens: 33.33, womens: 33.33} (option keys mens/womens)

$ flagsmith evaluate --identity u1 --trait womens=true --json      # BEFORE any experiment
{"flags": {"email_campaign": {"name": "email_campaign", "enabled": true, "value": "womens",
  "reason": "SPLIT; weight=33.33", "variant": "womens"}}}
# control evaluates as {"value": "none", "reason": "STATIC", "variant": "control"}
# after experiment create, the same command returns value "mens", variant "mens" (see the reshuffle below)
```

Test event → Postgres (header `X-Environment-Key: <client key>`; body = `{"events":[...]}`; timestamps are **int ms**):

```
$ curl -X POST localhost:8000/api/v1/events/ -H "X-Environment-Key: $FLAGSMITH_CLIENT_ENVIRONMENT_KEY" -H 'Content-Type: application/json' --data '{"events":[
   {"event":"$flag_exposure","feature_name":"email_campaign","identifier":"infra-test-u1","value":"womens","traits":{"womens":true},"timestamp":<now_ms>,"metadata":{"source":"infra-smoke"}},
   {"event":"visit","identifier":"infra-test-u1","timestamp":<now_ms+1000>},
   {"event":"visit","identifier":"infra-test-old","timestamp":1500000000000}]}'
{"accepted":2,"rejected":[{"index":2,"error":"timestamp: Timestamp must be after 2020-01-01."}]}   HTTP 202

$ docker exec flagsmith_postgres psql -U postgres -d flagsmith -c "select id,event,feature_name,identifier,value,traits,timestamp,sdk_language from experimentation_sdkexperimentationevent order by id"
 id |     event      |  feature_name  |  identifier   | value  |     traits      |         timestamp          | sdk_language
  1 | $flag_exposure | email_campaign | infra-test-u1 | womens | {"womens":true} | 2026-11-28 09:08:28.358+00 | unknown
  2 | visit          |                | infra-test-u1 |        |                 | 2026-11-28 09:08:29.358+00 | unknown

# from the host with psycopg (CONDITION_PG_DSN): select event, count(*) ... where environment_key=%s group by 1
[('$flag_exposure', 1), ('visit', 1)]
```

Table `experimentation_sdkexperimentationevent` columns: `id, environment_key, event, feature_name, timestamp (timestamptz), collected_at, identifier, value (text; JSON-encoded unless it is a string), traits (JSON text), metadata (JSON text), sdk_language, sdk_version`. Filter on `environment_key = <client key>`.

### Experiment: bodies that worked (`scripts/infra/experiment.py`, auth `Token <FLAGSMITH_ADMIN_TOKEN>`)

```
POST /api/v1/environments/{client_key}/experiment-metrics/
  {"name":"visit","aggregation":"occurrence","direction":"up","definition":{"version":1,"event":"visit"}}        -> id 1
  {"name":"conversion","aggregation":"occurrence","direction":"up","definition":{"version":1,"event":"conversion"}} -> id 2
  {"name":"spend","aggregation":"sum","direction":"up","definition":{"version":1,"event":"spend"}}             -> id 3
POST /api/v1/environments/{client_key}/experiments/
  {"feature":1,"name":"hillstrom-email","hypothesis":"...",
   "metrics":[{"metric":1,"expected_direction":"increase"},{"metric":2,"expected_direction":"increase"},{"metric":3,"expected_direction":"increase"}],
   "experiment_rollout":{"enabled":true,"rollout_percentage":100.0,
     "feature_state_value":{"type":"string","value":"none"},
     "multivariate_feature_state_values":[{"multivariate_feature_option":1,"percentage_allocation":33.33},
                                          {"multivariate_feature_option":2,"percentage_allocation":33.33}]}}
  -> 201 {"id":1,"status":"created","started_at":null}
POST /api/v1/environments/{client_key}/experiments/1/start/   -> 200 {"status":"running","started_at":"2026-11-28T09:09:44.121853Z"}
POST .../experiments/1/exposures/refresh/ , .../results/refresh/   -> 202 (400 before start; 429 within 5 min of the previous refresh)
GET  .../experiments/1/exposures/ , .../results/                    -> {"exposures":{"as_of","payload":{"excluded_identities",...}}} / {"results":{"payload":{"metrics":[{"variants":{"control":{"n","sum","sum_squares"},...},"inference":{...}}],"srm_p_value"}}}
```

Effect on feature states (from `experiment.py --status`, which reads `/api/v1/environment-document/` with the server key):

| Moment | Environment default (`django_id` 1) | Segment overrides |
|---|---|---|
| before | value `none`, mens 33.33 / womens 33.33 | none |
| after **create** (status `created`) | mens **0.0** / womens **0.0** (`_reset_default_allocations_to_control`) | **new system segment `experiment-1-rollout`** (rule `ALL: $.identity.key PERCENTAGE_SPLIT 100.0`), priority 0, **enabled**, value `none`, mens 33.33 / womens 33.33, **new hashing seed `django_id` 2** |
| after **start** | unchanged | unchanged (start only flips the override to enabled if it was created with `enabled:false`) |

**Live reshuffle, measured** (`--probe 300`: transient identities `probe-0..299` through `POST /api/v1/identities/`):
- before → after create: **193/300 identities changed value** (expected ≈ 2/3 for a re-hash into 3 arms). Counts before `{none:103, womens:97, mens:100}`, after `{none:103, mens:97, womens:100}`.
- after create → after start: **0/300** changed.
- So **creating** an experiment, not starting it, re-buckets everyone: the rollout override has its own `mv_hashing_seed` (this is F1, caused by Flagsmith itself), and it serves traffic while the status is still `created`. That matters for the demo and for F8: the docs speak of "start".
- CLI `evaluate --identity probe-N` matched the live probe for probe-0..4 after start (`control/none`, `mens`, `womens`, `womens`, `control/none`).

**Results pipeline smoke test (after start):** posted 300 `$flag_exposure` events (value = variant key from the probe) plus 48 `visit` events at `now`, then refreshed → `exposures.payload.new_identities = {control:103, mens:97, womens:100}`, `excluded_identities: 0`, `results` metric 1 `variants.control.n = 103`. **Only 6/48 visits counted**, because the visits were stamped up to ~1 s after the refresh's `as_of` (= `window_end`). A second refresh at 09:19 (after those timestamps had passed) counted **all 48** (visit sums control 9 / mens 20 / womens 19; `srm_p_value` still `null`, `excluded_identities` 0). Gotcha: **never stamp events after the moment you refresh**; refresh only after the last event's timestamp has passed. `srm_p_value: null` and `inference: null` are expected at this tiny n (floors: 50 identities / 5 conversions per variant).
- **F11, live:** `srm_p_value` is `null` even with n=300 (≥ `SRM_MIN_TOTAL_IDENTITIES`=100). Cause: SRM reads the *environment default* weights (`_expected_variant_shares`), which experiment create resets to mens 0 / womens 0, and `stats.srm_p_value` returns `None` when any expected share is ≤ 0. So for any experiment created via the rollout flow, **the SRM check is silently switched off**, not merely computed against the wrong split.

### Decision: experiment left RUNNING

Experiment id 1 (`hillstrom-email`) is **started** (`started_at = 2026-11-28T09:09:44Z`, also in `.env` as `FLAGSMITH_EXPERIMENT_STARTED_AT`). Replay needs it running first: exposures/metrics only count when `timestamp ≥ started_at` (`tasks.py`: window = `[started_at, ended_at or now)`) and within 10 days of posting, and **a metric event counts only if `timestamp ≥` that identity's first exposure**. Replay should:
1. read each identity's live variant **now** (after create; the pre-experiment assignment is gone), or simply post the logged Hillstrom arm as `value` (`control|mens|womens`),
2. stamp everything between `started_at` and *now* (e.g. spread over the past few hours, never in the future), exposure first, then outcome events (`visit`, `conversion`, `spend` with numeric `value`) a little later,
3. batch ≤ 2 MiB per POST (≈ 5k events), then `experiment.py --refresh` and wait for the task processor (a few seconds).

Smoke-test events were purged with `scripts/infra/purge_events.sh infra-` (identifiers `infra-test-*`, `infra-smoke-*`). The stored results payload still shows the smoke numbers until the next refresh. To start over completely: `scripts/infra/down.sh --wipe && scripts/infra/up.sh && uv run python scripts/infra/bootstrap.py && uv run python scripts/infra/experiment.py --create && uv run python scripts/infra/experiment.py --start` (about 1 min; a wiped DB gets the same ids, 1, but new keys).

### Gotchas

- **Host-scoped CLI credentials:** both `FLAGSMITH_API_KEY_localhost_8000` and `FLAGSMITH_ENVIRONMENT_KEY_localhost_8000` need the suffix; the unscoped forms are silently ignored for non-default hosts (`flagsmith-cli/internal/cmd/envcred.go`).
- `FLAGSMITH_ENVIRONMENT` must be the **client** key (a `ser.` key there is an error). `environment document` needs the **server** key, via `FLAGSMITH_ENVIRONMENT_KEY_localhost_8000`.
- `flagsmith evaluate --json --jq '<expr>'`: `--jq` already implies JSON. Don't shell-escape quotes inside the expression.
- The experiment endpoints use `ExperimentationPermission` (`user.is_environment_admin`); I used the admin **user token**, not the org API key, because the views cast `request.user` to `FFAdminUser` for audit logs. The org key was not tested on these endpoints.
- One non-completed experiment per feature/environment (409). `completed` is terminal; to "restart", complete it (`POST .../complete/ {"rollout_decision":"control"}`, which removes the rollout override) and create a new one.
- Self-hosted does not auto-create the warehouse connection (`ensure_flagsmith_warehouse_connection` is SaaS-only); without it, `POST /api/v1/events/` → 404 "This environment does not store events in Flagsmith."
- The compose file maps the API on `0.0.0.0:8000` (unchanged from upstream); Postgres and the task processor are bound to 127.0.0.1.

## Replay

_Written by the replay/ingest agent, 2026-11-28. All commands were run and all numbers below are real outputs. Files: `src/condition/{replay,ingest,flagsmith_api}.py`, `tests/test_ingest.py`._

### Commands

```bash
uv run python -m condition.replay                       # Hillstrom -> POST /api/v1/events/ (skips identifiers already exposed)
uv run python -m condition.replay --persist-identities 2000   # also persist 2000 identities + typed traits (PUT /api/v1/traits/bulk/, server key)
uv run python -m condition.replay --limit N | --purge | --prefix h | --span-minutes 30 | --dry-run
uv run python -m condition.replay --verify-only [--json]  # refresh exposures+results (sleeps out the 5-min throttle), compare with CSV
uv run python -m condition.ingest [--json] [--check-csv] [--out units.jsonl]   # units from Flagsmith's Postgres
uv run pytest tests/test_ingest.py                   # 10 unit tests + 1 live integration test (skipped if PG unreachable)
```
Both modules expose `main(argv)` for `condition replay` / `condition ingest`. Library entry point: `condition.ingest.load_units_from_flagsmith(environment_key=None, feature="email_campaign") -> (units, stats)`.

### What replay sends (real 2008 arms, replayed now)

- Identifier `h{rownum:05d}` (CSV row 1 = `h00001`). Arm = the logged Hillstrom arm: Mens E-Mail→`mens`, Womens E-Mail→`womens`, No E-Mail→`control` (the variant **key**).
- Per row: `$flag_exposure` (`feature_name=email_campaign`, `value=<arm>`, `traits={recency:int, history:float, mens/womens/newbie:bool, history_segment/zip_code/channel:str}`, metadata `{source: condition-replay, dataset: hillstrom-2008, row}`), then `visit` (+1 ms) if visit=1, `conversion` (+2 ms) if conversion=1, `spend` (+3 ms, `value=<float>`) if spend>0. These names match experiment 1's metric definitions (`visit`/`conversion` occurrence, `spend` sum over `value`; `float_or_zero` reads the stored text `"29.99"`).
- Timestamps: rows spread evenly over `[max(now−span, started_at+1s), now−5s]`, fixed when the script starts, so every event is after `started_at`, inside 10 days, and already in the past when the refresh runs.
- Batches capped at 1.8 MB: 74,550 events in 14 POSTs, all `accepted`, 0 rejected, **about 6 s**. Persisting 2,000 identities × 8 traits took **3.9 s** (traits come out typed correctly: `history` float 142.44, `recency` int 10, `mens` bool).
- Rerunning is a no-op: `0 identities to post (64000 already present)`.

### Flagsmith's own results (refresh as_of 2026-11-28T09:24:14Z, trimmed `--verify-only --json`)

```
excluded_identities: 0     srm_p_value: null   (F11: SRM is switched off for rollout experiments, see Infra)
visit       control n=21306 sum=2262 (0.1062)   mens n=21307 sum=3894 (0.1828)   womens n=21387 sum=3238 (0.1514)
conversion  control 122 (0.0057)                mens 267 (0.0125)                womens 189 (0.0088)
spend(sum)  control 13908.33                    mens 30311.69                    womens 23038.11
inference (visit):      mens lift 0.7214 [0.6384, 0.8044] ctw 1.0 | womens lift 0.4261 [0.3544, 0.4977] ctw 1.0
inference (conversion): mens 1.1884 [0.7215, 1.6553] ctw 1.0      | womens 0.5433 [0.1932, 0.8934] ctw 0.9988
inference (spend):      mens 1.1793 [0.5443, 1.8143] ctw 0.9999   | womens 0.6502 [0.1491, 1.1512] ctw 0.9945
```
These equal the CSV **exactly** (n, sums and spend totals to the cent).

### Ingest from Postgres (`python -m condition.ingest --check-csv`, 0.6 s)

`units=64000 identities=64000 quarantined=0 duplicate_exposure_events=0`; per arm identical to the Flagsmith results above; `csv_check: {matched_units: 64000, mismatches: {}, exact: true}` (arm, all 8 typed traits, visit, conversion and spend are compared unit by unit). Propensities come from the experiment's rollout config: mens 0.3333, womens 0.3333, control 0.3334 (rollout 100% × weight; control gets the remainder).

Ingest copies Flagsmith's logic (`results_query.py`): the window is `[started_at, ended_at or now)`, filtered **before** grouping; an identity is quarantined if it has more than one distinct `coalesce(value,'')`; `first_exposure = min(timestamp)`; metric events count only inside the window **and** at or after `first_exposure`; occurrence/count/sum/mean as in `_MetricSlot`. Traits come from the earliest exposure event. NULL identifiers are dropped and counted (Flagsmith would group them into one pseudo-identity).

### Gotchas

- **The refresh throttle is shared** by everyone hitting the experiment: my first `--refresh` got 429/429 because a refresh had run 4 minutes earlier. `refresh_and_wait` now reads `refresh_requested_at`, sleeps until +302 s, and retries. The task processor then finishes both recomputes in about 2 s for 64k identities.
- The experiment had been running for only 13 minutes, so the replay window was clipped to `started_at+1s … now−5s` (about 12 ms between rows). That's fine. Metric offsets of 1–3 ms keep each identity's events between its exposure and the next row's exposure.
- `srm_p_value` stays `null` even at n=64,000, which confirms the infra agent's F11 finding at full scale.
- The purge prefix `h` would also delete any other identifiers that start with `h` (`purge_events.sh` uses LIKE 'h%'). Use `--prefix` if other agents write `h…` identifiers.
- Persisted identities (`--persist-identities`) only feed the dashboard and Gate B population. Results and ingest don't need them; they read only the events table.

## Gate A

_Written by the Gate A agent, 2026-11-28. Files: `src/condition/{types,data,prereg,candidates,gate_a,report,compile}.py`, `tests/test_{gate_a,candidates,compile}.py`. Every number below comes from an actual run (`--seed 7`, 50% held out)._

### Commands

```bash
uv run python -m condition.gate_a --source csv|flagsmith --context global|womens_campaign --seed 7 [--json] [--no-certify] [--force]
#   -> run/<context>/{prereg.json, candidates.json, report.json, report.md}   (~14 s incl. engine certification)
uv run pytest tests        # 39 passed (~33 s). NOTE: bare `uv run pytest` also collects vendor/ and errors;
                           # pyproject needs [tool.pytest.ini_options] testpaths = ["tests"] (not my file)
```

### How it works

1. **Prereg** (`prereg.py`): the seeded split depends only on the sorted identifiers plus the seed, so the CSV and Flagsmith sources get the **same** split (test ids sha256 `1dd6cff0ca90…`). The declared context (arms, objective, cost per send, min effect) is written into `run/<context>/prereg.json` before any search. Contexts: `global` = mens/womens/control, objective `visit`, min effect 0.01. `womens_campaign` = womens/control, objective `visit - 0.02*sent`, min effect 0.005.
2. **Candidates** (`candidates.py`, train only): baselines (each arm served to everyone), the PLAN §2.1 hypotheses (`human`, labelled "formed on full data, not blind"), greedy decision lists (1–3 rules, ≤2 ANDed conditions each, bools `EQUAL "true"/"false"` only, integral cuts for int traits), and one overfit **fine-cell tree** (one rule per cell over history_segment × zip_code × channel × mens × womens × newbie, ≥30 train units; it has 237 cells).
3. **Freeze**: the sha256 of the candidate set is written into prereg.json (`candidates_sha256`, `candidates_frozen_at`). Only then does `PreReg.test_units()` release the test rows (`test_set_opened_at`). Once the test set has been opened, a different candidate set is refused (`PreregError`), including after a reload. `--force` overrides this and records it in `history`.
4. **Gate A** (`gate_a.py`): Hajek (self-normalised) IPS on the test set, with the known send cost subtracted exactly. Paired bootstrap: 2000 seeded resamples, the same for every policy. The candidate must beat **every** baseline (intersection-union: the binding baseline is the one with the largest p). One-sided p from the bootstrap SE, then **Holm** across all non-baseline candidates. Verdicts: PASS = Holm rejects. REFUSED if the CI upper bound < min effect, or if the result isn't significant despite enough power. NOT_ENOUGH_DATA when MDE = (z_{1-α_Holm}+z_{0.8})·SE_boot > min effect; the reason gives the n required. Secondary: spend gain with a bootstrap CI. The train ("in-sample") gain is shown next to the held-out gain.
5. **Matching** uses Flagsmith's engine: `flag_engine` `context_matches_condition` with traits mapped by `flagsmith.mappers`, once per distinct trait value. Only the DNF AND/OR is composed in condition. **Engine certification**: every candidate is compiled (`compile.py`), put into an environment document, and evaluated via `condition.harness` (official mappers + `get_evaluation_result`) for all 64,000 units. **All candidates in both contexts agree on 64,000/64,000**, including the 68-segment / 408-condition fine-cell tree and the float threshold rules.
6. **Compile** (`compile.py`): one segment per Rule: `rules=[{"type":"ANY","rules":[{"type":"ALL","conditions":[…]}…]}]` (API list, depth 2). `cli_rules_file(spec)` gives the single rule object that `flagsmith segment create --rules @file` expects (`rulesForWrite` wraps it; `checkRuleDepth`). It enforces ≤100 conditions, values ≤1000 chars and string-only values, refuses `IN` on bools and non-`true/false` bool values, refuses PERCENTAGE_SPLIT, and allows ≤500 segments. The override is `{feature, value=variant key (or variant_values[key], e.g. control→"none" for email_campaign), enabled, priority=rule index}`. The policy default is the **environment default**, not a segment: `compile_plan()` reports whether the default must change.

### Known numbers (full 64,000, asserted in tests; both sources)

all-Mens **0.1828** · all-Womens **0.1514** · womens→W else M **0.1776** · mens→M else W **0.1842** · (womens→W else M) − all-Mens **−0.0052 (95% CI −0.0106 to +0.0004)**. PLAN gives −0.0107..+0.0003, which is within ±0.001. The Flagsmith source gives the same values; its propensities are 0.3333/0.3333/0.3334 instead of exactly 1/3.

### Results (CSV and Flagsmith source give identical verdicts; gains agree to 1e-5)

**global** (visit; baseline all mens; Holm over 6). Recommendation: **don't segment, ship `all mens`**.

| Candidate | In-sample gain | Held-out gain (95% CI) | Verdict |
|---|---|---|---|
| all mens / all womens / all control | | test 0.1831 / 0.1490 / 0.1050 | BASELINE |
| womens buyers → womens, else mens (human) | −0.0057 | −0.0048 (−0.0132 to +0.0031) | REFUSED |
| mens buyers → mens, else womens (human) | +0.0013 | +0.0017 (−0.0055 to +0.0081) | REFUSED (upper < 0.01) |
| search, 1 rule (mens==false ∧ zip==Surburban → womens) | +0.0032 | +0.0006 (−0.0040 to +0.0049) | REFUSED |
| search, 2 rules | +0.0041 | +0.0011 (−0.0038 to +0.0057) | REFUSED |
| search, 3 rules | +0.0056 | +0.0011 (−0.0043 to +0.0061) | REFUSED |
| **fine-cell tree, 68 of 237 cells re-targeted** | **+0.0153** | **−0.0084 (−0.0144 to −0.0024)** | **REFUSED** |

**womens_campaign** (visit − 0.02·sent; baselines all womens 0.1290 and all control 0.1050; Holm over 5). Recommendation: **don't segment, ship `all womens`**.

| Candidate | In-sample | Held-out vs all womens (95% CI) | Verdict |
|---|---|---|---|
| **womens buyers → womens, else control** (human) | +0.0041 | **+0.0039 (−0.0017 to +0.0092), p=0.087**. vs all control: CI low > +0.02. Sends to 55% | **NOT_ENOUGH_DATA**: MDE 0.0090 > 0.005; needs n≈104,800 test units (~3.3×) |
| search, 1 rule (mens ∧ Rural → control) | +0.0029 | +0.0002 (−0.0027 to +0.0028) | REFUSED |
| search, 2 rules | +0.0066 | +0.0022 (−0.0030 to +0.0070) | NOT_ENOUGH_DATA |
| search, 3 rules | +0.0074 | +0.0023 (−0.0029 to +0.0073) | NOT_ENOUGH_DATA |
| fine-cell tree (80 cells) | +0.0138 | −0.0044 (−0.0098 to +0.0006) | REFUSED |

**This differs from the PLAN's expectation that `womens==true → womens else control` PASSES.** The effect is real in direction and is stable from in-sample to held-out (+0.0041 → +0.0039). At c = 0.02, though, it is worth only about 0.004 visits per customer over all-womens: it saves 0.45 × 0.02 = 0.009 in send cost and loses about 0.45 × 0.011 of lift. The SE of that paired difference on 32k test units is about 0.0028. Even on all 64k units (no held-out set, so not a valid test) it is +0.0040 (CI −0.0001 to +0.0079), one-sided p = 0.025 before multiplicity. PLAN §2.1's "beats all-Women's whenever a send costs more than ~0.011" is a point estimate, not a significant result. I did **not** change c, min effect, the split or the estimator after seeing this. Changing c now would be choosing the question after seeing the answer. If the demo wants a PASS, it needs a context pre-registered from a cost figure that is justified independently of the result. A larger c makes the saving dominate the noise.

### What SubQ's draft got wrong (fixed)
- Arm naming: control was `"none"`. Ingest/Flagsmith use `"control"`. Identifiers were `hillstrom-N`. Replay/ingest use `h00001`, so the CSV and Flagsmith split would have differed.
- Estimator: plain IPS (`Σwy/n`) gives 0.1825 / 0.1518, not the PLAN's 0.1828 / 0.1514. Those are Hajek/self-normalised values. Switched to Hajek with the bootstrap recomputing the ratio.
- Compared each candidate only with the **max-value baseline**. Now the candidate must beat every baseline (intersection-union).
- Bootstrap p resolution vs. Holm thresholds (B=1000 gives a 0.001 floor). Now uses the bootstrap-SE z p and a percentile CI.
- Power: used `min(per-arm matched n)` against a 2-arm formula, which ignores IPS/paired variance. Now MDE comes from the actual paired bootstrap SE.
- No candidate freeze or hash. Prereg refused any re-run (so the CLI could not re-run) yet allowed a new candidate set after the test was used. Now the hash is frozen, re-runs with the same set are idempotent, and a different set is refused.
- Matching called the engine's `MATCHERS_BY_OPERATOR` directly, skipping `context_matches_condition` and the SDK trait mapping (wrong for IN / IS_SET). Now it goes through the full condition path.
- compile: the CLI's `--rules @file` takes a **single** rule object, not the API list. Added `cli_rules_file`. Now refuses IN on bools, non-string values, PERCENTAGE_SPLIT, and >500 segments. test_compile used 200 synthetic traits and a hand-rolled policy oracle. Now it covers all 64,000 Hillstrom records via `condition.harness`, plus an engine-independent truth check.
- Its womens test at c=0.02 already hedged ("refusal would be honest"); with the corrected stats the honest verdict is NOT_ENOUGH_DATA.

## Gate B

_Written by the Gate B agent, 2026-11-28. Every number below comes from a real run against the local Flagsmith 2.295.2. Files: `src/condition/{harness,gate_b,lint}.py`, `tests/test_{harness,gate_b,lint}.py` (52 tests, including 1 live parity test), `scripts/findings/live_{common,parity,f1,f1_excluded}.py`. JSON outputs: `run/live_f1.json`, `run/live_f1_excluded.json`._

### Commands

```bash
uv run python scripts/findings/live_parity.py [--n 2000] [--feature email_campaign] [--json]   # offline vs `flagsmith evaluate --identity`
uv run python scripts/findings/live_f1.py [--keep]           # F1 + F7 on a throwaway feature, then cleanup (~25 s)
uv run python scripts/findings/live_f1_excluded.py [--keep]  # F12 + F1 + Flagsmith's excluded_identities, throwaway experiment (~35 s)
uv run pytest tests/test_harness.py tests/test_gate_b.py tests/test_lint.py   # CONDITION_LIVE=0 skips the live test
```
Library: `harness.Evaluator(doc).evaluate(id, traits)`, `harness.load_persisted_population()` (identities + typed traits from Postgres; the document carries no identities), `gate_b.check_change(before, after, pop, running)`, `lint.lint_rules(rules, trait_types)`, `lint.lint_document(doc)`.

### Live results

| Check | Result |
|---|---|
| **Parity**: offline harness vs `flagsmith evaluate email_campaign --identity hNNNNN --trait …` | **2000/2000** identical value, variant, enabled **and** reason (control 711 / mens 628 / womens 661). 0.02 s offline vs 7 s live (8 threads) |
| **F1 live** (`live_f1.py`, throwaway `condition_f1_demo`, A/B 50/50, segment `womens == true` = 1,122 of 2,000 identities, override with identical explicit A 50 / B 50) | 3 runs: predicted **594 / 540 / 548** re-bucketed = live observed **594 / 540 / 548**, **same identity set** every time (48–53 %). Count varies by run because every run creates new feature states, so new seeds |
| **F1 → Flagsmith's own number** (`live_f1_excluded.py`, throwaway experiment, every identity exposed before and after the change) | 5 runs: gate_b predicted **577 / 553 / 563** (+ 2 more on 2026-11-28 during the dashboard session: **567 / 551**) = live flips = Flagsmith `excluded_identities` **577 / 553 / 563 / 567 / 551** (run/live_f1_history.jsonl); e.g. `new_identities {A: 692, B: 755}` = 2000 − 553. Loop closed |
| **F12 live** (experiment *create* re-buckets before start) | Infra's 300-identity probe: predicted **193** = observed **193** (offline matched the live probe 300/300 before and after). Throwaway experiments: **987, 1026, 1000, 1014, 1023, 999, 1002, 974** of 2,000 predicted = observed (≈ 50 %, as expected for 2 arms). On the persisted 2,000 with email_campaign's 3 arms: 1,346 (67 %) |
| **F7 live** | Reproduced **only through the classic v1 API** (dashboard path: `POST /features/feature-segments/` + `POST /features/featurestates/`): override has 0 mv values, gate_b predicted 433 identities split-stopped, live gives all 433 `control`. **The CLI (`PATCH /api/__future__/…`) is immune**: it copies the default's variants into a new override (`features/future/services.py:223`) |

Experiment 1 was never touched: still `running`, `excluded_identities: 0`, 64,000 email_campaign events, parity 2000/2000 after all runs.

### Semantics verified in the code (and where SubQ's draft was wrong)

- Variant hash = `[feature-context key, identity key]`. The key is the document's `django_id`, which Core sets to `mv_hashing_seed` (`api/util/mappers/engine.py:160`), the same key the server uses (`api/evaluation/mappers.py:334`). Variant order: SDK priority = mv value `id`; Core = index sorted by `id`. Same order.
- Identity key: the engine fills `f"{env key}_{identifier}"` when none is set (`get_enriched_context`) = Core `composite_key`. When `use_identity_composite_key_for_hashing` is off, Core hashes the identity's **DB id** for persisted identities, which the document can't provide (pass `key=` per unit).
- **Draft bug: F1 detection compared `variant` only.** CLI-created options have `key: null`, so the engine reports `variant: None` for A and B alike. A and B are now told apart by (variant, value). The draft would have reported 0 here.
- **Draft bug: F1 gated on "weights unchanged for the whole feature"** (set of allocation tuples across all feature states), so any reweighting anywhere hid every re-bucket. Now classified per identity: same (variant, weight) list but a different serving seed → F1. Cause names the move, e.g. `553 moved from segment 'experiment-7-rollout' (seed 28) to segment 'condition-f1x-womens' (seed 29)`. `harness` now returns `served_by[feature] = {key, source, variants}` (precedence replicated from `evaluate_segments/_wins_over`).
- **My own bug, caught live:** Core stamps `metadata.experiment` on **every** override of an experiment's feature (`in_experiment: false`); only the rollout override has `in_experiment: true`. Treating "has experiment metadata" as F12 hid the user's F1 (gate_b said 0, Flagsmith said 577). Fixed. Also, `metadata.experiment` appears only **after start**, so running-experiment auto-detection reads both documents.
- Draft harness used `inspect.signature` to guess mapper arguments and set the identity key with a hand-rolled composite. Replaced by the SDK's own `LocalEvaluation` sequence.
- F10 confirmed: cohort conditions use property `flagsmith_cohort_<id>` (`cohorts/constants.py`); remote evaluation merges `system_traits` (`evaluation/mappers.py`), and the SDK document excludes them (`util/mappers/sdk.py::SDK_DOCUMENT_EXCLUDE`).
- Limits: depth 2 (`SEGMENT_RULES_MAX_DEPTH`), 100 conditions counted over top rules + one nested level, values ≤ `SEGMENT_CONDITION_VALUE_LIMIT` 1000.

### Lint (each trap executed against flag_engine in `tests/test_lint.py`)

F3 (`IN "0012345"`, `REGEX "^00"`, `CONTAINS` on numeric-looking strings; `EQUAL` still works), F4 (Python list repr; raw JSON list → warn, CSV fix), F5 (IN on bool **and on float**: only `int` is stringified), F6, MODULO format, CONTAINS/NOT_CONTAINS on int/float/bool (**NOT_CONTAINS is False, not True**), F2 (unanchored REGEX), F10, LIMIT. **New traps found while verifying** (not in PLAN): `IN "US, CA"` never matches `CA` (split on "," without strip) → `IN_WHITESPACE`; a bool trait casts any condition value other than `"False"/"false"` to True, so `EQUAL "FALSE"` / `"0"` / `"no"` match **True** → `BOOL_EQUAL`. Every finding carries a `fix`.

### Gotchas for other agents

- **CLI `--rules` takes ONE rule object** (`{"type":"ALL","rules":[…]}`); a list fails with `cannot unmarshal array into Go value of type api.SegmentRule`. INTERFACES.md shows the list (API) form.
- `flag update --weight` needs the variant **key or id**; CLI-created variants have no key, so use ids from `feature create --json`. Experiments need keyed options: create them via `POST /projects/{pid}/features/{fid}/mv-options/ {"key": …}`.
- New overrides are appended **below** existing ones (ordered model). The CLI refuses to move a user override above an experiment's rollout override (`flag reorder` → 409 `system_segment_modification`; `flag update --priority 0` → "Duplicate priority: 0"). **But the dashboard's v1 `POST /features/feature-segments/update-priorities/` has no system-segment check** (`FeatureSegmentChangePrioritiesListSerializer`), so a dashboard user can put an override ahead of a running experiment's rollout. That is how F1 hits running experiments in practice. Through the CLI alone, a 100 % rollout shadows any new override (no flips).
- Completing an experiment removes its rollout override but **leaves the system segment `experiment-N-rollout`**, which still matches everyone and stays in every identity's `segments` list. The Admin API won't delete it (404). `live_f1_excluded.py` soft-deletes its own via the ORM (`docker exec … manage.py shell`); experiments 2–8 (completed, throwaway features deleted) are cleaned.
- `flagsmith` CLI prints its ✓ lines on **stderr**.
- Live reason strings match offline exactly (`SPLIT; weight=33.33`, `TARGETING_MATCH; segment=…`).

### Findings status

Reproduced live: **F1, F7 (v1 API path only), F11 (infra), F12**. Offline engine-verified: F2, F3, F4, F5, F6. Code-verified only: F8 (gate_b flags it as `info` when the default weights drop to 0), F9, F10. **Not reproduced**: F7 via the CLI (fixed by the `__future__` endpoint), and F1 against a running experiment via the CLI alone (the system rollout override shadows it; it needs the dashboard/v1 reorder).

## Integration

_Written by the integration agent, 2026-11-28. Files: `src/condition/{approve,apply,verify,cli}.py`, `skills/condition/{SKILL.md,references/flagsmith-traps.md}`, `tests/test_{apply,cli}.py`, `scripts/demo/{full_demo.sh,measure_tokens.py,fixture_policy.json}`, `docs/TOKENS.md`. Everything below was run against the live instance._

### Commands

```bash
uv run condition --help        # run gate-b lint replay ingest approve apply rollback verify findings (all take --json)
uv run condition run --source flagsmith --context global --seed 7 --json          # = python -m condition.gate_a
uv run condition gate-b --report run/global [--feature email_campaign_policy] [--json]   # compile + simulate + Gate B -> run/plan.json; exit 2 = BLOCKED
uv run condition gate-b --report run/womens_campaign --candidate "<name>" --override-verdict NOT_ENOUGH_DATA --reason "..."   # non-PASS: explicit, recorded, red at approval
uv run condition gate-b --policy scripts/demo/fixture_policy.json                  # any Policy file (marked "not Gate A vetted")
uv run condition gate-b --before a.json --after b.json --population units          # raw two-document mode
uv run condition approve [--yes] [--allow-rebucket]       # renders plan + Gate B, [y/N], seals run/approved_plan.json
uv run condition apply [--dry-run] [--plan-hash <prefix>] # flagsmith CLI only; log run/apply_log.jsonl; record run/applied.json
uv run condition verify [--live-sample 50]                # re-pull + re-audit + offline parity (all units) + live evaluate parity
uv run condition rollback [--dry-run]                     # removes exactly what applied.json says was created
uv run condition lint <rules.json> | --plan run/plan.json ; uv run condition findings [--live]
scripts/demo/full_demo.sh                              # whole PLAN §6 story, unattended, ~56 s, exit 0
uv run python scripts/demo/measure_tokens.py           # -> docs/TOKENS.md
```
Population (`--population`): `units` (default; traits of all 64,000 exposed identities from the events table via `ingest`), `persisted` (the 2,000 identities in Flagsmith), or a JSON file.

### Design

- **Deployable artifact = Gate A's recommended action.** A PASS policy -> one segment per rule + fixed-value overrides; a baseline ("don't segment, ship X") -> no segments, the target feature's default = X. Any other candidate needs `--override-verdict <its actual verdict> --reason`, which is stored in `provenance.override` of the plan and approved plan, and printed in red by `approve`.
- **Deploy target defaults to a NEW feature `email_campaign_policy`** (STANDARD, string value). It is created by apply via `flagsmith feature create --value <default> --enabled`. Fixed-value overrides mean no variant hashing, and `email_campaign` (experiment 1) is never touched. If the feature already exists, a baseline plan changes its default (`flag update <f> --value X --type string`); rollback restores the old value.
- **Gate B input:** `doc_before` = live `flagsmith environment document`; `doc_after` = `approve.simulate()` (adds the feature state if new, `compile.to_environment_document` for segments, new overrides at priority 0..n-1 with existing ones shifted behind; `--keep-split` copies the serving split into the overrides = the "fix F7" option). Running-experiment features come from `GET /api/v1/environments/<key>/experiments/` (anything not `completed`, since `created` already serves).
- **Sealing:** `plan_hash` = sha256 over feature, create_feature, environment_default, set_default, specs, policy, keep_split, gate_b. Both approve and apply recompute it.
- **Refusals** (all tested): approve: blocking Gate B (unless `--allow-rebucket`), non-completed experiment on the target, no TTY without `--yes`, edited plan. apply: no approved plan, hash mismatch, `--plan-hash` mismatch, blocking Gate B unless `--allow-rebucket` at approve AND apply, non-completed experiment on the target (checked via the API at apply time), another plan still applied.
- **Writes:** `feature create`, `segment create|update --rules @run/rules/<seg>.json` (ONE rule object = `compile.cli_rules_file`), `flag update <f> --segment <s> --value V --type string --enable --priority N --yes --no-input`. Rollback: `flag delete --segment`, `segment delete`, `flag update --value <old>`, `feature delete`, newest first, all with `--yes --no-input`. `applied.json` is written even after a partial failure, so rollback can undo half an apply.

### Live E2E results

| Run | Result |
|---|---|
| Global recommendation `all mens` -> `email_campaign_policy` (new) | gate-b not blocking (FLIP warn 64,000 = everyone gets the new flag); apply = 1 CLI write (`feature create … --value mens`); **verify: offline 64,000/64,000 agree, re-audit not blocking, flips predicted 64,000 = actual 64,000, live `evaluate` 50/50 agree** (reason `STATIC`); rollback -> feature gone; `email_campaign` for h00042 still `womens` |
| Fixture segment policy `womens==true -> womens, else control` -> new feature (live write, done during development) | 3 CLI writes; **verify 64,000/64,000 agree (control 28,818 / womens 35,182), live 50/50 (25 `TARGETING_MATCH; segment=…`, 25 `DEFAULT`), re-audit flips 64,000 = predicted**; rollback removed override, segment, feature |
| Baseline on an EXISTING feature (pre-created with default `control`) | plan `set_default control->mens`; apply = `flag update --value mens`; verify 64,000/64,000, live 10/10; rollback restored `control` |
| Unsafe: womens candidate as a fixed override on `email_campaign` | **BLOCKED**: FLIP block 35,182 (variant changes inside running experiment 1) + F7 35,182 (split stops) |
| Unsafe "fix F7": same with the 33/33 split kept | **BLOCKED**: **F1 re-bucketed 23,321** of 35,182 matched (≈2/3). The count depends on the simulated seed (23,542 in a run where other agents' features had shifted the document ids) |
| `approve` on the blocked plan with `--yes` | refused, exit 1; `apply` refused (no approved plan), exit 1 |
| Womens candidate (NOT_ENOUGH_DATA) without override | gate-b refuses to plan it, exit 1; with `--override-verdict` -> approve shows the red banner -> `apply --dry-run` prints the 3 commands, writes nothing |

### What SubQ's draft (research/q/apply.answer.md) got wrong

- `segment create --rules @file` was given `spec["rules"]` (the API **list**). The CLI wants ONE rule object (`rulesForWrite` unmarshals a single `SegmentRule`).
- `flag update` without `--type string`: `inferFeatureValue` sends "true"/"123" as boolean/integer. It also assumed `--json` on `environment document`; that works, but plain output is JSON already.
- It had no plan builder: there was no doc_after simulation, no Gate B call, no new-feature path, and no baseline (default-only) plans. Rollback deleted every override on the plan's segments even if they existed before; it now undoes only what `applied.json` recorded.
- `served_variant` treated a fixed value as a "variant". Verify now compares value/enabled/reason with the engine and the policy's assignment with `gate_a.UnitIndex` (the matcher Gate A used).
- The experiment check filtered on `feature.name` only from the admin token. It now also falls back to the org API key; the endpoint accepts `Api-Key` (HTTP 200 checked).
- SKILL.md had a typo command (`segsmith`), no jq projections, and the wrong `run` flags.

### Gotchas

- Gate B reports `womens→womens` as a flip when a split variant becomes a fixed value of the same string (variant `womens` -> `None`). That is technically a change, but it inflates the FLIP count for the naive unsafe plan (Gate B's code, not changed).
- The FLIP message for a brand-new feature shows empty transitions `()` (before = no flag). Cosmetic, in gate_b.
- `condition run` re-uses `run/<context>/prereg.json` (idempotent with the same candidates); `--force` is recorded.
