# Condition

**A Flagsmith segment engineer that refuses to fool you.** Built on self-hosted open-source Flagsmith for *Toggle Wars* (Track 03, plus 02 and 04).

Point Condition at a real Flagsmith experiment. It engineers candidate segments (who should get which variant), tests every one on held-out customers it never saw, and **refuses the ones that don't hold up, showing the number that killed them**. Before writing anything, it runs **Flagsmith's own engine over every user** and blocks changes that would silently break things: users reshuffled out of a running test, rules that can never match, the server and an SDK disagreeing. A human approves; it applies through the `flagsmith` CLI, verifies against the live API, and can roll back exactly what it wrote.

> Most targeting tools show you the in-sample win. This one shows you why it usually isn't real. **It refuses more than it ships.**

---

## 1. The headline result (live, reproducible)

Gate B predicts how many users a change will push out of a running experiment. Flagsmith's own results page then shows exactly that number as **"excluded identities"**:

| Run (throwaway experiment, override with identical 50/50 variants) | Gate B predicted | Flagsmith `excluded_identities` |
|---|---:|---:|
| 1 | 577 | **577** |
| 2 | 553 | **553** |
| 3 | 563 | **563** |
| 4 (next day, dashboard session) | 567 | **567** |
| 5 | 551 | **551** |

5 of 5 live runs exact. Flagsmith shows that number but can't explain it. Condition predicts it before you click save and names the cause (*"553 moved from segment 'experiment-7-rollout' (seed 28) to 'condition-f1x-womens' (seed 29)"*). Reproduce: `uv run python scripts/findings/live_f1_excluded.py`.

Offline engine vs live `flagsmith evaluate`: **2000/2000** identical (value, variant, enabled, reason).

## 2. The data and the honest verdicts

**Hillstrom MineThatData**: 64,000 real customers randomly sent a Men's email, a Women's email, or nothing (2008). **Replayed** into self-hosted Flagsmith as experiment exposures and events, with timestamps moved to now. Flagsmith's own experiment results reproduce the CSV exactly (control 0.1062 / mens 0.1828 / womens 0.1514 visit rate, 0 excluded). Condition then reads the units back **from Flagsmith's own Postgres events table**.

`condition run --source flagsmith --context global --seed 7`: 32k train / 32k held out, objective = visit.

| Candidate | In-sample gain | Held-out gain vs all Men's (95% CI) | Verdict |
|---|---:|---|---|
| Women's buyers → Women's, else Men's | −0.0057 | −0.0048 (−0.0132 to +0.0031) | REFUSED |
| Men's buyers → Men's, else Women's | +0.0013 | +0.0017 (−0.0055 to +0.0081) | REFUSED |
| search, 1–3 rules | +0.0032 … +0.0056 | +0.0006 … +0.0011 (CIs straddle 0) | REFUSED |
| **fine-cell tree (68 of 237 cells re-targeted)** | **+0.0153** | **−0.0084 (−0.0144 to −0.0024)** | **REFUSED** |

**Recommendation: don't segment; send everyone the Men's email.**

`--context womens_campaign` asks a narrower question: who should get the Women's email, with a send cost of 0.02 visits. The intuitive segment *Women's buyers → Women's, else nothing* comes out **+0.0039 (95% CI −0.0017 to +0.0092)**, verdict **NOT_ENOUGH_DATA**: inconclusive at this n. Detecting the declared minimum effect needs at least ~3.3× the data. We did **not** retune the cost to manufacture a PASS.

## 3. Flagsmith silent-consequence findings (what Gate B checks)

