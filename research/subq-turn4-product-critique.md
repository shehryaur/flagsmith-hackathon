## 1. Brutal critique of the product as stated

**What's wrong**

- **It is three products stapled together**: a learner (search + LLM), a statistics referee (Gate A), and a deploy-safety auditor (Gate B). Each is a project. The demo will be a tour of three half-things, and the judge's memory will be "there were some tables".
- **The learner is the weakest link and the loudest one.** Your own Hillstrom numbers say the expected verdict for fine-grained segmentation is *negative* held-out lift. The only real signal is a one-condition split. An "AI proposes segments" step whose best output is `womens == 1` is not a wow; it is a crosstab with extra steps.
- **The LLM proposal step is unfalsifiable theatre.** You cannot show the LLM helped, and a judge will ask "what does the model do that a grid search over 2 features doesn't". If the answer is "it names hypotheses", then it is a naming utility and should be priced as one.
- **Self-corruption is baked into the loop.** Deploying a learned segment as an override on the same multivariate flag triggers the very failure your Gate B is meant to catch: the override has no variants by default (`api/features/models.py::FeatureState.create_multivariate_feature_state_values` skips `feature_segment`/`identity` states, CERTAIN), and it re-buckets variants because the seed is per feature-state lineage (`mv_hashing_seed`, CERTAIN; you verified the 49.5% flip by execution). The tool would learn from an experiment, then break it.
- **"Live holdout" as a % split segment at priority 0 is wrong**: adding that override re-buckets the identities that enter it (F1), so they get quarantined by `api/experimentation/results_query.py::exposures_cte` (CERTAIN: an identity exposed to >1 distinct value is dropped), and your holdout is precisely the group you can no longer measure cleanly.
- **"Re-check as new events arrive"** has nowhere to come from at hackathon time, and you cannot restart a completed experiment: `api/experimentation/models.py::VALID_STATUS_TRANSITIONS[COMPLETED]` is empty (CERTAIN).
- **Hillstrom is not Flagsmith data.** Presenting it as a live loop is the "puppet show" the user forbade. It can be honest as a replay, but only if labelled on screen.

**What a Flagsmith engineer would attack first**

