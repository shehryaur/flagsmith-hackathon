Acknowledged: the demo numbers in the last answer were illustrative, not computed. Below, every claim is traced to a line in the bundle, with no made-up figures.

F1 (re-bucketing on a new override) and F2 (regex anchoring across SDKs) stay the top two verified findings. Here are the next eight, ranked by *surprising × real × provable by executing code*.

---

## 1. A segment override on a multivariate flag silently turns the A/B split off for that segment (CERTAIN)

- **Innocent action:** `flagsmith flag update banner_copy --segment beta --enable` (or any API/UI path that writes an override without sending `variants`).
- **Silent consequence:** the override's feature context has no `variants`, so the engine skips variant selection entirely. Everyone in the segment gets the override's value (the control value it inherited at creation), `variant` is `null`, and the weight table still looks healthy in the dashboard.
- **Proof:** `api/features/models.py::FeatureState.create_multivariate_feature_state_values` returns early when `self.feature_segment or self.identity` is set, so override rows never get MV values by default; `flag_engine/segments/evaluator.py::get_flag_result_from_context` only splits `if key is not None and (variants := feature_context.get("variants"))`; `api/features/future/services.py::_write_segment_override` writes `variants` only when the request carries them.
- **Minimal repro (context JSON):**
  `{"environment":{"key":"e","name":"E"},"identity":{"identifier":"u","key":"k"},"features":{"f":{"key":"1","name":"f","enabled":true,"value":"control"}},"segments":{"1":{"key":"1","name":"beta","rules":[{"type":"ALL","conditions":[]}],"overrides":[{"key":"10","name":"f","enabled":true,"value":"control"}]}}}`
  → `variant: null, value: "control"`. Add `"variants":[{"value":"a","weight":50,"priority":0},{"value":"b","weight":50,"priority":1}]` to the override and the variant becomes `a` or `b`.
- **Known?** No evidence found that this is documented. The docs describe re-weighting an override, not the consequence of omitting weights.
- **Severity for experiments: high.** The experiment keeps running, exposures still count, and one arm silently becomes 100% control.

---

## 2. Starting an experiment zeroes the variants for everyone outside the rollout, contradicting the docs (CERTAIN)

- **Innocent action:** click Start on an experiment whose flag already has a split.
- **Silent consequence:** on the first rollout, the environment default's variant allocations are all set to 0, so identities outside the rollout cohort move to control. `docs/docs/experimentation/create-an-experiment.md` (§ Rollout configuration) says "Identities outside the rollout keep the flag's normal behaviour and are not counted in the results."
- **Proof:** `api/experimentation/services.py::_reset_default_allocations_to_control`, called from `apply_experiment_rollout` when `is_first_rollout`.
- **Minimal repro:** multivariate flag with two weighted variants; read the environment default via `GET …/features/{id}/`; create and start an experiment with a rollout; re-read: every variant weight is 0.
- **Known?** The behaviour is intentional per the docstring; the *contradiction with the docs* is not addressed anywhere I can find.
- **Severity: high.** Non-participants see a different product than before the experiment began.

---

## 3. Cohort membership is a system trait, so cohort segments can never match in local evaluation (CERTAIN for the exclusion; the consequence follows)

- **Innocent action:** target a cohort as a segment, then run a server-side SDK in local-evaluation mode (or Edge Proxy).
- **Silent consequence:** cohort membership lives in `identity.system_traits` as `flagsmith_cohort_<uuid>`. System traits are stripped from the SDK document and are never sent by the app, so the condition `IS_SET` is false locally, while remote evaluation matches it.
- **Proof:** `api/util/mappers/sdk.py::SDK_DOCUMENT_EXCLUDE` (`"identity_overrides": {"__all__": {"system_traits"}}`); `api/evaluation/mappers.py::map_identity_to_identity_context` (`identity_traits.update(identity.system_traits)`); `api/cohorts/services.py::apply_pending_memberships`; engine `_get_trait_value`.
- **Minimal repro:** create a cohort with one member, `GET /api/v1/environments/{key}/document/` and grep for the trait key (absent), then evaluate the same identity remotely (`evaluate --identity … --persist`) and with the document offline (no match).
- **Known?** Partly implied by the system-trait comments; no source states that cohorts don't work in local evaluation.
- **Severity: high.** A cohort rollout looks live but never fires in the servers that use local evaluation.

---

## 4. Numeric-looking string traits are silently re-typed, losing leading zeros and breaking string operators (CERTAIN)

- **Innocent action:** store `account_id = "0012345"`, `version = "1.10"`, or any digit-only trait as a string.
- **Silent consequence:** at evaluation, `"0012345"` becomes `int 12345` and `"1.10"` becomes `float 1.1`. `REGEX "^00"` and `CONTAINS` then fail, and `IN "0012345"` fails (int is cast to `"12345"`).
- **Proof:** `flag_engine/segments/evaluator.py::get_context_value` → `flag_engine/context/mappers.py::map_any_value_to_context_value` (`_map_string_value_to_context_value`); the same helper is in `api/util/engine_models/identities/traits/types.py`.
- **Minimal repro (context JSON):** `{"environment":{...},"identity":{"traits":{"zip":"01234"}},"segments":{"1":{... "conditions":[{"property":"zip","operator":"REGEX","value":"^0"}]}}}` → false; with trait `"abc"` it matches.
- **Known?** The docstring says it replicates marshmallow/pydantic v1 behaviour, so the conversion is known. The operator consequences are not.
- **Severity: medium.**

