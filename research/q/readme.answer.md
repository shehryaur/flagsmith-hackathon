# Condition

**A Flagsmith segment engineer that refuses to fool you.** Built on self-hosted open-source Flagsmith for Toggle Wars.

---

## 1. Pitch

Point Condition at a real Flagsmith experiment. It engineers candidate segments (who should get which variant), tests every one on held-out customers it never saw, and **refuses the ones that don't hold up, showing the number that killed them**. For the survivors, it runs Flagsmith's own engine over every user before writing anything, catching what Flagsmith won't tell you: users silently reshuffled out of a running test, conditions that can never match, and rules your server and your Node SDK disagree on. A human approves the survivors; it applies them through the `flagsmith` CLI. Most targeting tools show you the in-sample win. This one shows you why it usually isn't real. **It refuses more than it ships. That's the point.**

---

## 2. What it found: the honest Hillstrom verdicts

64,000 real customers, randomly assigned three emails (Men's, Women's, none), replayed into self-hosted Flagsmith. Full numbers in `NOTES.md` § Gate A; `--seed 7`, 50% held out.

**Global context** (visit, min effect 0.01). Recommendation: **don't segment, ship all Men's.**

| Candidate | In-sample | Held-out (95% CI) | Verdict |
|---|---|---|---|
| all mens / womens / control | — | test 0.1831 / 0.1490 / 0.1050 | BASELINE |
| womens buyers → womens, else mens | −0.0057 | −0.0048 (−0.0132 to +0.0031) | REFUSED |
| search, 3 rules | +0.0056 | +0.0011 (−0.0043 to +0.0061) | REFUSED |
| **fine-cell tree (68 of 237 cells re-targeted)** | **+0.0153** | **−0.0084 (−0.0144 to −0.0024)** | **REFUSED** |

**Women's-campaign context** (visit − 0.02·sent, min effect 0.005). Recommendation: **don't segment, ship all Women's.**

| Candidate | In-sample | Held-out vs all womens (95% CI) | Verdict |
|---|---|---|---|
| **womens buyers → womens, else control** | +0.0041 | **+0.0039 (−0.0017 to +0.0092), p=0.087** | **NOT_ENOUGH_DATA**: MDE 0.0090 > 0.005; needs n≈104,800 test units (a lower bound) |
| search, 3 rules | +0.0074 | +0.0023 (−0.0029 to +0.0073) | NOT_ENOUGH_DATA |
| fine-cell tree (80 cells) | +0.0138 | −0.0044 (−0.0098 to +0.0006) | REFUSED |

The best-looking segmentation wins on the data it learned from and loses on customers it never saw. At 237 cells over 20 splits on spend, PLAN records **+49.5% in-sample vs −3.3% held-out**. The `womens_campaign` result differs from the PLAN's expectation that `womens == true` would PASS: at c = 0.02 it saves 0.45 × 0.02 = 0.009 in send cost and loses about 0.45 × 0.011 of lift, with SE ≈ 0.0028. Nothing in the data establishes the direction. The context was not changed after seeing this.

---

## 3. Flagsmith silent-consequence findings

Innocent action, silent consequence. F1–F11 as recorded; no F12 is recorded, so it is `<TBD>`.

| # | Innocent action | Silent consequence | Status |
|---|---|---|---|
| F1 | Add a segment override carrying the same 50/50 variants | **49.5%** of users switch variant; experiment analysis quarantines them as "excluded identities" | executed in engine; **live-reproduced**: 193/300 identities changed on experiment *create* |
| F2 | Condition `email REGEX "@acme\.com$"` | Server (Python, anchored `re.match`) says no; Node says yes | **executed** Python false / Node true; Go, Java, .NET, Ruby, PHP are **from source, not executed** |
| F3 | Trait `"0012345"` with `IN "0012345"` | Never matches: numeric-looking strings become numbers | executed |
| F4 | `IN` condition posted as a JSON list via raw API | Stored as `"['US', 'CA']"`, matches nobody | executed |
| F5 | Bool trait with `IN "true,True"` | Never matches | executed |
| F6 | Version `>= "3.2.0"` without `:semver` | String comparison: `"3.10.0" < "3.2.0"` | executed |
| F7 | Segment override on a multivariate flag without variants | The A/B split silently stops for that segment | from code |
| F8 | Start an experiment | Everyone outside the rollout goes to control; docs say they "keep the flag's normal behaviour" | from code vs docs |
| F9 | Clone Production → Staging | Every % split and variant assignment reshuffles | from code |
| F10 | Target a cohort with local evaluation | Cohort trait is stripped from the SDK document: never matches locally, matches remotely | from code |
| F11 | Trust the SRM warning on a rollout experiment | SRM compares against the environment default split, not the rollout's | from code; **live**: `srm_p_value` is `null` even at n=64,000 |
| F12 | <TBD> | <TBD> | <TBD> |

---

## 4. The delete-Flagsmith argument

Delete Flagsmith and what is left is a generic uplift-statistics script over a 2008 CSV. What disappears with it:

- **The data source.** Exposures and metric events come from Flagsmith's own `SDKExperimentationEvent` table; the experiment config supplies propensities.
- **The semantics.** Candidate matching and Gate B run Flagsmith's `flag_engine` through the official SDK mappers, not a hand-rolled matcher.
- **The safety surface.** F1–F11 are Flagsmith behaviours. Gate B blocks re-bucketing a running experiment and dead conditions before anything is written.
- **The deploy and verify loop.** Compile to a segment + override, apply through the `flagsmith` CLI, re-pull, re-audit, and parity-check `flagsmith evaluate`.