1. "This is an uplift-modelling library with a Flagsmith client." (Partly fair: the learning half does not need Flagsmith.)
2. "Your Gate B findings are our known issues." (F2 is flagsmith-engine#207; F1 you found yourself. Respond by making Gate B *blocking*, not reporting.)
3. "You redeployed the segment override without variants." (They'd spot it in 10 seconds.)
4. "You replayed old events through our SDK events endpoint with fake timestamps." (`api/experimentation/sdk_events.py::validate_timestamp`, CERTAIN.)

**What's fluff**: the LLM as proposer, the "RL updates" framing if it survives anywhere, the holdout-as-segment, three tracks at once.

---

## 2. Concrete improvements

1. **Make refusal the product, not the fallback.** Output is a verdict report per candidate: `PASS | FAIL(reason)`, saved as JSON. Demo shows 4 candidates, 3 refused. (Same shape as a test runner.)
2. **Demote the LLM to a hypothesis source that must pass identical gates.** It writes `{name, rationale, conditions}`; the tool tests it and prints `REFUSED: no held-out gain`. Its contribution is visible only as a rejected row.
3. **Gate B is blocking, not advisory.** If a change moves any identity to a different variant in a running experiment, exit non-zero unless `--allow-rebucket <experiment-id>` is given explicitly. Attribute the quarantine count to the change (your F1 correction: the number is visible, the cause is not).
4. **Never deploy onto the flag you learned from.** Deploy a boolean gate flag (no variants → no variant re-bucketing; `get_flag_result_from_context` only splits when `variants` exist, CERTAIN), or a dedicated experiment on a dedicated flag. Show the tool *refusing its own first idea* and proposing the gate.
5. **Add the cross-SDK divergence check to Gate B** and make it a first-class finding: for each condition in the compiled segment, evaluate under the Python engine (`_evaluate_regex` is `.match`, anchored) and under the documented per-SDK behaviour (unanchored in Go/Node/Java/Ruby, `/…/` wrapping in PHP). Mark unverified SDKs as "documented from source, not executed here". CERTAIN for the Python side; SUSPECTED for others unless you execute them.
6. **Reuse `stats.py::compare_to_control` and `srm_p_value` so your numbers speak the product's language**, then show where they break (see f).
7. **Pre-register the split.** Write `{seed, train_ids, test_ids}` to disk before running the search, and show it in the video. That is the difference between a result and a fishing trip.
8. **Compile the learned policy into exactly one segment.** `MAX_AUDIENCE_SEGMENTS = 1` (CERTAIN) forces it, and DNF fits depth 2 (verified): state this as a constraint you respect, not a limitation.

---

## 3. Answers to a–f

**a) Moat.** Agree. "AI proposes, human approves" is table stakes in 2026. Your moat is (i) the tool's willingness to say *no* with a number, and (ii) the Flagsmith-specific consequences nobody else knows about. The LLM should be the least-featured part; consider cutting it entirely and calling the hypothesis generator "candidate generators".

**b) Minimum sample.** The product's own floors are 50 identities and 5 conversions per variant (`api/experimentation/services.py::_infer_treatment`, CERTAIN). Those are floors for *display*, not for *decisions*. For a decision, use the standard power formula per arm, `n ≈ 16·p(1−p)/δ²` (arithmetic, not measured): at p≈0.18 (visit rate), detecting +1pp needs ≈23,600 per arm; +2pp needs ≈5,900; +5pp needs ≈940. Hillstrom's 64k total is only powered for large effects, which is exactly why the womens-buyer split (+0.073 vs +0.011) is detectable and a 1pp segment win is not. **Yes**: the most common output should be `NOT ENOUGH DATA`, with (i) the n required for the effect you declared worth caring about, (ii) the current n, and (iii) a date estimate from your recent exposure rate. That answer *is* the product's identity, and it is honest.

**c) Deploy without self-harm.** Rules, in order:
- Do not write an override on the experiment's multivariate flag. CERTAIN: override states get no MV values by default; CERTAIN: a new override is a new lineage seed → variant re-bucketing.
- Deploy a **boolean gate flag** (`checkout_v2_targeting`) that the application reads; the variant flag stays untouched. No variants ⇒ no variant re-bucketing. CERTAIN from `get_flag_result_from_context`.
- If you *must* write on the MV flag, send explicit `variants` for the override (supported: `api/features/future/services.py::_write_segment_override` → variant write) and report the re-bucketing count. That fixes #1, not F1.
- The tool should print both options and refuse the second unless forced.

**d) Holdout, and re-checking.** Recommended: **a new experiment on a dedicated flag**, audience = the learned segment (`MAX_AUDIENCE_SEGMENTS = 1` is satisfiable because DNF fits one segment), rollout = 50/50 control/treatment. The new experiment's control arm *is* the holdout, it is measured by the same machinery, and nothing re-buckets the old experiment. Warnings to surface: starting it zeroes the flag's default variant weights for everyone outside the rollout (`_reset_default_allocations_to_control`, CERTAIN; contradicts `docs/docs/experimentation/create-an-experiment.md`), so use a dedicated flag; a completed experiment cannot be restarted (`VALID_STATUS_TRANSITIONS`, CERTAIN); delete is refused while running (`delete_experiment`, CERTAIN). A % split segment serving the old behaviour is **not** a good holdout: it re-buckets and quarantines. Keep/rollback is then read off the new experiment's `results` payload.