| # | Innocent action | Silent consequence | Evidence |
|---|---|---|---|
| F1 | Add a segment override with the **same** variant weights | ~50% of the users it captures switch variant in a 2-arm split (48–53%; ~2/3 in the 3-arm demo: 23,321 of 35,182), and the running experiment drops them as "excluded identities" | **live**: predicted = observed = Flagsmith's excluded count (§1); engine repro `scripts/findings/f1_rebucket.py` |
| F12 | **Create** an experiment (before starting it) | The rollout override re-buckets users immediately | **live**: 193 = 193 at create; predicted = observed in 6 throwaway experiments |
| F7 | Override on a multivariate flag without variants (dashboard / v1 API) | The A/B split silently stops for that segment | **live**: 433 predicted, all 433 got `control`. Not reproducible through the CLI, which copies the variants |
| F11 | Rely on SRM (sample-ratio-mismatch) on a rollout experiment | SRM reads the environment-default split instead of the rollout's. Experiment creation sets it to 0, so SRM is silently disabled (and if those weights are non-zero, it tests against the wrong split) | **live**: `srm_p_value` stays `null` at n = 64,000; code TODO in `_expected_variant_shares` |
| F2 | `REGEX "@acme\.com$"` | Server (Python, anchored `re.match`) says no; Node SDK says yes | executed (Python, Node); Go/Java/.NET/Ruby/PHP from source; known issue flagsmith-engine#207 |
| F3 | Trait `"0012345"`, `IN "0012345"` | Never matches: numeric-looking strings become numbers | executed |
| F4 | `IN` posted as a JSON list via the raw API | Stored as `"['US', 'CA']"`, matches nobody | executed |
| F5 | Bool trait with `IN` | Never matches | executed |
| F6 | `>= "3.2.0"` without `:semver` | String comparison: `"3.10.0" < "3.2.0"` | executed |
| F8 | Create an experiment (the first rollout write, not "start") | Core resets the environment-default variant weights to 0, so identities outside the rollout get control; the docs say they "keep the flag's normal behaviour" | code vs docs (`_reset_default_allocations_to_control`) |
| F9 | Clone an environment | Every split reshuffles (new API key in the composite hash key) | code |
| F10 | Target a cohort under local evaluation | Cohort system trait is stripped from the SDK document | code |

Also linted (engine-verified): `IN` on float traits never matches; `IN "US, CA"` never matches `CA` (no trimming); on a bool trait, `EQUAL "FALSE"`, `"0"` and `"no"` all mean True; `NOT_CONTAINS` on a non-string returns False.

## 4. Delete Flagsmith and nothing is left

- **Data source:** exposures, metrics and assignment probabilities come from Flagsmith's experiment and its events table.
- **Semantics:** every match runs `flag_engine` through the official SDK mappers. Every compiled policy is **engine-certified**: it assigns the intended variant to 64,000/64,000 records.
- **Safety:** F1–F12 are Flagsmith behaviours; Gate B catches them before writing. Its eval is a **known-trap regression suite**: the traps were written by the same team that wrote the checks, after finding these bugs, so it cannot measure detection of unknown problems. Result: 10/10 known traps caught (8 blocked, 2 only warned), 0/7 safe changes blocked.
- **Deploy loop:** compile → `flagsmith` CLI writes → re-pull the environment document → re-audit → live `flagsmith evaluate` parity → rollback.

## 5. Where AI is and isn't

- **Design and build:** SubQ (`subq-savant-1.4`, a long-context model) read the **entire Flagsmith source** (~1.2M tokens) in every pass. It critiqued the plan over five rounds, wrote the self-hosted API runbook, drafted every module, and reviewed the statistics. Claude agents (infra, replay, Gate A, Gate B, integration) turned the drafts into working, tested code. Each agent documented what SubQ got wrong (`NOTES.md`).
- **Not in the verdict path:** labels, estimates, verdicts and safety checks are randomized data + statistics + Flagsmith's engine. `src/condition/` makes no model calls.
- **Agent skill (Track 04):** `skills/condition/SKILL.md` drives the CLI with `--json` + `jq` projections and **stops for human approval**. A whole skill-driven run costs **1,472 tokens vs 9,904** reading full outputs (85% less; `docs/TOKENS.md`).

## 6. Quickstart

Needs Docker (colima works), `uv`, and the `flagsmith` CLI (`curl -fsSL https://get.flagsmith.com | sh`).

```bash
scripts/infra/up.sh                                   # colima + self-hosted Flagsmith, waits for /health/
uv run python scripts/infra/bootstrap.py              # admin, org, project, env, feature, warehouse -> .env
uv run python scripts/infra/experiment.py --create   # metrics + experiment
uv run python scripts/infra/experiment.py --start    # events only count after started_at
uv run condition replay --refresh --wait                 # 64,000 real customers -> Flagsmith events
set -a; . ./.env; set +a

uv run condition run --source flagsmith --context global --seed 7      # Gate A report card
uv run condition gate-b --report run/global                            # compile + simulate + Gate B -> run/plan.json
uv run condition approve                                               # [y/N], seals run/approved_plan.json
uv run condition apply                                                 # writes via the flagsmith CLI
uv run condition verify --live-sample 50                               # offline 64,000/64,000 + live parity
uv run condition rollback                                              # removes exactly what apply created
uv run condition findings [--live]                                     # reproduce the findings

scripts/demo/full_demo.sh                             # the whole story, unattended (~1 min, exit 0)
uv run pytest                                         # 124 tests
```

