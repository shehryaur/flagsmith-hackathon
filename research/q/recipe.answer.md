# Condition runbook: bootstrapping a local Flagsmith without a browser

Stack assumed: the repo's `docker-compose.yml` (`flagsmith` image `docker.flagsmith.com/flagsmith/flagsmith:latest`, Postgres 15.5-alpine, `flagsmith-task-processor`, `EXPERIMENTATION_ENABLED: 'true'` via the `x-flagsmith-env` anchor). `API=http://localhost:8000`.

Convention: `ADMIN=Authorization: Token <t>`, `MASTER=Authorization: Api-Key <k>`, `ENVKEY=X-Environment-Key: <env key>`.

## 1. First admin user, then a usable credential

Preferred (no shell, works on a fresh DB): `POST $API/api/v1/auth/users/` with

```json
{"email": "admin@example.com", "password": "Str0ngp4ssw0rd!", "re_password": "Str0ngp4ssw0rd!",
 "first_name": "Admin", "last_name": "User", "superuser": true}
```

CERTAIN that this route and these fields exist: `api/custom_auth/serializers.py::CustomUserCreateSerializer` (adds `superuser` only when `not is_saas()`, and only accepts it while no user exists), `api/custom_auth/urls.py` (`djoser.urls`). SUSPECTED that `superuser: true` actually leaves `is_staff/is_superuser` set: the property setter runs inside `UserManager._create_user`, which then `setdefault`s both flags to `False` (`api/users/models.py`, `api/users/services.py::create_superuser`). It does not matter for anything below: API access comes from organisation-admin membership and Master API keys, not `is_staff`.

