## The primitives worth building on (from the source above)

| Primitive | Where | Why it's a lever |
|---|---|---|
| Deterministic hashing shared by every SDK | `flag_engine/utils/hashing.py::get_hashed_percentage_for_object_ids`; `flag_engine/segments/evaluator.py::get_flag_result_from_context` | The same identity lands in the same bucket everywhere, offline, exactly. You can compute a population's assignments without the server. |
| Multivariate seed lineage | `api/features/models.py::FeatureState.mv_hashing_seed`, `inherit_mv_hashing_salt`, `get_superseded_live_feature_state` | Variant assignment is stable *by design* across recreation (#7913), which means instability elsewhere is a real bug class. |
| The whole environment as one JSON document | `api/environments/models.py::Environment.get_environment_document` → `api/util/mappers/sdk.py::map_environment_to_sdk_document` | A complete, cacheable snapshot of a project's targeting. A digital twin starts here. |
| Evaluation is a pure function | `flag_engine/engine.py::get_evaluation_result`, `api/evaluation/mappers.py` | You can replay millions of identities through the real engine, with no server. |
| Ordered overrides = a decision list | `flag_engine/segments/evaluator.py::_wins_over`, `evaluate_features` | Flagsmith's serving model *is* an ordered rule list. That is exactly the hypothesis class of interpretable ML. |
| Raw experiment events retained | `api/experimentation/models.py::SDKExperimentationEvent`, `sdk_events.py`, `constants.py::EXPOSURE_EVENT_NAME` | Per-identity exposures with traits, before any aggregation. Anything the UI doesn't compute, you can. |
| Two implementations of segment semantics | `api/segment_membership/services.py::compute_segment_counts_for_project` (SQL via `flagsmith_sql_flag_engine`) vs `flag_engine/segments/evaluator.py` | A built-in differential oracle. |
| `$.flags` dependencies | `api/features/dependencies/services.py`, `models.py::SegmentFlagReference` | Flags are a graph, and the graph is materialised. |
| Version history as rows | `api/features/versioning/models.py::EnvironmentFeatureVersion`, `VersionChangeSet.get_conflicts` | State at any timestamp is reconstructible. |
| The OpenAPI-tagged MCP surface | `api/openapi.py`, `mcp/src/flagsmith_mcp/server.py` | Tag an operation `mcp` and it is an agent tool. The API *is* the tool surface. |

---

# Six candidates

## C1. `targeting-compiler`: learn a readable policy, compile it to segments, let the engine certify it
*(corrected version of your original vision)*

**Pitch:** From real randomized logs, learn a *decision list* (the exact shape of Flagsmith's segment+override model), compile it into segments and overrides, and prove with Flagsmith's own engine that the compiled config reproduces the policy on 100% of identities.

**Wow (10s):** two numbers side by side: `naive 237-cell segmentation: +49.5% (in-sample) / -3.3% (held-out)` vs `compiled 2-segment policy: +1.2% held-out, engine-verified 64,000/64,000`.

**Real problem, who:** growth/PM teams slicing experiment results and shipping the best-looking cell; personalization vendors selling black boxes. The tool's output is human-readable targeting a marketer can edit, not a model.

**Why Flagsmith is load-bearing:** the hypothesis class *is* Flagsmith's serving model (ordered overrides, first match wins, per-override value and variants: `evaluator.py::_wins_over`). The verifier is `get_evaluation_result`. The artifact is `segment_overrides` written through `features/future/services.py::update_flag`. Delete Flagsmith and there is no target language and no oracle.

**Paths:** `api/experimentation/models.py`, `stats.py::compare_to_control`, `results_query.py::exposures_cte`, `api/evaluation/services.py::get_identity_feature_states`, `flag_engine/segments/evaluator.py`, `api/features/future/services.py`, `flagsmith-cli/internal/cmd/flag_update.go`.

**Proof without users:** Hillstrom MineThatData (64,000 real customers, real 3-arm randomization, real visit/conversion/spend). Replay into a real self-hosted instance with rejection sampling (keep a row only when Flagsmith's hash assignment equals the logged arm), so stored exposures are honest. Then: exactness check (engine vs learned policy), held-out uplift with IPS/DR (unbiased because the log is randomized), and the overfit table.

**Biggest failure:** the honest uplift is ~0, so the climax is a negative result; and a judge can call the replay a simulation even though the data and randomization are real.

---

## C2. `whatif`: blast-radius and re-bucketing gate for targeting changes

**Pitch:** A digital twin of an environment. For any proposed segment/override change, compute exactly which identities flip, which overrides are dead or shadowed, which conditions can never match, and whether the change silently re-buckets a running experiment. Before the write, not after the audit log.

**Wow (10s):** "We only swapped two priorities. `support_tier` changed for 12,431 of 64,000 identities, and 23% of identities in the running A/B test moved to a different variant although no weight changed."

**Real problem, who:** every team with more than a handful of overrides. Changing a segment is the highest-risk write in the product, and today you find out from the audit log. Experiment owners get contaminated results from innocent edits.

**Why Flagship is load-bearing:** every fact is Flagsmith semantics: hashing, `mv_hashing_seed`, priority order, identity overrides as a `-inf` synthetic segment, system traits overwriting user traits, the `IN` type casting. Delete Flagsmith and there is nothing to simulate.

**Paths:** `flag_engine/utils/hashing.py`, `flag_engine/segments/evaluator.py::context_matches_condition`, `api/evaluation/mappers.py::_map_mv_fs_values_to_feature_values`, `api/features/models.py::mv_hashing_seed`, `api/environments/models.py::get_environment_document`, `api/util/mappers/sdk.py`, `api/environments/identities/system_traits.py`, `api/features/versioning/versioning_service.py::get_environment_flags_list`.

**Proof without users:** the twin is the server's own engine code; parity is asserted by sampling N identities through the live SDK API (`flagsmith evaluate --json`) and requiring equality; the population is 64,000 real trait records (Hillstrom) seeded as identities; the bug fixtures are adversarial configs with known traps; re-bucketing is exact arithmetic, not an estimate.

**Biggest failure:** the twin drifts from the server because the document omits things the server applies at request time (edge identity overrides in Dynamo, `hide_disabled_flags`, server-key-only filtering, system traits). Mitigation is a parity harness before any feature work.

---

## C3. `sdk-conformance`: one adversarial context generator, every official SDK, a divergence report

**Pitch:** Property-based fuzzing of the flag engine across real published SDKs (Python, Go, JS, Rust, …) and the SQL translator, using the official schemas as the generator's grammar.

**Wow (10s):** a matrix, 4 SDKs × 6 inputs, red cells: `IN` with a boolean trait, regex lookahead, float `MODULO`, JSONPath `$['flags']`, semver.

**Real problem, who:** server-side local evaluation and client-side evaluation disagreeing for the same user is a classic, expensive bug ("the flag is on for some users and off for others"). SDK maintainers and platform teams live with it.

**Why Flagsmith is load-bearing:** the engine *is* the product, and parity across 15 ports is its core promise.

**Paths:** `sdk/evaluation-context.json`, `sdk/evaluation-result.json`, `flag_engine/segments/evaluator.py` (operator table), `flag_engine/utils/types.py`, `flag_engine/utils/semver.py`, `flag_engine/tests/engine_tests/test_engine.py` (shared corpus), `docs/docs/flagsmith-concepts/segments/segment-rule-operators.md` (documented minimum SDK versions).

**Proof without users:** run real packages in containers; every divergence is reproducible with a context JSON. Include the official `engine-test-data` corpus as a baseline.

**Biggest failure:** no divergences found, or only documented ones. Then the demo is "we built a harness", which is real but flat. Toolchain setup across languages eats hours.

---

## C4. `experiment-guard`: the statistically honest layer experimentation doesn't have

**Pitch:** Read Flagsmith's raw exposure/event rows and re-verdict an experiment with always-valid sequential testing, CUPED on pre-exposure traits, multiplicity correction across the segment slices the UI lets you slice by hand, SRM, and expected loss instead of "chance to win".

**Wow (10s):** dashboard `97% chance to win` vs `after 6 looks and 40 slices: 61%, expected loss of shipping = 0.9%`.

**Real problem, who:** everyone who peeks and slices. That is everyone.

**Why Flagsmith is load-bearing:** the exposures, variant labels, traits and segment model are Flagsmith's own data (`SDKExperimentationEvent`, `$flag_exposure`, first-exposure dedupe in `results_query.py::exposures_cte`).

**Paths:** `api/experimentation/models.py`, `stats.py`, `services.py::_metric_inference`, `results_query.py`, `views.py::refresh_results` (the 5-minute throttle, which you avoid by reading the table, not the endpoint).

**Proof without users:** Hillstrom randomized replay; estimator calibration against the known truth; a peeking simulation showing the naive false-positive rate.

**Biggest failure:** the earlier kill stands in spirit: bypassing the throttled endpoint to read the DB is legitimate but feels off-product, and "a stats library" is substitutable (you could do this with Amplitude data).

---

## C5. `membership-drift`: the segment count and the segment result are computed by two different implementations

**Pitch:** The Segments page's member list is SQL (`flagsmith_sql_flag_engine`), while SDK evaluation is Python (`flag_engine`). Compare them over the same real identities and report where they disagree.

**Wow (10s):** "UI: 1,234 members. SDK: 1,190. The 44-user gap is one operator the translator renders differently."

**Real problem, who:** anyone debugging targeting with the members tab. If it lies, you debug the wrong thing.

**Why Flagsmith is load-bearing:** it is comparing two in-house implementations of the same semantics.

**Paths:** `api/segment_membership/services.py::compute_segment_counts_for_project`, `get_segment_members_page`, `api/segment_membership/tasks.py::seed_organisation_identities`, `api/segments/views.py::SegmentViewSet.members`, `flag_engine/segments/evaluator.py::is_context_in_segment`.

**Proof without users:** seed real identities into Dynamo, run the real task into ClickHouse (both services exist in the compose files), compare per segment. Deterministic, repeatable.

**Biggest failure:** the two agree (then it's a boring "0 drift"), and the setup cost (ClickHouse + the `segment_membership_inspection` OpenFeature flag) is high.

---

## C6. `rules-runtime`: Flagsmith as a general cross-language business-rules engine

**Pitch:** Your eligibility/pricing/underwriting rules live in a Flagsmith environment document and are evaluated, identically, by every official SDK as a pure function, including batch mode over millions of rows offline.

**Wow (10s):** the same policy file scoring a CSV in Python, Go and JS with byte-identical output, and 1M rows evaluated offline with zero API calls.

**Real problem, who:** teams with decision logic duplicated across services in different languages, wanting one editable source of truth that is not a spreadsheet.

**Why Flagsmith is load-bearing:** the document, the segment model, and the multi-language engine are the whole product.

**Paths:** `api/environments/models.py::get_environment_document`, `api/util/mappers/sdk.py`, `integrations/flagsmith/client.py::get_provider_kwargs` (offline handler pattern), `flag_engine/engine.py`.

**Proof without users:** a real policy from a real OSS project (e.g. a published eligibility table), a real dataset, cross-language equality, latency numbers.

**Biggest failure:** "this is not what Flagsmith is for", and the cross-language equality needs SDKs whose source is not in this snapshot (I can only verify the Python engine here).

---

# Being my own harshest critic

| | Real | Wow | Flagsmith-load-bearing | Provable without users | Verdict |
|---|---|---|---|---|---|
| C1 targeting-compiler | 8 | 8 | 7 | 7 | Survives, but the payoff is likely a negative |
| **C2 whatif** | **8** | **7** | **9** | **9** | **Survives** |
| C3 sdk-conformance | 7 | 9 | 10 | 7 | Survives, highest ceiling, highest variance |
| C4 experiment-guard | 9 | 7 | 6 | 8 | **Kill**: substitutable data source; already killed once |
| C5 membership-drift | 7 | 8 | 10 | 7 | **Kill**: setup cost vs. likely "0 drift" |
| C6 rules-runtime | 6 | 7 | 9 | 8 | **Kill**: not Flagsmith's job; cross-language claim unverifiable from this snapshot |

**Winner: C2, the `whatif` blast-radius and re-bucketing gate.**

Why it beats the rest: it has the highest *minimum* across all four axes. Every claim it makes is a deterministic consequence of Flagsmith's own code, so a judge can check it; the population is real (64,000 real customers' traits); the failure mode is "a linter", not "a fabrication". C3 has a higher ceiling but might find nothing. C1 is the most intellectually satisfying but its climax is "the segment win was noise", and its strongest step (compile + engine certification) is itself a special case of C2's twin.

### 2-minute demo script (winner)

| Time | Screen | Voice |
|---|---|---|
| 0:00 | Flagsmith dashboard: `support_tier`, 3 variants, 4 overrides, 64k identities seeded from real customer records | "This project has four segment overrides. Nothing looks wrong." |
| 0:12 | Terminal: `whatif diff --project 101 --change reorder.json` | "We're only swapping the priority of two segments." |
| 0:20 | Output table: `12,431 / 64,000 identities flip (19.4%)`, 5 example rows with traits and before/after | "Nineteen percent of customers change tier. The UI showed nothing because the rules barely changed." |
| 0:38 | Second panel: `experiment checkout_v2: 23.4% of enrolled identities move variant; weights unchanged` | "And the A/B test running on this flag is now contaminated. Nobody touched the weights." |
| 0:55 | `whatif audit`: `segment 'beta-users' override shadowed since 2026-03-02`, `condition is_beta_tester IN "true,True" matched 0 identities, ever` | "Same pass finds an override that has never once won, and a condition that can never match a boolean trait." |
| 1:15 | `whatif apply --yes` runs real `flagsmith flag reorder` / `segment update` | "The fix goes through the CLI, after approval." |
| 1:30 | Re-run: `0 flips, 0 shadowed, 0 unreachable` | "Same population, clean." |
| 1:40 | Live parity: 50 identities fetched through the SDK API, `twin == server for 50/50` | "And the twin is the server: fifty identities checked against the live API, all equal." |
| 1:55 | One line on screen: `delete Flagsmith → there is nothing left to simulate` | |