---

## 5. Posting an `IN` condition with a JSON array through the raw API stores a Python repr, and nobody ever matches (CERTAIN)

- **Innocent action:** `curl … -d '{"rules":[{"type":"ALL","conditions":[{"property":"country","operator":"IN","value":["US","CA"]}]}]}'` (the CLI hides this by JSON-encoding first).
- **Silent consequence:** the stored value is `"['US', 'CA']"`. The engine sees a leading `[`, fails to parse it as JSON, falls back to a comma split, and ends up with the values `"['US'"` and `" 'CA']"`.
- **Proof:** `api/segments/serializers.py::ConditionSerializer.to_internal_value` (`str(data["value"])`); `flag_engine/segments/evaluator.py::_parse_in_values_str`.
- **Minimal repro:** create the segment via curl, then evaluate `country=US` → no match; `GET` the segment and read the condition value.
- **Known?** Not found in the docs; the CLI works around it in `internal/cmd/segment.go::encodeInValues`, which suggests it is known internally.
- **Severity: medium.**

---

## 6. Cloning an environment re-buckets every percentage split and multivariate assignment (CERTAIN when composite hashing is on)

- **Innocent action:** `flagsmith environment clone Production Staging`.
- **Silent consequence:** the clone gets a new `api_key`, and the identity hash key is `"{env_api_key}_{identifier}"` when `use_identity_composite_key_for_hashing` is true (the default). Every % split segment and every MV split therefore assigns the same user to a different bucket in the clone.
- **Proof:** `api/environments/models.py::Environment.clone` (new `api_key` via `create_hash`), `api/util/engine_models/identities/models.py::get_hash_key`, `flag_engine/segments/evaluator.py::context_matches_condition` (PERCENTAGE_SPLIT) and `get_flag_result_from_context`.
- **Minimal repro:** evaluate the same identifier offline against both environments' documents and diff the variant and % split membership.
- **Known?** The docs mention that the composite key includes the environment, but not this clone consequence.
- **Severity: medium-high.** "It worked in staging" is meaningless for split-based behaviour.

---

## 7. A transient identity hashes differently from the persisted one, so `evaluate` can report a different variant than production (CERTAIN code path; legacy environments only)

- **Innocent action:** `flagsmith evaluate --identity user-1` (transient by default), or an SDK call with `transient=true`.
- **Silent consequence:** the transient `Identity` has no `pk`, so `get_hash_key` returns the identifier; the persisted row returns `str(id)`. On environments with `use_identity_composite_key_for_hashing=False`, the same user gets a different variant and % split bucket.
- **Proof:** `api/environments/sdk/services.py::_get_transient_identity`; `api/environments/identities/models.py::get_hash_key`; `flagsmith-cli/internal/cmd/evaluate.go::evaluateFlags`.
- **Minimal repro:** evaluate the same identifier with and without `--persist` on a legacy environment.
- **Known?** No evidence found.
- **Severity: medium.** The debugging command lies exactly when you are debugging bucketing.

---

## 8. Segment member counts and pages use a different engine than the SDK, with no identity in the context (SUSPECTED)

- **Innocent action:** open a segment's Identities tab, or call `GET …/segments/{id}/members/`, for a segment whose rules use `$.identity.identifier`, `$.identity.key`, or a legacy blank-property `% split`.
- **Silent consequence:** the count/page predicate is translated to SQL with an evaluation context carrying only `environment` (`EvaluationContext(environment={...})`), so identity-dependent conditions cannot match. The list shows fewer users (possibly none) than the SDK actually targets.
- **Proof:** `api/segment_membership/services.py::compute_segment_counts_for_project` / `get_segment_members_page` (context built without identity), `api/segments/views.py::SegmentViewSet.members`; Python side `flag_engine/segments/evaluator.py::context_matches_condition` (returns False when `context_value is None`).
- **Minimal repro:** a segment with a single rule `identifier IN "u1"`; the SDK matches `u1`, and the members page is empty.
- **Why SUSPECTED:** `flagsmith_sql_flag_engine` is not in this snapshot, so whether the translator substitutes the identity row's columns for `$.identity.*` cannot be verified here. The missing identity in the context is certain.
- **Known?** No evidence found.
- **Severity: medium.**

---

## Runners-up (not in the top 8)

- **Client-side key silently drops traits (CERTAIN).** `api/environments/sdk/serializers.py::IdentifyWithTraitsSerializer.validate_traits` returns `[]` when `trait_persistence_allowed` is false. The segment then matches in dev but never in production. Severity: medium-high.
- **Edge vs Core hash key (SUSPECTED).** `IdentityModel.get_hash_key` falls back to the identifier when `django_id` is absent, and Dynamo-created identities have none, so the same user hashes on the identifier on Edge but on the row id on Core.
- **`use_identity_composite_key_for_hashing` toggle (CERTAIN, documented).** It re-buckets every % split and MV assignment; the docs do warn about this (`docs/.../environment-settings.md`).
- **Duplicate override priorities (SUSPECTED).** The engine's tie-break is "first seen" (`_wins_over`), while the ORM tie-break goes through `FeatureState.__gt__` / `FeatureSegment.__lt__`. Legacy writes can leave ties (`features/feature_segments/services.py::renumber_tied_segment_overrides` exists precisely because of that), and the two paths may pick different winners.