Alternatives (CERTAIN): `docker compose exec flagsmith flagsmith createsuperuser` (interactive), or set `ALLOW_ADMIN_INITIATION_VIA_CLI: 'true'` and run `flagsmith bootstrap` after migrations (creates `ADMIN_EMAIL`'s superuser, org and project, prints a password-reset URL; `api/core/management/commands/bootstrap.py`, `api/users/management/commands/createinitialadminuser.py`). Non-interactive `createsuperuser --noinput` with `DJANGO_SUPERUSER_*` is SUSPECTED only, because `FFAdminUser.REQUIRED_FIELDS = ["first_name","last_name","sign_up_type"]` (`api/users/models.py`).

Tokens:
- Session token: `POST $API/api/v1/auth/login/` `{"email","password"}` → `{"key": "..."}` (CERTAIN: `api/custom_auth/views.py::CustomAuthTokenLoginOrRequestMFACode`, `api/custom_auth/serializers.py::CustomTokenSerializer`). If `COOKIE_AUTH_ENABLED` is set you get `204` + a JWT cookie instead (not set in this compose file).
- Organisation Master API key (what the CLI wants): `POST $API/api/v1/organisations/<org_id>/master-api-keys/` `ADMIN`, body `{"name": "condition", "is_admin": true}` → response contains `key` once (`api/api_keys/views.py`, `api/api_keys/serializers.py`).
- For the CLI, export `FLAGSMITH_API_URL=http://localhost:8000` and `FLAGSMITH_API_KEY_localhost_8000=<key>`: the unscoped `FLAGSMITH_API_KEY` is only trusted for the default host (`flagsmith-cli/internal/cmd/envcred.go`).

## 2. Organisation, project, environment and keys

```bash
ADMIN="Authorization: Token <t>"
curl -s -X POST $API/api/v1/organisations/ -H "$ADMIN" -H 'Content-Type: application/json' -d '{"name":"Condition"}'
curl -s -X POST $API/api/v1/projects/      -H "$ADMIN" -H 'Content-Type: application/json' -d '{"name":"hillstrom","organisation":1}'
curl -s -X POST $API/api/v1/environments/  -H "$ADMIN" -H 'Content-Type: application/json' -d '{"name":"Development","project":1}'
curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/api-keys/ -H "$ADMIN" -H 'Content-Type: application/json' -d '{"name":"condition-server"}'
```

CERTAIN: the creator is made organisation ADMIN (`api/organisations/views.py::create` → `add_organisation`), routes in `api/organisations/urls.py` / `api/environments/urls.py`. The environment response's `api_key` is the client-side key; a server-side key is minted by `EnvironmentAPIKeyViewSet` and starts with `ser.` (`api/environments/views.py`, `api/environments/api_keys.py`).

## 3. Multivariate feature `email_campaign`

```bash
curl -s -X POST $API/api/v1/projects/1/features/ -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"email_campaign","initial_value":"none","default_enabled":true}'
# variants (keys can only be set here, not on feature create)
curl -s -X POST $API/api/v1/projects/1/features/<FID>/mv-options/ -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"feature":<FID>,"type":"unicode","string_value":"mens","key":"mens","default_percentage_allocation":33}'
curl -s -X POST $API/api/v1/projects/1/features/<FID>/mv-options/ -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"feature":<FID>,"type":"unicode","string_value":"womens","key":"womens","default_percentage_allocation":33}'
```

CERTAIN: `api/features/views.py::FeatureViewSet`, `api/features/multivariate/views.py`, `api/features/multivariate/serializers.py` (`feature` is read from the body in `validate()`; `key` is read-only on the nested feature-create serializer). The feature flips to `MULTIVARIATE` via the `AFTER_CREATE` hook (`api/features/multivariate/models.py`). Per-environment weights live on the environment default feature state (`multivariate_feature_state_values`) and can be set with the update-flag endpoint (step 10's `PATCH` with `environment_default.variants`). CLI: `flagsmith feature variant add email_campaign --value mens --weight 33 --key mens`.

## 4. Warehouse connection so `POST /api/v1/events/` is accepted

```bash
curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/warehouse-connections/ -H "$ADMIN" \
  -H 'Content-Type: application/json' \
  -d '{"warehouse_type":"postgres","config":{"source":"flagsmith_database"},"name":"Flagsmith database"}'
curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/warehouse-connections/<ID>/test-warehouse-connection/ -H "$ADMIN"
```

CERTAIN: route `api/environments/urls.py` → `api/experimentation/urls.py`; body shape from `api/experimentation/warehouses/constants.py::FLAGSMITH_DATABASE_SOURCE` and `api/experimentation/warehouses/postgres.py::is_flagsmith_database_config`; `EXPERIMENTATION_ENABLED` gates it (`api/experimentation/permissions.py`). Credentials must be omitted for this config (`api/experimentation/warehouse_validation.py`). On create the postgres warehouse verifies itself (`verify` → `SELECT 1 FROM <events table>`), so the response's `status` should already be `connected`; the test endpoint re-verifies (`api/experimentation/views.py::test_warehouse_connection`). A second connection returns `409`. If the events endpoint answers `404 "This environment does not store events in Flagsmith."`, this connection is missing (`api/experimentation/views.py::SDKExperimentationEventsView.post`).

## 5. Metrics, experiment, start

```bash
curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/experiment-metrics/ -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"Visit","aggregation":"occurrence","direction":"up","definition":{"version":1,"event":"visit"}}'
# repeat for conversion (occurrence) and spend (aggregation "sum")

curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/experiments/ -H "$ADMIN" -H 'Content-Type: application/json' -d '{
 "feature": <FID>, "name": "Hillstrom email", "hypothesis": "womens buyers convert more on the womens email",
 "metrics": [{"metric": <MID_VISIT>, "expected_direction": "increase"}],
 "experiment_rollout": {"enabled": true, "rollout_percentage": 100,
  "feature_state_value": {"type": "string", "value": "none"},
  "multivariate_feature_state_values": [
   {"multivariate_feature_option": <MENS_ID>, "percentage_allocation": 33.3},
   {"multivariate_feature_option": <WOMENS_ID>, "percentage_allocation": 33.3}]}}'

curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/experiments/<EID>/start/ -H "$ADMIN"
```

CERTAIN: `api/experimentation/views.py`, `serializers.py`, `metric_definitions.py` (definition v1 needs a non-empty `event`), `services.py::apply_experiment_rollout`. **What creating/starting does:** creating the experiment creates a system segment `experiment-<id>-rollout` (`managed_by=experiment`) with a first rule `$.identity.key PERCENTAGE_SPLIT <rollout_percentage>` plus the audience rules, writes a segment override on the flag (value `none`, your variant weights), and on the first rollout calls `_reset_default_allocations_to_control`, which sets every variant weight to **0** on the environment default so identities outside the rollout get control. `start` sets `started_at` and flips that override to enabled (`enable_experiment_rollout`), after removing superseded experiments' rollouts. Status transitions are created→running→paused/completed (`VALID_STATUS_TRANSITIONS`). `1/3` split: control is the feature's own value, so 33.3+33.3 weights leave ~33.4% control. One active experiment per feature/environment (`409`).

## 6. 64,000 identities

Key insight: exposures and metrics are attributed **from the events table by identifier**, not from identity rows (`api/experimentation/results_query.py`), so Gate A needs no identities at all. Create them only for the dashboard/Gate B demo.

| Option | Verdict |
|---|---|
| `POST /api/v1/identities/` per identity (SDK) | Works (`api/environments/identities/views.py::SDKIdentities`), no throttle (`throttle_classes = []`). Slow: 64k round trips. |
| `POST /api/v1/environments/<key>/identities/` (Admin) | Same cost, needs MANAGE_IDENTITIES. |
| `PUT /api/v1/traits/bulk/` | Best API option: one request carries many traits and `Identity.objects.get_or_create`s each identity (`api/environments/identities/traits/views.py::SDKTraits.bulk_create`, `SDKBulkCreateUpdateTraitSerializer`). Batch ~1–2k items/request; `trait_value: null` deletes. |
| Direct SQL | Fastest and correct for Core: `COPY environments_identity (identifier, created_date, environment_id)` and `environments_trait (identity_id, trait_key, value_type, string_value/integer_value/boolean_value/float_value, created_date)` (`api/environments/identities/models.py`, `.../traits/models.py`; table names are hard-coded). Fix the id sequences afterwards. |

No `/api/v1/bulk-identities/` route exists in the OSS URL config in context (SUSPECTED: it is an edge-only feature). Throttles: `DEFAULT_THROTTLE_CLASSES` is empty and `USER_THROTTLE_RATE` defaults to `None` (`api/app/settings/common.py`), so nothing throttles you locally.

## 7. Exposure + metric events

```bash
curl -s -X POST $API/api/v1/events/ -H "X-Environment-Key: <CLIENT_KEY>" -H 'Content-Type: application/json' \
 -d '{"events":[
  {"event":"$flag_exposure","feature_name":"email_campaign","identifier":"cust_1",
   "value":"womens","timestamp":1732800000000,"traits":{"history":12,"womens":1}},
  {"event":"visit","identifier":"cust_1","timestamp":1732800100000}]}'
```

CERTAIN: route `api/api/urls/v1.py` (`^events/?$`), limits and validation `api/experimentation/sdk_events.py` + `constants.py`: batch ≤ **2 MiB** (checked on Content-Length → `413`), `event` non-blank, `$`-prefixed names reserved except `$flag_exposure`, `feature_name` required for exposures, `timestamp` is an **int of ms**, must be > 2020-01-01, ≤ now+24h and ≥ now−10 days. Response `202 {"accepted": N, "rejected": [{"index","error"}]}` (`400` if none accepted). Auth header is `X-Environment-Key`. **Relative to `started_at`:** the exposure window is `[experiment.started_at, now or ended_at)`, so events stamped before start are silently ignored in results (`api/experimentation/tasks.py`, `services.py::compute_exposures_summary`). Recommend 2–5k events per request.

## 8. Refresh and read results

```bash
curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/experiments/<EID>/exposures/refresh/ -H "$ADMIN"
curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/experiments/<EID>/results/refresh/   -H "$ADMIN"
curl -s $API/api/v1/environments/<CLIENT_KEY>/experiments/<EID>/results/ -H "$ADMIN"
```

CERTAIN: `api/experimentation/views.py` (`refresh_exposures`, `refresh_results`, `exposures`, `results`); refresh returns `202`, refuses before start (`400`) and after completion (`is_final`, `400`), and re-requests within **5 minutes** raise `Throttled` (429). Reads return `{"results": {"as_of","last_error_at","refresh_requested_at","payload","is_final"}}`; `payload` is `ResultsSummary` (`api/experimentation/dataclasses.py`): `srm_p_value`, `exposures_timeseries`, and per metric `{metric_id, variants: {key: {n, sum, sum_squares}}, inference: {variant: {lift, ci_low, ci_high, chance_to_win}}, conversions_timeseries}`. Excluded/quarantined identities appear in the exposures payload as `excluded_identities` (`ExposuresSummary`).

## 9. Postgres layout for `condition ingest`

Postgres is **not published** in `docker-compose.yml` (I read the file: only `flagsmith` 8000 and the task processor 8001 have `ports:`), so `postgresql://postgres:password@localhost:5432/flagsmith` only works from inside the network. Add `ports: ["5432:5432"]` to the `postgres` service, or run ingest via `docker compose exec -T postgres psql`.

- Events: `experimentation_sdkexperimentationevent` (Django default name; no `db_table`) with `id, environment_key, event, feature_name, timestamp, collected_at, identifier, value, traits, metadata, sdk_language, sdk_version` (`api/experimentation/models.py`).
- Identities/traits: `environments_identity (id, identifier, created_date, environment_id, system_traits)` and `environments_trait (id, identity_id, trait_key, value_type, boolean_value, integer_value, string_value, float_value, created_date, updated_at)`.
- Note the separate `flagsmith_exp.events` schema is only for a customer-supplied Postgres warehouse, not this path.

## 10. Segment + override (apply fallback)

```bash
curl -s -X POST $API/api/v1/projects/1/segments/ -H "$ADMIN" -H 'Content-Type: application/json' \
 -d '{"name":"womens-buyers","project":1,"rules":[{"type":"ALL","rules":[{"type":"ANY","conditions":[{"property":"womens","operator":"EQUAL","value":"1"}]}]}]}'
curl -s -X POST $API/api/v1/features/feature-segments/ -H "$ADMIN" -H 'Content-Type: application/json' \
 -d '{"feature":<FID>,"segment":<SID>,"environment":1}'
curl -s -X POST $API/api/v1/environments/<CLIENT_KEY>/featurestates/ -H "$ADMIN" -H 'Content-Type: application/json' \
 -d '{"feature":<FID>,"feature_segment":<FSID>,"enabled":true,"feature_state_value":"womens"}'
curl -s -X POST $API/api/v1/features/feature-segments/update-priorities/ -H "$ADMIN" -H 'Content-Type: application/json' \
 -d '[{"id":<FSID>,"priority":0}]'
```

CERTAIN: `api/segments/views.py`/`serializers.py` (depth ≤ 2, `project` in body), `api/features/feature_segments/views.py`/`serializers.py`, `api/features/views.py::BaseFeatureStateViewSet.create`. One-call alternative: `POST /api/v1/environments/<key>/features/<FID>/create-segment-override/` with `{"feature_segment":{"segment":<SID>,"priority":0},"enabled":true,"feature_state_value":"womens"}` (`api/features/views.py::create_segment_override`). CLI: `flagsmith segment create womens-buyers --rules @rules.json`; `flagsmith flag update email_campaign --segment <id|name> --value womens --priority 0 --yes`; `flagsmith flag reorder ... --yes`; `flagsmith flag delete ... --segment <id> --yes` (`flagsmith-cli/internal/cmd/flag_update.go`, `flag_reorder.go`). These CLI writes go through update-flag, so they are refused on change-request-gated environments (`ErrWorkflowGated`) and refuse *system* segment overrides.

## 11. Platform gotchas

- **arm64:** the published images are multi-arch (`amd64`, `linux/arm64`, `linux/arm/v7`; `docs/docs/deployment-self-hosting/hosting-guides/docker.md`), and `postgres:15.5-alpine` is too. Only `docker-compose.pgpool.yml` hard-codes `platform: linux/arm64`, which fails on an amd64 host.
- **Memory:** ≥ 4 GB to Docker for the experimentation stack (ingestion runs in the API here, but the task processor plus Postgres are heavy).
- **Task processor is required:** the compose file sets `TASK_RUN_METHOD: TASK_PROCESSOR`, so exposure/results computation, document rebuilds, audit logs and webhooks are queued tasks (`api/experimentation/tasks.py` `@register_task_handler`). Without the `flagsmith-task-processor` service they never run and refreshes stay empty. Alternatively set `TASK_RUN_METHOD: SEPARATE_THREAD` on the API.
- From 2.288.0 images use OCI media types; old registries/pull-through mirrors may fail to pull (`docker.md`).
- Wait for `migrate-db` to exit 0 before creating users.

## bootstrap.py outline

```python
API = "http://localhost:8000"; H = {"Content-Type": "application/json"}
# 0. wait: GET /health/liveness/ until 200
# 1. users = GET /api/v1/auth/users/?  (or try create and ignore 400 "already exists")
#    if empty: POST /api/v1/auth/users/ {email,password,re_password,first_name,last_name,superuser}
token = POST /api/v1/auth/login/ {email,password}["key"]; ADMIN = {"Authorization": f"Token {token}"}
# 2. org = first of GET /api/v1/organisations/ else POST {name}
#    project = first of GET /api/v1/projects/?organisation=org else POST {name,organisation}
#    env = first of GET /api/v1/environments/?project=project else POST {name,project}   # env["api_key"]
#    master = POST /api/v1/organisations/{org}/master-api-keys/ {name,is_admin:true}["key"]  # only if needed
#    server_key = POST /api/v1/environments/{env key}/api-keys/ {name}["key"]
# 3. feature = find-or-create POST /api/v1/projects/{p}/features/ {name:"email_campaign",initial_value:"none"}
#    for k,v,w in [("mens","mens",33),("womens","womens",33)]:
#        if k not in feature["multivariate_options"]: POST .../mv-options/ {feature,type:"unicode",string_value:v,key:k,default_percentage_allocation:w}
# 4. if not GET /api/v1/environments/{key}/warehouse-connections/:
#        POST .../warehouse-connections/ {warehouse_type:"postgres",config:{source:"flagsmith_database"}}
#        POST .../test-warehouse-connection/      # expect status "connected"
# 5. metrics = {name: id} from GET .../experiment-metrics/ else POST {name,aggregation,direction,definition:{version:1,event}}
#    exp = POST .../experiments/ {feature,name,hypothesis,metrics:[{metric:visit,expected_direction:"increase"}],
#                                 experiment_rollout:{enabled:true,rollout_percentage:100,
#                                   feature_state_value:{type:"string",value:"none"},
#                                   multivariate_feature_state_values:[{multivariate_feature_option:id,percentage_allocation:w}...]}}
#    POST .../experiments/{id}/start/
# 6. replay units -> events in batches <= 2MiB, timestamp = max(now_ms, started_at_ms+1) (<= now+24h, >= now-10d)
#    optional identities via PUT /api/v1/traits/bulk/ or SQL COPY
# 7. POST .../exposures/refresh/; sleep; POST .../results/refresh/; GET .../results/  (respect the 5-minute throttle)
```