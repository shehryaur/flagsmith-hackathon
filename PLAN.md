# PLAN.md (revision 3)

**Project:** **Condition**: a Flagsmith segment engineer that refuses to fool you.
**Event:** Toggle Wars: The Flagsmith Experimentation Hackathon (deadline **Sun Nov 29, 20:00 IST = 06:30 PST**)
**Tracks:** 03 (built on open-source, self-hosted Flagsmith) as the main track, plus 02 (agent with human approval) and 04 (agentskills.io skill on the Flagsmith CLI)
**Status:** design final, nothing built. Written Sat Nov 28 00:50 PST, corrected after SubQ's turn-5 adversarial review of this file, following four earlier review rounds with SubQ `subq-savant-1.4` (full Flagsmith source in context each time) and code/engine verification by Claude. Transcripts in `research/`.

---

## 0. The pitch (what a judge reads in 15 seconds)

> Point Condition at a real Flagsmith experiment. It engineers candidate segments (who should get which variant), tests every one on held-out customers it never saw, and **refuses the ones that don't hold up, showing the number that killed them**. For the survivors, it runs Flagsmith's own engine over every user before writing anything, catching what Flagsmith won't tell you: users silently reshuffled out of a running test, conditions that can never match, and rules your server and your Node SDK disagree on. A human approves the survivors; it applies them through the `flagsmith` CLI. Most targeting tools show you the in-sample win. This one shows you why it usually isn't real.

---

## 1. How we got here (short)

| Revision | Idea | Why it changed |
|---|---|---|
| 1 | Compile personas + a policy into segments with a decision tree | Segments without overrides do nothing; with yes/no labels, collisions can't change results; depth 2 doesn't force splits; inducing rules you already have is worse than writing them. |
| 2 | Test harness: personas vs. policy code through Flagsmith's engine | Real but small pain, low wow. |
| User's original | AI-made segments, then simulated personas, then RL optimises segments | Simulation rewards whatever you programmed, so RL learns the simulator. On **real** randomized data, engineered segments overfit: **+49.5% in-sample, −3.3% held-out** (237 cells, 20 splits, Hillstrom). |
| **3 (this)** | **Engineer segments from real experiment data, vet them honestly, block unsafe deploys, human approves** | Keeps the user's vision (the machine does the segment engineering) and makes it trustworthy. The moat is the refusal and the Flagsmith-specific safety findings, not the AI. |

Full critique history: `research/subq-turn1-plan-review.md` … `subq-turn4-product-critique.md`.

---

## 2. Verified facts the product is built on

Each fact was **executed** with `flagsmith-flag-engine` (scripts in `scripts/findings/`), checked by **code** in fresh clones (2026-11-27), or **measured** on real data. Nothing here is a model's guess.

### 2.1 Real data (measured)

Dataset: **Hillstrom MineThatData E-Mail Analytics** (64,000 real customers, randomly assigned to Men's email / Women's email / No email; traits `recency, history_segment, history, mens, womens, zip_code, newbie, channel`; outcomes `visit, conversion, spend`). Download: `http://www.minethatdata.com/Kevin_Hillstrom_MineThatData_E-MailAnalytics_DataMiningChallenge_2008.03.20.csv` (4 MB).

| Measurement | Result |
|---|---|
| Fine segmentation (237 cells), 20 train/test splits, spend | in-sample **+49.5%**, held-out **−3.3%** (range −17.5% to +13.6%) |
| Coarser targeting vs. "send everyone the best email" | visit −0.1% to +1.2%; conversion −4.1% to 0%; spend −2.3% to +5.5%: noise |
| **Real effect:** Women's email visit uplift vs. no email | **+0.0731** (95% CI +0.064 to +0.082, n=11,765) for past women's buyers vs. **+0.0111** (CI +0.002 to +0.020, n=9,622) for others |
| Consequence, **within the Women's campaign** | Sending the Women's email only to `womens == 1` (nothing to others) keeps ~89% of its visit lift with ~45% fewer sends; beats "Women's email to all" whenever a send costs more than ~0.011 visits |
| **Full policies, all 64,000 (visit rate)** | all Men's **0.1828** · Men's buyers→M else W 0.1842 · Women's buyers→W else M 0.1776 · random M/W 0.1671 · all Women's 0.1514 |
| Targeted (`womens==1`→W, else M) vs **all Men's** | **−0.0052** (95% CI −0.0107 to +0.0003): **does not win** |
| Targeted vs a random Men's/Women's split | +0.0105 (CI +0.0070 to +0.0140): wins only if both campaigns must go out |

