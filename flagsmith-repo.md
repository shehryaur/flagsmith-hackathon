# Flagsmith OSS Repository Reference

Scope: facts from the `Flagsmith/flagsmith` OSS monorepo and `Flagsmith/flagsmith-cli`. Enterprise functionality ships as the private `flagsmith-private` wheel; where the OSS tree contains models or hooks for it, those are called out as integration points.

**Verification status (rev 2, 2026-11-27):** §0 was verified by hand against fresh clones of `flagsmith`, `flagsmith-cli` (`463b611`), `flagsmith-engine` (`17d933e`) and `flagsmith-python-client` (6.7.0). In §1–§7, the following were spot-checked and hold: segment limits and `str()` coercion, `SEGMENT_RULES_MAX_DEPTH`, experimentation constants, identity overrides at `priority=-inf` (`api/evaluation/mappers.py`), system traits overwriting user traits, plaintext webhook `secret`, cohorts `START_UP` gate, MCP server path and `mcp`-tagged OpenAPI operations. Line numbers elsewhere came from a SubQ pass and were **not** individually re-checked; treat them as approximate.

---

## 0. Build-critical facts (verified)

### Segments do nothing without overrides
- `flagsmith segment create/update` writes only `{name, description, rules, feature?}` (`flagsmith-cli/internal/cmd/segment.go`). No prompt, no override.
- A segment affects a flag only through a **segment override** (`FeatureSegment` + `FeatureState`) on a feature in an environment:
  `flagsmith flag update <feature> --segment <id|name> [--enable|--disable] [--value v] [--type string|integer|boolean] [--priority N] [--weight key=pct] [--yes]` (`flag_update.go`). A new override starts from the environment default's enabled state and joins at the end of the priority list.
- `flagsmith flag reorder <feature> <segment>...` must list **every** overridden segment; assigns priorities 0..n-1 (`flag_reorder.go`).
- `flagsmith flag delete <feature> --segment <s>` removes one override.

### Engine semantics (`flagsmith-engine/flag_engine/segments/evaluator.py`)
- Every segment is evaluated; among matching segments with an override for a feature, **lowest `priority` wins**, ties go to the first seen (`_wins_over`). Default priority is `+inf`.
- A segment matches when **all** top-level rules match; inside a rule, conditions and sub-rules are each combined with the rule's type (`ALL`→`all`, `ANY`→`any`, `NONE`→not any). So top-level `ANY` + nested `ALL` = DNF: **any boolean policy fits one segment at depth 2**. Only the 100-condition cap forces splits.
- `reason` is `TARGETING_MATCH; segment=<winning segment name>` for a segment override, but a selected multivariate variant overwrites it with `SPLIT; weight=<w>`.
- Collisions only change the result when overlapping overrides serve **different** enabled/value/variant weights.

### Operator traps
- `IN`: value parsed as JSON list if it starts with `[`, else split on `,`. **int** traits are cast to str; **float and bool are not**, so a bool trait never matches `IN`, and `1.5` never matches.
- Comparisons (`EQUAL`, `GREATER_THAN`, …) cast the **condition string to the trait's type** (`_context_value_typed`, `utils/types.py::get_casting_function`). A string trait is compared as a string: `"3.10.0" < "3.2.0"`.
- Semver: the **condition value** must end with `:semver` (e.g. `3.2.0:semver`) and the trait must be a string (`utils/semver.py::is_semver`).
- `MODULO`: value `"divisor|remainder"`, numeric trait only. `CONTAINS`/`NOT_CONTAINS`: string trait only. `PERCENTAGE_SPLIT`: hashes `[segment_key, identity_key]` (or the trait value if a property is set), compared with `<=`.

### Limits
| Limit | Value | Where |
|---|---|---|
| Rule nesting depth | 2 | `segments/serializers.py::_validate_rules_depth` |
| Conditions per segment | 100 (env `SEGMENT_RULES_CONDITIONS_LIMIT`) | `_validate_rules_condition_count` |
| Condition value length | 1000 (env `SEGMENT_CONDITION_VALUE_LIMIT`) | `segments/models.py` `Condition.value` |
| Segments per project | 500 (`Project.max_segments_allowed`) | `_validate_project_segment_limit` |
| Segment overrides per environment | 2000 (`Project.max_segment_overrides_allowed`) | `features/feature_segments/limits.py` |