What remains is honest statistics. That is on purpose: the moat is the refusal and the Flagsmith-specific findings, not the AI.

---

## 5. Where AI is and isn't

- **Is:** an optional candidate generator (it reads the trait schema and experiment description, writes `{name, rationale, conditions}`); the coding agent driving the skill (run `condition`, read `--json`, explain, stop for approval).
- **Isn't:** labels, effect estimates, verdicts, or safety checks. Those are randomized data, statistics, and Flagsmith's engine. CI greps `src/condition/` for model calls; the only permitted location is the isolated `src/condition/llm_candidates.py`.
- **During design:** SubQ's long-context model (`subq-savant-1.4` in the review rounds) read the entire Flagsmith source in context across four review rounds; Claude did code/engine verification. Agents integrated and tested the modules.
- **Cost:** core is local, deterministic code; agent use is a few small calls per run, with `--json`/`--jq` keeping payloads small.

---

## 6. Quickstart

Prerequisites: Docker runtime, `flagsmith` CLI v2.0.0, `uv`. Use `docker/docker-compose.yml` (`FLAGSMITH_IMAGE_TAG=2.295.2`, experimentation enabled) and the task processor.

```bash
scripts/infra/up.sh                              # colima + compose up, waits for /health/
uv run python scripts/infra/bootstrap.py [-v]     # admin, org, keys, project, env, feature, warehouse -> .env
uv run python scripts/infra/experiment.py --create   # metrics + experiment (status created)
uv run python scripts/infra/experiment.py --start    # running; writes FLAGSMITH_EXPERIMENT_STARTED_AT
uv run python -m condition.replay                    # Hillstrom -> POST /api/v1/events/
uv run python -m condition.gate_a --source flagsmith --context global --seed 7
```

Then the write path: `condition gate-b` (`<TBD>` exact arguments) → approve `<TBD>` → `condition apply` `<TBD>` → `condition verify` `<TBD>` → rollback `<TBD>`.

Only `gate-b`, `lint`, `apply`, `verify` are recorded as CLI subcommands in `docs/INTERFACES.md`; their full invocations are not yet recorded in the notes. Useful extras: `uv run python -m condition.ingest --check-csv`, `uv run pytest tests`, `scripts/infra/down.sh [--wipe]`.

---

## 7. Architecture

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

**Modules** (`src/condition/`): `types`, `data`, `prereg`, `candidates`, `gate_a`, `compile`, `report`, `replay`, `ingest`, `flagsmith_api`, `harness`, `gate_b`, `lint`, `cli`, optional `llm_candidates`. Skill: `skills/condition/SKILL.md`.

---

## 8. Statistics honesty

- **Pre-registration** before any search: `{seed, train_ids, test_ids, objective, min_effect}` in `run/<context>/prereg.json`. The test set is used once.
- **Frozen candidate hash.** The sha256 of the candidate set is written into prereg; a different set after the test set opens is refused (`--force` overrides and records it).
- **SNIPS / Hájek IPS** on held-out data, with known send cost subtracted exactly; propensities from the rollout config.
- **Paired bootstrap** (2,000 seeded resamples, shared across policies), so covariance between overlapping policy sets is kept. Independent bootstraps would inflate the SE.
- **Holm** across non-baseline candidates, after an intersection-union test against every baseline.
- **Inconclusive wording.** `NOT_ENOUGH_DATA` means inconclusive at this n; `n_required` is a lower bound assuming the same policy and SE ∝ 1/√n. The MDE uses observed SE and Holm rank, which is post-hoc power in disguise; the review recommends a fixed family threshold.
- **Baseline on train.** The review flags that the current recommendation picks the best baseline on the test set; the fix is to pick it on train. Also open: a bootstrap `nan` SE can corrupt a verdict, and the p-value and displayed percentile CI come from different procedures.

---

## 9. Limitations

- Hillstrom is **real 2008 customer data, replayed** into Flagsmith with timestamps moved to now (the events API rejects events older than 10 days). Said on screen, not hidden.
- SDK regex semantics are **read from source** except Python and Node, which were executed. F7–F10 are **from code**, not live-reproduced.
- Replaying 64k identities can be slow or hit validation limits; batching is ≤ 2 MiB per POST.
- Offline engine vs live server is checked first (50 identities); any finding that doesn't reproduce on the instance is dropped.
- On the global question the correct answer is "don't segment". No candidate has passed Gate A yet in the recorded runs.
- Pinned to Flagsmith 2.295.2. `uv run pytest` needs `testpaths = ["tests"]` or it collects `vendor/`.

---

## 10. Repo map

```
PLAN.md, NOTES.md                  design + measured notes
docs/INTERFACES.md                 module contracts
docker/docker-compose.yml          self-hosted Flagsmith stack
scripts/infra/{up,down,purge_events}.sh, {bootstrap,experiment}.py
scripts/findings/                  one-command repros for executed findings
src/condition/                        types data prereg candidates gate_a compile report
                                   replay ingest flagsmith_api harness gate_b lint cli
                                   llm_candidates (optional, isolated)
skills/condition/SKILL.md         agent workflow (stop for approval)
tests/                             unit + live integration tests
run/<context>/                     prereg.json, candidates.json, report.{json,md}
research/                          review transcripts and Gate A review
vendor/src/flagsmith                pinned source used for verification
```