**e) Replay honesty.** Split by purpose:
- **Learning:** use the full logged data with the real arms and known propensities (1/3 each). It is genuinely randomized, so IPS/DR is unbiased. Do **not** rejection-sample here: it discards ~2/3 of the data and changes the estimand.
- **Deployed-policy evaluation:** offline through the engine on the imported identities with the policy applied, plus a small live parity sample (`evaluate --json`) proving offline == server.
- **Runtime simulation / deploy verification:** rejection sampling (keep a row only when Flagsmith's hash picks the logged arm) is the honest way to show "what Flagsmith would have done", and should be labelled as such.
- Disclose the re-timestamping: the SDK events endpoint rejects events older than 10 days (`api/experimentation/constants.py::MAX_EVENT_AGE_DAYS`, `sdk_events.py::validate_timestamp`, CERTAIN).

**f) Reuse `stats.py`?** Use it, do not depend on it. It gives you `VariantStats(n, sum, sum_squares)` and `compare_to_control` (delta-method normal approximation; `chance_to_win = Φ(lift/SE)`), plus `srm_p_value`. Reuse it so your per-variant numbers match the dashboard exactly, then add what it lacks: sequential/always-valid inference (it does not correct for peeking), multiplicity across many candidate segments (your search tries hundreds), and expected loss instead of "chance to win". Also note a real defect you can cite: `_expected_variant_shares` reads the *environment default* allocations for SRM (its own TODO says it should read the rollout override), so SRM can be wrong in either direction. CERTAIN from the code.

---

## 4. Best 2.5-minute demo storyline

Every number tagged **[M]** was measured by you; **[X]** must be measured before recording; nothing else is stated.

| Time | Screen | Line |
|---|---|---|
| 0:00–0:15 | Real self-hosted Flagsmith, project `hillstrom-replay`, 64,000 identities with real traits, an experiment flag with 3 arms | "Real experiment: 64,000 customers, randomly assigned to three emails **[M real data]**. We imported it into Flagsmith; the outcomes are the real logged outcomes." |
| 0:15–0:40 | `segment-surgeon vet --policy search.json` → in-sample +49.5%, held-out −3.3% **[M]** | "The best-looking segmentation gains fifty percent in-sample. On customers it never saw, it loses. Most targeting tools would show you the first row." |
| 0:40–1:05 | `learn`: one condition `womens == 1`, +0.0731 [+0.064,+0.082] n=11,765 vs +0.0111 [+0.002,+0.020] n=9,622 **[M]**; multiplicity-adjusted verdict | "One real effect survives. One condition, most of the lift, far fewer sends. Everything else was refused." |
| 1:05–1:35 | `deploy --dry-run`: engine over 64k → **[X]** identities move variant although weights unchanged; `bool IN` condition matches 0 ever; `REGEX @acme\.com$` true on server, false in Node | "Before writing anything: this override would re-bucket **[X]** users in your running test, this condition can never match, and this regex disagrees between SDKs. The tool refuses its own first deploy and proposes a boolean gate instead." |
| 1:35–1:55 | Human types `y`; real `flagsmith segment create`, `flag update --segment --yes`; re-run audit → 0 findings | "Approved, written through the CLI, re-audited clean." |
| 1:55–2:15 | New experiment, audience = the segment, 50/50; **[X]** parity: 50 identities offline vs `evaluate` | "The holdout is the new experiment's control arm, not a segment that would re-bucket itself. Offline equals the live API for 50/50 identities." |
| 2:15–2:30 | The report card: 4 candidates, 3 refused | "It refuses more than it ships. That's the product." |

---

## 5. Pitch (15-second read)

> **Flagsmith segment engineer that refuses to fool you.** Point it at a real experiment. It learns the few segments that survive a pre-registered held-out test, refuses the rest with the number that killed them, then checks the survivors against Flagsmith's own engine before writing: who flips, who gets silently re-bucketed out of your running test, which conditions can never match, and which regex means something different in the server than in your Node SDK. You approve the survivors; it applies them through the CLI and keeps a clean holdout. Most targeting tools show you the in-sample win. This one shows you why it isn't real.