### Evaluating offline with Flagsmith's own engine
- `flagsmith environment document [env] > env.json` dumps the local-evaluation document (`environment.go`).
- The official Python SDK (`pip install flagsmith`, 6.7.0, depends on `flagsmith-flag-engine ^11.1.2`) maps it: `flagsmith.mappers.map_environment_document_to_context(doc)` → `map_context_and_identity_data_to_context(ctx, identifier, traits)` → `flag_engine.engine.get_evaluation_result(ctx)` returns `flags` **and the full list of matched `segments`**. Identity overrides need `map_environment_document_to_identity_overrides_segments`. `LocalFileHandler(path)` + `offline_mode=True` gives the same via the SDK client.

### `flagsmith evaluate`
- Transient unless `--persist` (`evaluate.go::evaluateFlags` → `Transient: &transient`; API `environments/sdk/serializers.py`).
- `--json` = `{"$schema", "flags": {name: {name, enabled, value, reason, variant}}}`. The engine's matched-segment list is **dropped**.
- `--trait k=v` types are inferred like `api -F`: `true/false` → bool, numbers → number, else string.

### CLI behaviour that affects automation
- Global flags: `--json`, `--jq`, `--yes` (answer confirmations), `--no-input` (never prompt; fail instead), `-e/--environment`, `-c/--config-path`.
- Prompts on `flag update/enable/disable/reorder/delete`, feature/variant/environment/project deletes, `init`. Without a TTY a prompt is an error unless `--yes`.
- Defaults to **Flagsmith Cloud**: `api.flagsmith.com`, SDK `edge.api.flagsmith.com` (`context.go`). For a self-hosted URL the admin key env var is host-scoped, e.g. `FLAGSMITH_API_KEY_localhost_8000` (`envcred.go::scopedEnvName`).
- Flag writes need server ≥ 2.263.0 (`internal/api/client.go::MinFlagWriteVersion`).
- `init` supports `--create-project` / `--create-environment`.

---

## 1. OSS vs. Enterprise (`flagsmith-private`)

### Packaging and gates
- Enterprise modules ship as the `flagsmith-private` wheel, declared in `api/pyproject.toml` under `[project.optional-dependencies] private` (lines 90-92).
- Modules: `workflows_logic` (change requests), `release_pipelines_logic`, `rbac`, `saml`, `scim`, `licensing`.
- Gating observed: `settings.WORKFLOWS_LOGIC_INSTALLED` (`api/app/settings/common.py:1120`) alongside `flagsmith-private`, covering Change Requests, Release Pipelines, and RBAC/SAML/SCIM.
- The API sees these features through integration points, including `if importlib.util.find_spec(...)` checks in `api/app/settings/common.py`.
- Models and service hooks remain in the OSS tree:
  - `api/features/workflows/core/models.py`: `ChangeRequest`, approvals by user and group, `ignore_conflicts`.
  - `api/core/workflows_services.py::ChangeRequestCommitService`.
  - `api/features/versioning/models.py::VersionChangeSet`: JSON blobs in text fields; `publish()` schedules via the task processor.
  - `api/features/release_pipelines/core/models.py`: `ReleasePipeline`, `PipelineStage`, triggers/actions, `PhasedRolloutState`.

### Other OSS gates
- Cohorts: permission checks in `api/cohorts/permissions.py:24-43` gate on the `START_UP` plan.
- Segment members: `segments/{id}/members/` is backed by ClickHouse and gated by `segment_membership_inspection`.

### Frontend defaults
- `frontend/env/project_selfhosted.js` ships default project key `MXSepNNQEacBBzxAU7RagJ`, which hides the `feature_health` and `flag_dependencies` UI tabs by default, even though the corresponding backend APIs work in OSS.

---

## 2. Evaluation Engine and Precedence

The engine is `flagsmith-flag-engine`; ORM rows are translated into its `EvaluationContext` in `api/evaluation/mappers.py`, `services.py`, and `types.py`.

### Precedence (highest to lowest)
1. **Identity overrides** — injected as a synthetic segment named `identity_overrides` with `priority=-inf` (`api/evaluation/mappers.py:174-184, 452-470`; `map_identity_overrides_to_segment_context`). Core rows are just `FeatureState` rows carrying an identity.
2. **`$.flags` feature dependencies** — materialised as `SegmentFlagReference` (`api/features/dependencies/services.py:59-97`).
3. **Segment overrides** — segment priority, top to bottom.
4. **Multivariate / percentage split** — variant selected using `mv_hashing_seed` (`_map_mv_fs_values_to_feature_values`).
5. **Environment default.**

