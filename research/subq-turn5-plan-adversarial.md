## 1. Factual errors / overclaims about Flagsmith

- **§2.2: "`reason` names the winning segment."** Overclaim. `flag_engine/segments/evaluator.py::get_flag_result_from_context` overwrites the reason with `SPLIT; weight=<w>` when a multivariate variant is selected. It names the segment only when no variant wins.
- **§2.2 F2 table.** It lists Node, Go, Java, .NET, Ruby and PHP as unanchored. Only the Python engine is in this snapshot (`_evaluate_regex` uses `re.compile(...).match`); the plan itself only claims Python executed and Node expression executed. Mark the rest "from source, not executed here" or drop them.
- **§2.2 F1: "Variant hash = [feature_state key, identity key]."** Loose. In Core, the feature-context key is `str(value_source.mv_hashing_seed)` (`api/evaluation/mappers.py::map_feature_state_to_feature_context`); for edge states it is `django_id` or `featurestate_uuid` (`map_engine_feature_state_to_feature_context`).
- **§3.2 stage 6: "Pull `flagsmith environment document`; run the engine over the whole population."** The document is per environment and only carries identity overrides when `use_identity_overrides_in_local_eval` is on (`api/util/mappers/sdk.py`); it does not carry edge identities stored in DynamoDB. "Whole population" needs identities and traits from the Admin API or DB.
- **§3.2 stage 8: parity on "value and reason."** For multivariate flags the reason is `SPLIT; weight=...`, not the segment name; and `evaluate` with traits but no identity evaluates a *derived anonymous* identifier (`api/environments/sdk/services.py::get_transient_identifier`), not your offline identity.
- **§3.3: "fixed-value overrides (no variants means no hashing and no reshuffle)."** Partly. No *variant* hashing, yes. But a segment containing a `% split` still hashes `[segment_key, identity_key]` (`flag_engine/segments/evaluator.py::context_matches_condition`), and the override changes those users to a fixed value.
- **§7: "`scripts/findings/*` reproduce F1–F6."** Inconsistent with the F1–F11 table.

## 2. Gate A statistical weak spots

- **The PASS row is not a policy.** `womens == 1 → Womens email` does not say what everyone else gets. Against "best single arm = Mens", the measured subgroup effect (+0.0731 for Womens vs no email) does not establish a win: the plan itself says Mens lifts both groups (+0.083 / +0.069). A complete assignment and a baseline are required.
- **Propensity is underspecified.** "Split weights come from the experiment" ignores rollout percentage, audience matching and control remainder. For IPS on Flagsmith exposures, the assignment probability is rollout × variant weight × segment match.
- **The power formula is too narrow.** `16·p(1−p)/δ²` is a two-arm, single-comparison, 80%-power approximation. It does not cover three arms, many candidates, continuous spend, or IPS variance.
- **Multiplicity is applied to adaptively generated candidates.** If search or an LLM sees the test set, Holm/BH is invalid. Pre-registration helps only if the candidate set is frozen before test use.
- **Mixing inference systems.** `stats.py::compare_to_control` returns Bayesian credible intervals and `chance_to_win`; IPS gives frequentist estimates. Do not put both in one column without labels.
- **Spend is heavy-tailed.** Normal-approximation CIs on spend will be poor; visit (binary) is the safer primary outcome.
- **The live holdout is sequential.** Re-checking as events arrive needs always-valid inference; nothing in Gate A provides it.

## 3. Build-order failures on a real self-hosted instance

- **No warehouse connection is created.** `SDKExperimentationEventsView.post` stores events only when the environment's warehouse config is the Flagsmith database (`api/experimentation/views.py`; `warehouses/postgres.py::is_flagsmith_database_config`). On self-hosted, `ensure_flagsmith_warehouse_connection` is a no-op (SaaS only, `services.py`), so step 0/3 must create it via `POST /api/v1/environments/<key>/warehouse-connections/` or the UI.
- **The CLI cannot create experiments, metrics or warehouse connections.** There are no such commands in `flagsmith-cli/internal/cmd`; use `flagsmith api` or the dashboard.
- **Event ordering.** Exposures are computed from `experiment.started_at` (`experimentation/tasks.py`). Start the experiment first, then replay events timestamped after it. Otherwise the replay is invisible.
- **64k identities.** The CLI has no bulk identity create; SDK identity POST is one identifier per call. Use the Admin API/DB fixture and account for the Management API throttle (`USER_THROTTLE_RATE`, docs/system-limits).
- **Event limits.** Batches are capped at 2 MiB, events must be ≤10 days old and after 2020, and `$flag_exposure` requires `feature_name` (`experimentation/constants.py`, `sdk_events.py::validate_timestamp`).
- **Change requests block the apply step.** If workflows are enabled, `flag update` returns `ErrWorkflowGated` (`internal/api/client.go`) and the CLI write fails.

## 4. Single highest-impact change

**Make Gate B reconcile its re-bucketing count with Flagsmith's own "excluded identities" figure on the experiment results page, and show the two numbers equal before and after your change.** That turns an offline analysis into a closed loop with the product's own UI: the excluded count rises when you add the override, and returns to baseline when you roll it back. It is the one moment a Flagsmith engineer would say "that explains a number we already show".