**Honest reading:** on Hillstrom the correct global answer is "send everyone the Men's email; don't segment". A segment survives only for a narrower, real decision: *given we're running the Women's campaign, who should get it?* The demo must state the decision context up front. Condition saying "don't segment" on the global question is the product working, not failing.

### 2.2 Flagsmith behaviour that Gate B checks

| # | Innocent action | Silent consequence | Evidence |
|---|---|---|---|
| F1 | Add a segment override carrying the **same** 50/50 variants | **49.5%** of users moved into it switch variant (2,476 / 5,000); experiment analysis quarantines them as "excluded identities", with nothing pointing to the cause | Executed (`f1_rebucket.py`). Variant hash = `[feature-context key, identity key]` (engine `get_flag_result_from_context`); the key is the feature state's `mv_hashing_seed` in Core (`api/evaluation/mappers.py`), `django_id`/`featurestate_uuid` from the SDK document. Each override is its own feature state, hence its own seed. Quarantine: `results_query.py::exposures_cte`; docs `statistics.md` show the excluded count. No GitHub issue found. **Must be reproduced on a live instance (build step 2).** |
| F2 | Condition `email REGEX "@acme\.com$"` | Server (Python, anchored `re.match`) says **no**; Node says **yes** | Executed: Python engine False; Node's engine expression (`str.match(new RegExp(v))`) True. Go `regexp.Match`, Java `find()`, .NET `Regex.Match`, Ruby `match?`, PHP `preg_match("/{v}/")` are unanchored **per source, not executed here**. Known: flagsmith-engine#207 (open). |
| F3 | Trait `"0012345"` with `IN "0012345"` or `REGEX "^00"` | **Never matches**: numeric-looking strings become numbers | Executed (`f4_f5_coercion.py`); engine `map_any_value_to_context_value` |
| F4 | `IN` condition posted as a JSON list via the raw API | Stored as `"['US', 'CA']"`, matches nobody | Executed; `segments/serializers.py::ConditionSerializer.to_internal_value` (`str(value)`); engine `_parse_in_values_str`. The CLI works around it. |
| F5 | Bool trait with `IN "true,True"` | Never matches (bool isn't cast for `IN`) | Executed (`engine_semantics_check.py`) |
| F6 | Version condition `>= "3.2.0"` without `:semver` | String comparison: `"3.10.0" < "3.2.0"` | Executed |
| F7 | Add a segment override to a multivariate flag without sending variants | The A/B split silently stops for that segment (fixed value) | Code: `api/features/models.py::create_multivariate_feature_state_values` skips segment/identity states; engine only splits when `variants` exist |
| F8 | Start an experiment | Everyone outside the rollout goes to control; **docs say they "keep the flag's normal behaviour"** | Code: `api/experimentation/services.py::_reset_default_allocations_to_control` vs `docs/docs/experimentation/create-an-experiment.md` |
| F9 | Clone Production → Staging | Every % split and variant assignment reshuffles (new API key in the composite hash key, on by default) | Code: `Environment.clone`, `use_identity_composite_key_for_hashing` default True, `get_hash_key` |
| F10 | Target a cohort and use local evaluation | Cohort membership is a system trait, stripped from the SDK document: never matches locally, matches remotely | Code: `api/util/mappers/sdk.py::SDK_DOCUMENT_EXCLUDE` |
| F11 | Trust the sample-ratio-mismatch (SRM) warning on a rollout experiment | SRM compares against the **environment default** split, not the rollout's; the code's own TODO says so | Code: `api/experimentation/services.py::_expected_variant_shares` |

Also verified: segment limits (depth 2, 100 conditions, 1000-char values, 500 segments/project, 2000 overrides/env); `MAX_AUDIENCE_SEGMENTS = 1`; display floors of 50 identities / 5 conversions per variant (`_infer_treatment`); a completed experiment can't be restarted (`VALID_STATUS_TRANSITIONS[COMPLETED] = set()`); SDK events must be ≤10 days old and after 2020 (`MAX_EVENT_AGE_DAYS`, `validate_timestamp`); `evaluate` is transient unless `--persist`, and **with traits but no `--identity` it evaluates a derived anonymous identifier** (`environments/sdk/services.py::get_transient_identifier`), so parity checks must pass `--identity`; `reason` names the winning segment **only when no multivariate variant is selected** (otherwise `SPLIT; weight=…`); the official Python SDK maps the environment document to an engine context (`flagsmith.mappers.map_environment_document_to_context`).

---

## 3. The product

### 3.1 One pipeline, one report card

```
condition run --experiment <id|file> --objective "visit - 0.02*sent" --min-effect 0.01
```

Every candidate becomes one row; that's the whole UI:

| Candidate | Source | Held-out gain (95% CI) | Data enough? | Flagsmith safety | Verdict |
|---|---|---|---|---|---|
| `womens == 1 → Womens email` | search | measured | yes | clean | **PASS** |
| 237-cell tree | search | measured (expected ≈ negative) | — | — | **REFUSED: no held-out gain** |
| "Mobile users prefer…" | LLM | measured | no: needs n=… | — | **REFUSED: not enough data (≈N more days)** |
| any | — | — | — | re-buckets X users in running test | **BLOCKED: unsafe deploy** |

`PASS` rows go to the human. Everything else shows the number that killed it. **Refusal is the product.**

### 3.2 Stages

1. **Ingest.** Read per-identity exposures (`$flag_exposure`: identifier, feature, value, traits) and metric events from Flagsmith's own events table (`SDKExperimentationEvent`, self-hosted Postgres) or a file export. Known propensities (the split weights) come from the experiment.
2. **Pre-register.** Write `{seed, train_ids, test_ids, objective, min_effect}` to `run/prereg.json` **before** any search. Shown in the video. The test set is used once.
3. **Generate candidates** (two sources, same gates):
   - **Search:** decision lists / depth-limited uplift trees whose shape equals Flagsmith's model (ordered overrides, first match wins, one DNF segment per audience, ≤100 conditions).
   - **LLM (optional):** reads the trait schema and experiment description, writes `{name, rationale, conditions}`. Its rows are tested like any other; the report shows how many survived. No privileged path.
4. **Gate A: is the gain real?**
   - **Candidates are complete policies**, not subgroups: every candidate assigns a variant to *everyone* and is compared against stated baselines (best single arm, current config). A subgroup effect alone never passes.
   - **The decision context is declared** in `prereg.json`, e.g. "global: which email per customer" or "campaign: who gets the Women's email, cost c per send".
   - **Propensity** = rollout % × variant weight × audience match, taken from the experiment config at exposure time (Hillstrom: 1/3 each).
   - Held-out IPS / doubly-robust estimate on the frozen test set. **The candidate set is frozen before the test set is touched**, so the multiplicity correction (Holm) is valid. Neither search nor LLM ever sees test rows.
   - **Primary outcome binary** (visit/conversion); spend is secondary with bootstrap CIs (heavy-tailed).
   - **Power check:** `n ≈ 16·p(1−p)/δ²` per arm is a two-arm, 80%-power approximation, used only as a floor. The real check is simulation-based for the actual design (k arms, IPS variance). Output `NOT ENOUGH DATA` with n required and a wait estimate.
   - **Two systems, labelled:** Flagsmith's `stats.py` (Bayesian credible intervals, chance to win) is shown for per-variant numbers so they match the dashboard; Gate A verdicts are frequentist and labelled as such. Never mixed in one column.
   - The most common honest verdicts are expected to be "don't segment" or "not enough data". On Hillstrom's global question the expected verdict is **"ship Men's email to everyone"** (§2.1).
5. **Compile.** PASS policy → exactly one segment (DNF) + override(s), respecting every limit. Lint F3–F6 on the compiled rules.
6. **Gate B: is it safe to deploy? (blocking)** Pull `flagsmith environment document` (rules, overrides; identity overrides only if `use_identity_overrides_in_local_eval` is on) **plus the identity population and traits from the Admin API / DB** (the document doesn't carry identities). Run the official engine over the population before vs. after. Report flips, re-bucketing in running experiments (F1), dead/never-matching conditions (F3–F6), split stops (F7), cross-SDK divergence (F2), local-eval blindness (F10), limits. **Exit non-zero** on re-bucketing a running experiment unless `--allow-rebucket <experiment>` is passed.
   - **Reconcile with Flagsmith's own UI:** predict the change in the experiment's "excluded identities" count, then show Flagsmith's results page moving by exactly that number when the change is applied, and back when it's rolled back. This closes the loop with a number Flagsmith already shows but can't explain. (Highest-impact demo moment, suggested by SubQ turn 5.)
7. **Human approval.** Diff + impact table + `[y/N]` (`--yes` exists, off by default). Approval is saved as `run/approved_plan.json`; nothing writes without it.
8. **Apply** via the CLI: `flagsmith segment create/update --rules @…`, `flagsmith flag update <f> --segment <s> --value … --priority N --yes`, `flagsmith flag reorder … --yes`. Then re-pull, re-run Gate B (expect clean), and a live parity sample: N identities through `flagsmith evaluate --identity <id> --trait … --json` must equal the offline engine (value, variant; `reason` only for fixed-value overrides). If change requests are enabled, CLI writes fail with `ErrWorkflowGated` (`flagsmith-cli/internal/api/client.go`); the demo environment keeps them off.
9. **Confirm with a holdout (optional, live data only).** A **new experiment on a dedicated flag**, audience = the PASS segment, 50/50 old vs. new; its control arm is the holdout. Not a % split segment on the same flag: that re-buckets itself (F1). Warn about F8 when starting it.

### 3.3 Deploy rules (so we don't commit the bugs we detect)

- **Never write overrides on a flag with a running experiment.** Deploy after the experiment is completed, as **fixed-value** overrides (no variants means no *variant* hashing), or on a separate boolean gate flag. Compiled segments must not contain `PERCENTAGE_SPLIT` conditions unless intended: those still hash `[segment_key, identity_key]`.
- If an override on a multivariate flag is unavoidable, send explicit `variants` (fixes F7) and report the F1 re-bucketing count. The tool prints both options and refuses the second unless forced.
- The tool shows itself refusing its own first deploy plan in the demo.

### 3.4 Where AI is and isn't

- **Is:** optional candidate generator; the coding agent driving the skill (runs `condition`, reads `--json`, explains, stops for approval).
- **Isn't:** labels, effect estimates, verdicts, or safety checks. Those are randomized data + statistics + Flagsmith's engine. CI greps `src/condition/` for model calls.
- **Cost:** the core is local, deterministic code (20,000 engine evaluations take seconds). Agent use is a few small calls per run; `--json`/`--jq` keeps payloads small (measured for Track 04).

### 3.5 Honesty rules for the demo

- Hillstrom is **real 2008 customer data**, **replayed** into a real self-hosted Flagsmith with timestamps moved to now (the events API rejects events older than 10 days). Said on screen.
- **Learning** uses the full logged data with the real arms (propensity 1/3 each). Rejection-sampling replay (keep a row only when Flagsmith's own hash picks the logged arm) is used **only** to show "what Flagsmith would have served", and is labelled so.
- Every number in the video is computed in the recording run. No illustrative figures.

---

## 4. Architecture

```
Flagsmith (self-hosted, docker compose)
  ├─ events table: $flag_exposure + metrics  ──►  ingest.py
  └─ environment document (CLI)               ──►  harness.py (official SDK mappers + flag_engine)
                                                       │
prereg.py ─► candidates.py (search | llm) ─► gate_a.py (IPS, CI, multiplicity, power)
                                                       │ PASS
                                     compile.py (DNF, limits, lint F3–F6)
                                                       │
                                     gate_b.py (population before/after: flips, F1, F7, F2, F10)
                                                       │ clean
                                     approve.py ([y/N] → approved_plan.json)
                                                       │
                                     apply.py (flagsmith CLI) ─► verify.py (re-audit + live parity)
                                                       │
                                     report.py (report card: table, JSON, markdown)
```

| Module | Notes |
|---|---|
| `ingest.py` | Postgres query on `SDKExperimentationEvent` (self-hosted) or CSV; dedupe and quarantine exactly like `exposures_cte` |
| `replay.py` | Hillstrom → identities with traits + exposures + metric events via the SDK API / events endpoint, re-timestamped |
| `harness.py` | ~20 lines on `flagsmith.mappers` + `flag_engine.engine.get_evaluation_result`; returns value, variant, reason, matched segments |
| `gate_a.py` | IPS/DR estimates, CIs, Holm/BH correction, power and wait estimate; imports `stats.py` math where usable |
| `gate_b.py` | Diff runner + checks F1–F7, F10; F2 compares Python semantics against SDK regex behaviour documented from source (labelled "from source, not executed" unless that SDK is actually run) |
| `apply.py` | Only calls the CLI; refuses without `approved_plan.json` |
| `skills/condition/SKILL.md` | Agent workflow: run → read report JSON → explain → **stop for approval** → apply → verify |

---

## 5. Build order (core first; each step demoable on its own)

| Step | Deliverable | Done when |
|---|---|---|
| 0 | Install OrbStack + `flagsmith` CLI; `docker compose up` (repo's `docker-compose.yml`, `EXPERIMENTATION_ENABLED: 'true'`); admin user; `flagsmith login --api-url http://localhost:8000`; host-scoped key `FLAGSMITH_API_KEY_localhost_8000`. **Create the warehouse connection to the Flagsmith database** (`POST /api/v1/environments/<key>/warehouse-connections/` via `flagsmith api`, or the UI). Self-hosted doesn't auto-create it (`ensure_flagsmith_warehouse_connection` is SaaS-only), and without it the events endpoint returns 404. Change requests off. | `flagsmith auth status` OK; a test event lands in `SDKExperimentationEvent` |
| 1 | `harness.py` + live parity | offline engine == `evaluate --identity … --json` for 50 identities |
| 2 | `gate_b.py` on hand-made changes (F1, F3–F7) | each finding reproduces on the local instance, not just the engine; drop any that don't |
| 3 | `replay.py`: Hillstrom into Flagsmith. Order matters: create the flag (3 variants) and the experiment + metrics via `flagsmith api` (the CLI has no experiment/metric/warehouse commands), **start the experiment first**, then post exposures/events timestamped after `started_at` (exposure windows start there) and within 10 days. Identities: no bulk endpoint; seed via DB fixture or throttled Admin API (`USER_THROTTLE_RATE`). Event batches ≤2 MiB; `$flag_exposure` needs `feature_name`. | Flagsmith's experiment results page shows the three arms, and the visit rates match §2.1 |
| 4 | `ingest.py` + `prereg.py` + `gate_a.py` | reproduces §2.1 numbers from Flagsmith's own tables |
| 5 | `candidates.py` (search; LLM optional) + `compile.py` + report card | report card rows: overfit tree refused, `womens == 1` passes |
| 6 | `approve.py` + `apply.py` + `verify.py` | approved survivor applied via CLI; re-audit clean; parity holds |
| 7 | `SKILL.md` + token measurements | agent completes a full run with one approval pause; token table measured |
| 8 | README + video | §6 recorded with live numbers |

If time runs short, ship 0–2 + 6–7 as a "safety gate for any Flagsmith change" (stands alone), then add 3–5.

---

## 6. Demo video (2:30, all numbers computed live)

| Time | Screen | Line |
|---|---|---|
| 0:00–0:15 | Self-hosted Flagsmith: 64,000 identities with real traits; experiment with 3 email variants | "A real experiment: 64,000 customers randomly assigned three emails. Real 2008 data, replayed into Flagsmith today." |
| 0:15–0:40 | `condition run --context global` → report card; the 237-cell tree: in-sample vs. held-out; verdict "ship Men's email to everyone" | "The best-looking segmentation wins big on the data it learned from. On customers it never saw, it loses. The honest answer: don't segment. Send everyone the Men's email." |
| 0:40–1:00 | The LLM's segments: refused (no gain / not enough data, with n required) | "The AI had ideas too. Same test, no exceptions." |
| 1:00–1:15 | `condition run --context "womens-campaign, cost per send"` → `womens == 1` passes with CI and send savings | "A narrower question: we're running the Women's campaign anyway, so who should get it? Here a segment is real: most of the lift, far fewer emails." |
| 1:15–1:40 | First deploy plan: override on the running experiment's flag → Gate B: N users reshuffled, split would stop; BLOCKED; tool proposes the safe deploy | "Before writing anything, it ran Flagsmith's own engine on every customer. Its own first plan would have broken the experiment. Blocked." |
| 1:40–1:55 | Bonus findings on the project: `"0012345"` never matches; regex server ≠ Node | "Same pass: a rule that can never match, and one your server and your app disagree on." |
| 1:55–2:15 | `[y/N]` → `y`; real CLI writes; re-audit clean; 50/50 live parity | "A human approves. Written through the CLI. Offline equals the live API." |
| 2:15–2:30 | Report card summary; SKILL.md; token table | "It refuses more than it ships. That's the point." |

---

## 7. Submission checklist

- [ ] Public repo (checked logged-out), MIT
- [ ] README: pitch, delete-Flagsmith argument, quickstart (`docker compose up`, replay, `condition run`), the report card, **where AI is and isn't**, the findings table with repro scripts, honest limitations (replayed data, SDK regex semantics read from source unless executed)
- [ ] `scripts/findings/*` reproduce every **executed** finding (currently F1–F6) with one command each; code-only findings (F7–F11) get a live-instance repro or are marked "from code"
- [ ] Video 2–3 min, linked
- [ ] No secrets in history; `.env.example`
- [ ] `uv run pytest` green from clean clone
- [ ] SKILL.md + measured token table
- [ ] Tracks: 03 + 02 + 04
- [ ] Optional: file upstream issues for F1, F8, F11 with repros (credibility, and real impact)

---

## 8. Risks

| Risk | Mitigation |
|---|---|
| Replaying 64k identities + events into local Flagsmith is slow or hits validation limits | Batch via the events endpoint; sample 20k if needed (state it); fall back to reading a CSV export for Gate A while still using Flagsmith for Gate B |
| Gate A finds **no** survivor on the chosen objective | Objective with send cost is pre-registered; the `womens == 1` effect has non-overlapping CIs. If it still fails, the demo is "everything refused", which is honest but flatter |
| Offline engine ≠ live server | Step 1 parity before anything else |
| F1 or F7 behave differently on the live server than in the engine | Step 2 reproduces them on the instance; drop any that don't |
| Judges see "uplift library + Flagsmith client" | Lead with Gate B (Flagsmith-only), the deploy refusal, and Flagsmith's own tables as the data source |
| Statistics mistakes recreate the illusion we criticise | Pre-registration, one-shot test set, multiplicity correction, unit tests against known Hillstrom numbers |

---

## 9. Graveyard (one line each)

ToggleGate (Flagsmith already has code refs + MCP) · LiteLLM router (on-label, unprovable) · FlagBreaker / QuotaMesh (theatre) · ZeroDB (Enterprise/ClickHouse-gated) · Attest (plaintext webhook secrets) · Skeptic (throttled, substitutable) · Witness (models the engine instead of running it) · Precedence Autopsy (`reason` already exists) · persona simulation + RL (rewards the simulator) · rev 1 compiler · rev 2 harness alone (real, small). SubQ's other candidates: SDK conformance fuzzer (high ceiling, may find only #207), membership drift (ClickHouse setup, may find nothing), rules runtime (not Flagsmith's job).