### Multivariate bucketing
- Weights live in `features/multivariate/models.py`; the engine, not the API, picks the variant.
- `FeatureState.mv_hashing_seed` is `mv_hashing_salt or id`, inherited on clone and passed to the engine as `django_id`, preserving bucketing stability (issue #7913).

### System traits
- Defined in `api/environments/identities/system_traits.py:14-104`.
- Applied with `identity_traits.update(identity.system_traits)` (`api/evaluation/mappers.py:278-282`), so a system trait overwrites a user trait with the same key.
- `Identity.system_traits` is documented as unreachable by SDK and admin trait writes; it is written by `environments/identities/system_traits.py`.
- Cohort membership is written as a system trait (`api/cohorts/services.py::apply_pending_memberships` → `set_system_trait`), so it wins over a user trait of the same key at evaluation (`map_identity_to_identity_context`). External sources are CSV, Amplitude, and Mixpanel.

### SDK environment endpoint
`SDKEnvironmentAPIView` (`api/environments/sdk/views.py:20-50`):
- Supports `304 Not Modified`.
- Uses the Redis `environment_document_cache`.
- Reads Postgres via `using_database_replica`.

### Edge identities
- `EdgeIdentity` lives in DynamoDB (`api/edge_api/identities/models.py`), not in the standard `docker-compose.yml`.

### Schemas
- `sdk/evaluation-context.json`: `EvaluationContext` with `environment`, `identity`, `segments`, `features`, and a read-only `flags` map of already-evaluated results so segment conditions can express feature dependencies. `x-flagsmith-engine-condition-property` annotations map `$.identity.identifier`, `$.identity.key`, and `$.environment.name`.
- `sdk/evaluation-result.json`: `EvaluationResult` with `flags` keyed by feature name (`name`, `enabled`, `value`, `reason`, `variant`, `metadata`) plus matched `segments`.
- CLI `--js` output matches neither schema; it is the frontend hydration state `{api, flags}`.

### Environment document
- `GET /api/v1/environment-document/` assembles feature states, project-wide segments, identity overrides, multivariate options, and integration configs.
- Cached in DynamoDB or Redis; invalidated through the audit-log post-save hook; pushed as SSE events.
- Segments are project-wide, so a trait such as `tenant_tier` is defined once and inherited by every service.

---

## 3. Segments

### Model and services
- `api/segments/models.py`: `Segment` (`version_of`, `rules_data`, `managed_by`, `is_system_segment`), `SegmentRule`, `Condition`.
- `api/segments/services.py`: `write_segment_rules`, `get_live_overrides`, `delete_segment`, `copy_segment_rules_and_conditions`.
- Docs: `docs/docs/flagsmith-concepts/segments/`.

### Rule types
`ALL`, `ANY`, `NONE`.

### Operators (14)
`EQUAL`, `NOT_EQUAL`, `GREATER_THAN`, `LESS_THAN`, `GREATER_THAN_INCLUSIVE`, `LESS_THAN_INCLUSIVE`, `CONTAINS`, `NOT_CONTAINS`, `REGEX`, `PERCENTAGE_SPLIT`, `MODULO`, `IS_SET`, `IS_NOT_SET`, `IN` — plus the `:semver` suffix.

### Hard limits
| Constant | Value |
|---|---|
| `SEGMENT_RULES_MAX_DEPTH` | 2 |
| `SEGMENT_RULES_CONDITIONS_LIMIT` | 100 |
| `SEGMENT_CONDITION_VALUE_LIMIT` | 1000 |
| `Project.max_segments_allowed` | 500 |
| `Project.max_segment_overrides_allowed` | 2000 (per environment) |

Depth 2 does **not** limit expressiveness: top-level `ANY` with nested `ALL` rules is DNF (see §0).

- Condition values are always coerced and stored as strings: `str(data["value"])` in `api/segments/serializers.py:64-67`.

### Members and recorded gaps
- `segments/{id}/members/` is backed by ClickHouse; gated by `segment_membership_inspection`.
- `Segment.rules_data` is not yet the source of truth (#7816, #7818).

---

## 4. Experimentation

### Runtime
- `docker-compose.yml:39` sets `EXPERIMENTATION_ENABLED: 'true'` against Postgres `postgres:15.5-alpine`.
- The `EXPERIMENTATION_ENABLED` setting defaults to `false`.

### Constants (`api/experimentation/constants.py:11-24`)
| Constant | Value | Effect |
|---|---|---|
| `RESULTS_REFRESH_MIN_INTERVAL` | 5 minutes | Results refresh throttled with HTTP 429 |
| `RESULTS_MIN_IDENTITIES_PER_VARIANT` | 50 | Minimum identities per variant |
| `RESULTS_MIN_CONVERSIONS_PER_VARIANT` | 5 | Minimum conversions per variant |
| `SRM_MIN_TOTAL_IDENTITIES` | 100 | Sample-ratio-mismatch minimum |
| `MAX_AUDIENCE_SEGMENTS` | 1 | Audience cap, due to a Java SDK limitation |

### Statistics (`api/experimentation/stats.py`)
- Dependency-free.
- `VariantStats(n, sum, sum_squares)` → `mean`, `variance`.
- `compare_to_control`: delta-method normal approximation for the lift ratio, 95% credible interval, and `chance_to_win = Φ(lift/SE)`.
- `srm_p_value`: chi-squared survival computed from the regularised upper incomplete gamma (`_upper_gamma_cf`, `_lower_gamma_series`), not SciPy.
- A second, older engine coexists in `api/app_analytics/experiments.py` (`calculate_statistics`, `_g_test`, Monte Carlo `random.betavariate` "chance to win"), driven by traits `exp_<feature>_variant` and `exp_<feature>_converted` rather than the warehouse.

### Query builder (`api/experimentation/results_query.py`)
- `ResultsQueryBuilder` compiles one query from `_MetricSlot`s.
- `exposures_cte()` dedupes at-least-once exposure delivery by identity and takes the first exposure (`min(timestamp)`); an identity served more than one distinct variant is quarantined (`CASE WHEN count(DISTINCT value) > 1 THEN ''`).
- Each slot emits per-identity values for `occurrence`/`count`/`sum`/`mean`, outer sufficient statistics (`sum`, `sum_squares`), and an optional first-conversion query per charted metric.

### Warehouses
- `api/experimentation/warehouses/registry.py::WAREHOUSES` maps five types: `flagsmith` (managed), `clickhouse`, `databricks`, `postgres`, `snowflake`.
- All implement the `Warehouse` protocol (`warehouses/base.py`); SQL differences are isolated in `warehouses/dialect.py` (`ClickHouseDialect`, `DatabricksDialect`, `PostgresDialect`, `SnowflakeDialect`) for parameter binding, `count_if`, `any_value`, `time_bucket`, `float_or_zero`, `sum_if`/`avg_if`/`min_if`, `bool_to_number`, and `zip_unnest`.
- Managed warehouse is ClickHouse (`EXPERIMENTATION_CLICKHOUSE_URL`, `warehouses/flagsmith.py`, `clickhouse-driver`). Customer ClickHouse uses `clickhouse-connect` over HTTP with redirects disabled (`_NoRedirectPoolManager`).
- PostgreSQL is fully supported, including pointing at Flagsmith's own database (`{"source": "flagsmith_database"}`).
- Snowflake is registered, but every read raises `UnsupportedWarehouseOperation` (`warehouses/snowflake.py`): credentials validate, nothing can be verified or read.
- One warehouse per environment (`unique_active_warehouse_per_env`).

### Event ingestion
- `SDKExperimentationEventsView` serves `POST /api/v1/events/` (the same path as the ingestion server, so SDKs only change base URL), authenticated by `EnvironmentKeyAuthentication`, and only when the environment's warehouse config is the Flagsmith database (`is_flagsmith_database_config`); otherwise 404.
- `api/experimentation/sdk_events.py` validates strictly: timestamp between 2020-01-01 and now ± 24h/10 days, 2 MiB body, 128 KiB value, 32 KiB traits, 8 KiB metadata, reserved `$` names. Rejections are reported per event so one bad event does not fail a batch.
- Stored in `SDKExperimentationEvent` (`api/experimentation/models.py`); columns match `experimentation/postgres/events.sql`. ClickHouse schema: `experimentation/clickhouse/events.sql`.
- Any event name is accepted with `value`, `traits`, `metadata`, and `identifier`; a metric is only `{"version": 1, "event": "<name>"}` (`Metric.definition`).

### Lifecycle
- `ExperimentViewSet` exposes `start`, `pause`, `complete`, and `rollout` actions (`api/experimentation/views.py`).

### Recorded gaps
- No BigQuery (docs list it as "coming soon").
- No median/percentile aggregation.
- Events are never deleted.
- At-least-once delivery can inflate `count`/`sum`/`mean`.
- Three separate reads per results refresh can leave the last chart point slightly off (`warehouses/queries.py` docstring).
- Audience is capped at one segment.

---

## 5. Webhooks, Audit, CLI and MCP

### Webhooks
- `OrganisationWebhook.secret` is stored as plaintext in Postgres (`api/webhooks/models.py:7-9`).
- Non-2xx responses are not retried (`api/webhooks/webhooks.py:194-247`).
- Delivery uses HMAC-SHA256 with `X-Flagsmith-Signature`, with retry and backoff.
- `NoSSRFURLField` blocks private/localhost URLs.
- Environment and organisation webhooks both live in `api/webhooks/`.
- Identity webhook integration: `api/integrations/webhook/`.
- Audit-log webhooks fire from `api/audit/signals/__init__.py::call_webhooks`.

### Audit logs
- `api/audit/models.py`: organisation/project/environment scope, simple-history linkage, trigram GIN index on `UPPER(log)`.
- Three viewsets in `api/audit/views.py`.

### CLI (`flagsmith-cli`)
Commands:
- `init`
- `flag list|get|update|enable|disable|reorder|delete`
- `segment list|get|create|update|delete`
- `feature list|get|create|update|delete`
- `feature variant list|add|update|delete`
- `organisation` (`org`)
- `project`
- `environment` (`env`), including `clone`
- `environment key list|create|delete`
- `environment document`
- `evaluate` (`eval`)
- `config`
- `login` / `logout` (also under `auth`)
- `auth status`, `auth token`
- `api`

Behaviour:
- `environment document` dumps the local-evaluation document from the admin endpoint; supports JSON and `--jq`.
- `evaluate` calls the remote SDK API (`internal/cmd/evaluate.go::evaluateFlags`, Go SDK). With no identity/trait it returns environment defaults; otherwise it performs an identity evaluation with a transient context unless `--persist`.
- Flags: `--identity`/`--identifier`/`-i`, repeated `--trait k=v` (types auto-inferred, same as `api -F`), `--json` (an `EvaluationResult` subset with `$schema`: `flags` only, each with `reason`; matched `segments` are dropped), `--js` (frontend hydration state `{api, flags}`), `--jq`, and `--test` (fails when the named flag is disabled).
- `newSDKClient` discards the SDK logger and clears the SDK's 10s client timeout so the invocation deadline applies.
- `--json`/`--jq` are global (`internal/cmd/root.go::jsonOutput`), also settable via `FLAGSMITH_JSON_OUTPUT`.
- `segment create/update --rules @file.json`.

Missing:
- No experiment/metric/warehouse commands.
- No change requests.
- No release pipelines.
- No identity-trait commands (only `evaluate --persist` or `api`).
- No `flag create` (hidden redirect to `feature create`/`flag update`).
- No MCP launcher.
- `flagsmith api` does not follow pagination or upload files (only `--input` raw bodies and `-F`/`-f` fields).
- No `--output` file flag.
- No shell completion installation in `install.sh` (only the Homebrew cask generates them).
- No offline evaluation mode (`evaluate` always calls the SDK API, though the Go SDK supports offline handlers).
- `flag list --feature` does not show variant weights (only `flag get` does).
- No compare/diff command.

### MCP server (`mcp/src/flagsmith_mcp/server.py`)
- The entire tool surface is built at runtime: `FastMCP.from_openapi(openapi_spec=..., client=..., route_maps=ROUTE_MAPS, mcp_component_fn=_customise)`.
- `ROUTE_MAPS` keeps exactly the operations tagged `mcp` in `mcp/src/flagsmith_mcp/openapi.json` as tools and excludes everything else. There is no hand-written tool code: tag a DRF operation `mcp` and it becomes an agent tool.
- `_customise` derives `ToolAnnotations` from the HTTP method (`readOnlyHint`, `destructiveHint`, `idempotentHint`).
- 47+ OpenAPI tools, including segment CRUD.
- `auth.py::FlagsmithAuth` forwards the caller's `Authorization` header or the server's static token.
- `oauth.py::FlagsmithResourceAuth` serves RFC 9728 protected-resource metadata; `_AnySchemeBackend` accepts any `Authorization` scheme (`Bearer` OAuth or `Api-Key`).
- `middleware.py::RootRouterMiddleware` dispatches bare `/` to `/mcp` (browsers are redirected to the docs).
- `events.py` logs `session.opened` and `tool.called` with client name/version; `metrics.py` records tool duration, result byte sizes, and catalogue size.
- Deliberately omitted: experiment `start`/`pause`/`complete`/`rollout` (none is tagged `mcp`; `rollout` carries the explicit note "Deliberately not tagged for MCP … this one re-targets a live experiment") and change requests.
- Also absent: tools for the experimental flag-update API (`/api/__future__/…`), identity overrides, traits, flag evaluation, feature dependencies (`api/features/dependencies/views.py` exists but is untagged), warehouse connections, API keys, webhooks, audit logs, and tags.
- No MCP prompts or resources; `server.py` only adds a `/health` route.
- No server-side read-only mode or scope enforcement: `OAUTH_SCOPES = ["mcp"]`, and the `TokenVerifier` is never consulted (the API validates). With a static token, every tool the deployment exposes is callable; annotations are hints, not enforcement.

---

## 6. Other API Primitives

### Feature dependencies (`api/features/dependencies/`)
- Materialises `$.flags` conditions as `SegmentFlagReference`, creates a system segment per dependency, takes a Postgres advisory lock, validates cycles, and stages changes into change requests.
- The system segment holds `$.flags["<prereq>"].enabled != true` plus a disabling override on the dependent flag.
- At evaluation, the engine reads `$.flags` from results it has already computed.

### Cohorts
- A cohort is a managed segment whose condition matches a `flagsmith_cohort_<uuid>` trait.
- Membership is written as a system trait (`apply_pending_memberships` → `set_system_trait`), making external sources the only authority.

### Traits (`api/environments/identities/traits/`)
- Model, `TraitValueField`, SDK bulk upsert via `SDKTraits.bulk_create`, `increment-value`.
- Transient traits and identities never persist.

### Change requests and versioning
- `ChangeRequest` with approvals by user and group, plus `ignore_conflicts`.
- `ChangeRequestCommitService`.
- `VersionChangeSet` stores JSON blobs in text fields; `publish()` schedules via the task processor.
- Project-level change requests cover segments.

### Feature health (`api/features/feature_health/`)
- Grafana/Alertmanager and generic webhook providers, signed webhook paths, `Unhealthy` system tag.

### SSE
- `api/sse/sse_service.py` and `sse/tasks.py`; posts to `SSE_SERVER_BASE_URL`; gated by the project's `enable_realtime_updates`.

### Release pipelines
- `ReleasePipeline`, `PipelineStage`, ordered triggers (`ON_ENTER`, `WAIT_FOR` with `abort_if.unhealthy`) and actions (toggle, toggle for segment, phased rollout).
- `PhasedRolloutState.increase_split` rewrites the rollout segment's percentage on a schedule; `complete_rollout` deletes it.

### Edge / DynamoDB
- `api/environments/dynamodb/wrappers/`: identity wrapper with conditional system-trait writes; environment v1/v2 with optional compression.
- `IdentityMigrator`, `migrate_project_environments_to_v2`.

### Flagsmith-on-Flagsmith
- `api/integrations/flagsmith/client.py` runs the OpenFeature Flagsmith provider in local evaluation with a bundled offline document (`data/environment.json`), offline by default.
- The API evaluates per organisation (`org.<id>`); the dashboard evaluates per user.

### Trust relationships
- `api/trust_relationships/services.py::exchange_oidc_token`.

---

## 7. Gaps Recorded in Code and Docs

- Experimental flag API refuses environments with change requests and does not support identity overrides (`api/features/future/services.py`, issue #8738).
- `Segment.rules_data` is not yet the source of truth (#7816, #7818).
- Snowflake warehouse reads are unimplemented.
- Cohort audience cap is 1.
- Experimentation limits and gaps: see §4.
- CLI and MCP omissions: see §5.