## 6b. Live dashboard + evals (for judges)

```bash
uv run condition dashboard --open          # http://127.0.0.1:8765, polls every 1.5 s
DEMO_PAUSE=2 scripts/demo/full_demo.sh  # in another terminal: watch each step light up
uv run condition eval                      # evals, 100 seeds per scenario (~16 min) -> run/evals/*.json
uv run condition dashboard --tests         # record the test count on the page
```

Every `condition` command (except `dashboard` itself) appends to `run/activity.jsonl`. The page reads that log, the files under `run/` and the **live** Flagsmith API (environment document, experiment exposures and results). Every result number comes from those; only labels are static.

**Gate A eval: segment search without vs. with Condition** (`uv run condition eval`, real Hillstrom rows, 100 seeds per row, 95% Wilson intervals). Planted rows count *recovered planted segment*; "true gain" is what the correct policy is worth.

| Scenario | No holdout (in-sample pick) | Simple holdout | Holdout + one t-test | Condition |
|---|---|---|---|---|
| Fake segments shipped (arms shuffled, nothing is real; lower is better) | 100/100 (96–100%) | 48/100 (38–58%) | 6/100 (3–12%) | **0/100 (0–4%)** |
| Planted *womens buyers → womens* +0.01 (true gain +0.0003) | 100/100 (96–100%)¹ | 41/100 (32–51%) | 6/100 (3–12%) | 19/100 (13–28%) |
| Planted *womens buyers → womens* +0.02 (true gain +0.0058) | 100/100 (96–100%)¹ | 86/100 (78–91%) | 72/100 (63–80%) | 79/100 (70–86%) |
| Planted *womens buyers → womens* +0.05 (true gain +0.0223) | 100/100 (96–100%)¹ | 90/100 (83–94%) | 90/100 (83–94%) | 100/100 (96–100%) |
| Planted *channel == Web → womens* +0.05 (true gain +0.0089) | 0/100 (0–4%) | 2/100 (1–7%) | 2/100 (1–7%) | 0/100 (0–4%)² |

¹ Search candidates only. With the overfit fine-cell tree in the candidate pool, no holdout ships the tree and recovers 0/100 in every planted row. The 100/100 comes from search policies of the form "mens == false → womens; …". In the sampled trials they serve womens to 82–87% of womens buyers and 1–2% of everyone else, because the two traits overlap. They clear the 80% bar by a small margin without naming the planted segment, and at +0.01 the same policy wins every trial. Read this column as a property of the scoring rule more than evidence that no holdout finds effects.
² Condition shipped 85/100 *other* policies here, all with positive held-out gain, because the existing women's-buyer effect is larger than the planted one. Simple holdout shipped 100/100 and the t-test 89/100, all with positive held-out gain.

What this shows: almost all of the false-positive protection comes from adding a holdout plus *some* significance test. Simple holdout ships 48% fake wins; one uncorrected test cuts that to 6%; Condition's extra machinery (Holm over all candidates, beating every baseline) takes it to 0/100 (upper bound 4%). That machinery costs power on small effects: at +0.01, simple holdout recovers the segment more often (41 vs 19). At +0.02 the difference between them is within the intervals (86 vs 79).

**Gate B: known-trap regression suite.** The traps were written by the same team that wrote the checks, after finding these bugs, so the suite cannot measure detection of unknown problems.

