## Audit: `condition` evals

No MUST-FIX. Nine issues, all in how results are *counted or described*, not in the statistics.

**1. SHOULD-FIX - `src/condition/evals.py`, `run_gate_a_eval` (the `ok = cin >= CORRECT_IN and cout <= CORRECT_OUT` line).**
In the `channel == Web -> womens` world, Condition shipped in 18/20 trials and every shipped policy had a *positive* held-out gain (mean +0.0120, min +0.0094, CI lower bound > 0 in the examples), yet all 18 are scored wrong because they do not isolate the planted segment. The scenario's own expected gain for the "correct" policy is only ~+0.0089, so the pre-existing womens-buyer effect is larger than the planted one and Gate A is rewarded for finding it. "Detection rate 0.0" therefore reads as "shipped nothing real", which is false.
*Fix:* add a second counter `shipped_positive_held_out` (shipped and `held_out_gain > 0`) beside `correct`, and either raise `delta` until the planted cell dominates (e.g. +0.15) or rename the metric to `planted_segment_recovery`. Wording for `truth`: "correct = recovers the planted segment; a different real gain is reported separately as a real win, not as a detection".

**2. SHOULD-FIX - `src/condition/evals.py`, `run_gate_b_eval` (`users_at_risk`, `users_protected`).**
Both sum `users_affected` over cases (F12 42,714 + F1 23,294 + F7 23,362 + F4 35,224 + F5 35,182 + BOOL_EQUAL 64,000 + ... = 248,168). The same 64,000 users are counted in many cases, and because every harmful case is caught the two numbers are equal by construction, so "users protected 248,168 of 248,168 at risk" is not a distinct-user claim.
*Fix:* compute the union of identifiers per case (`harness.evaluate_population` already returns them) and report distinct users, or rename to `case_user_sum` and print "sum over 10 cases; a user can appear in several cases".

**3. SHOULD-FIX - `src/condition/evals.py`, `coverage` and the 80/20 rule.**
In the `womens == true` world, the shipped policy "mens buyers -> mens, else womens" scores in = 0.817, out = 0.000 and is counted correct in 17/20 trials, although it never targets the planted segment; it clears 0.8 by 1.7pp only because of the mens/womens trait overlap. A slightly different overlap would turn 20/20 into 0/20.
*Fix:* require a margin, e.g. `cin >= CORRECT_IN and cout <= CORRECT_OUT and cin - cout >= 0.60`, or calibrate against the best policy that ignores the planted arm.

**4. NIT - `src/condition/evals.py`, `run_gate_a_eval`, null scenario.**
"Every targeting policy has exactly the same true value" holds only if `cost_per_send == 0`; with a positive send cost a policy that serves control is genuinely better, so a ship would not be a fake win. The current data must have zero cost (the naive workflow ships in every null trial), but this is never asserted.
*Fix:* record `cost_per_send` in the scenario and state the claim holds only at zero send cost (or compare policies at equal sent rate).

**5. NIT - `src/condition/evals.py`, `run_case`, `flagsmith_alone`.**
`{"accepted": True, "warned": False}` is hardcoded for every case, so `summary.flagsmith_alone_warned: 0` is definitional, not a measurement.
*Fix:* set `accepted` to `None`/"assumed" when `evidence == "code+engine"`, and drop the summary count or label it "by construction".

**6. NIT - `src/condition/evals.py`, `run_case`, `affected` for `intent is None`.**
It compares only `(enabled, value)`, not the variant label. For F7 the variant label changes for 35,182 users but `users_affected` = 23,362 - and variant changes are exactly what creates excluded identities, per the F1 finding's own argument.
*Fix:* `affected = max(value_changed, variant_label_changed)`, or add `variant_label_changed` into the risk sum.

**7. NIT - `src/condition/evals.py`, `real_data_result`.**
It reads `run/global/report.json` from a run with `source: flagsmith-postgres`, while the eval population is `load_csv()`; if the DB and CSV differ the "real data" row is not the same units.
*Fix:* recompute on the eval's units (`split(units, 7)` + `run_gate_a`) or state that the DB is the same 64,000 rows.

**8. NIT - `src/condition/evals.py`, `run_gate_a_eval`, `examples`.**
Only the first `n_examples` trials are kept, so every snapshot shows seeds 7000-7004 - a deterministic, biased sample.
*Fix:* sample examples across trials, or include the worst trial (e.g. the largest naive fake gain).

**9. NIT - `src/condition/gate_b.py`, `_f2`, `_f10`, `_limits`.**
They scan the whole `doc_after`, not the changed segments, so a pre-existing REGEX/cohort/limit problem in an untouched segment is attributed to this change (and would count as a false alarm on a safe change). The base document happens to be clean here.
*Fix:* restrict to segments whose rules or feature states changed, or emit them as `info` with "pre-existing".

**Verdict:** The null world is genuinely zero-effect (at zero send cost), the planted ground truths are constructed correctly, the naive baseline is honest (search-only variant included, and it still ships 20/20 in the null), and Gate B's engine-computed truths are all caught with no false alarms - the necessary fixes are reporting ones: the planted "correct" rule counts real positive wins as misses, and `users_protected`/`users_at_risk` sum overlapping users.