| | Flagsmith alone | + Condition |
|---|---|---|
| Harmful trap changes caught before save (F1, F12, F7, F3–F6, F2, `IN "a, b"`, bool `EQUAL "FALSE"`) | No warning in the 3 cases observed live (F1, F12, F7). The other 7 are inferred from the API serializer + engine code; the dashboard UI was not checked. | **10/10** (8 blocked; F6 and F2 only warned: 14,672 distinct users if the warning is ignored) |
| Distinct users served a wrong flag across the 10 traps | 64,000 of 64,000 (`EQUAL "FALSE"` alone hits everyone) | all 64,000 are in a blocked trap |
| Safe changes | – | 0/7 blocked; 7/7 got a warning (the neutral FLIP diff Gate B shows for every change) |
| "Excluded identities" predicted, live | – | **5/5 exact** (577, 553, 563, 567, 551); F12 re-bucketing at create **8/8 exact** |

Easy mode, stated plainly: the planted *womens buyers* segment is exactly one of the two hand-written candidates ("womens buyers → womens, else mens"), so those rows test *recognising* a true segment that is already on the list, not *discovering* it. The Web row, where the planted segment is not a hand-written candidate, is the discovery test, and every workflow fails it (≤2/100).

Eval notes: the 100 seeds per row re-permute, re-plant and re-split the same 64,000 rows. They are not independent datasets, so the intervals cover seed-to-seed variation on this one dataset only. "No holdout" is a worst-case analyst who searches segments and ships the best in-sample gain over the best single-arm baseline if it is above 0. Flagsmith itself does not search segments. The three holdout workflows share one 50/50 split and one candidate set generated on train; the two simple baselines leave out the overfit fine-cell tree. The t-test is one-sided, with p < 0.05 vs the baseline chosen on train. It uses a z statistic with the paired-bootstrap SE, equivalent to a t-test at n ≈ 32,000, with no multiplicity correction and no minimum effect. "Correct" means ≥80% of the planted segment and ≤20% of everyone else get the planted arm, a difference of ≥0.60 (implied by the first two). The shuffled-arm claim "nothing is real" holds because send cost is 0 in the global context. Gate B per-trap user counts are on the dashboard and in `run/evals/eval_gate_b.json`; `account_no` and `app_version` are synthetic traits derived from Hillstrom columns.

## 7. Statistics, honestly

- **Pre-registered:** seed, train/test ids, decision context, objective and minimum effect are written to `run/<context>/prereg.json` before any search. The **candidate set is hashed and frozen** before the test set is touched; a different set afterwards is refused.
- **Self-normalised IPS** on held-out randomized data, with the send cost subtracted exactly. Complete policies only, compared against **every** baseline.
- **Paired bootstrap** (resamples shared across policies) and **Holm** correction over the candidates. NaN-safe.
- **NOT_ENOUGH_DATA** is phrased as *inconclusive at this n*. The detectable effect uses a fixed design threshold, not the observed rank (avoiding post-hoc power), and the reported n is a lower bound.
- **The recommended baseline is chosen on train**, never on the held-out set.
- These fixes came from an adversarial SubQ review of the statistics code (`research/q/review-gatea.answer.md`).

## 8. Limitations

- The data is **real but replayed** (2008 → now). The Flagsmith feature description and this README say so.
- The Women's-campaign segment is inconclusive at 64k, so the demo's live deploy is the **recommended action** (Men's email for everyone) on a new feature. The segment deploy path is shown blocked on the experiment's own feature (F1: 23,321 re-bucketed) and as a dry run with a red "verdict overridden" banner.
- F2 is executed for Python and Node only; other SDKs are read from source. F8–F10 are from code.
- F1 counts vary by run: a new segment override starts a new feature-state lineage and gets a fresh hashing seed. Within a run, predicted equalled observed in all 3 live runs. That agreement is empirical: Gate B counts a change of (variant, value), while Flagsmith quarantines on more than one distinct exposed *value*, so a change that only renames the variant key would be flagged by Gate B but not excluded by Flagsmith.
- Pinned to Flagsmith 2.295.2 (self-hosted, `docker/docker-compose.yml`).

## 9. Repo map

```
PLAN.md                    design and critique history      NOTES.md   every command + measured output
src/condition/                data prereg candidates gate_a compile report | replay ingest flagsmith_api
                           harness gate_b lint | approve apply verify cli
skills/condition/        SKILL.md + references/flagsmith-traps.md
scripts/infra/             up/down/bootstrap/experiment      scripts/findings/  engine + live repros
scripts/demo/              full_demo.sh, measure_tokens.py   docs/              INTERFACES.md, TOKENS.md
research/                  all SubQ prompts + answers        tests/             124 tests
```
