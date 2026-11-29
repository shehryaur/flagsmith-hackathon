# Condition

**Checks a Flagsmith targeting change before it is saved.**

A command-line tool built on open-source, self-hosted Flagsmith.

![Condition dashboard: live log on the left, without vs with Condition on the right](docs/dashboard.png)

## The problem

Teams use Flagsmith to run A/B tests and to target groups of users ("segments"). After a test, the next step is usually a rule like "this group gets version A, that group gets version B". Two things can go wrong:

1. **The rule doesn't hold up.** It looks better on the data you analysed, but on new users it does worse.
2. **The change breaks a running test.** Adding a segment rule to a flag whose experiment is still running moves some users to a different version halfway through. Flagsmith then drops them from the results ("excluded identities"). It shows that number only after you've saved.

## What Condition does

1. **Tests the rule on users it didn't learn from.** It builds candidate rules on half of the users in your Flagsmith experiment and scores them on the other half. A rule passes only if it beats every simple option (for example "everyone gets A") with statistical confidence.
2. **Checks every user before saving.** It runs Flagsmith's own evaluation engine for every user, before and after the change, and blocks changes that would move users inside a running test or serve the wrong flag.
3. **Waits for a person.** Nothing is written until someone approves. The approved plan is sealed, so what gets written is exactly what was approved.
4. **Writes, verifies, and can undo.** It writes through the official Flagsmith CLI, checks every user against the live server, and can remove exactly what it wrote.

No AI makes these decisions: it's Flagsmith's engine plus standard statistics.

## Results on real data

**Data:** a public experiment from 2008 (Kevin Hillstrom's MineThatData e-mail dataset, `data/hillstrom.csv`). An online store randomly sent 64,000 customers a men's email, a women's email, or no email, and recorded who visited the website within two weeks. It is loaded into self-hosted Flagsmith as experiment data.

**What Condition found:**
- No targeting rule held up. The best-looking one was +1.5 points on the customers it was built from and −0.8 points on new customers. Recommendation: the men's email for everyone.
- A rule added inside the running experiment would have moved **23,321 of 64,000** users to a different email halfway through. Blocked.
- **Live check:** before saving a change, Condition predicts how many users Flagsmith will drop from a running experiment. In every completed live run, Flagsmith's own count matched exactly (`docs/evals/live_predictions.jsonl`).

**Can you trust it?** We ran it 100 times per row on the same customers, with the answer known in advance:

| | Pick best-looking rule | Plain holdout | Holdout + one stats test | Condition |
|---|---:|---:|---:|---:|
| No real effect: false rule goes live (lower is better) | 100 | 48 | 6 | **0** |
| Real +2-point effect: found (higher is better) | – | 86 | 72 | 79 |
| Tiny +1-point effect: found (higher is better) | – | 41 | 6 | 19 |

A plain holdout finds real effects more often, but it puts a false rule live about half the time. A holdout with one stats test is the fair comparison: Condition puts fewer false rules live (0 vs 6) and finds more real effects (79 vs 72, 19 vs 6).

**Known setup mistakes:** 10 rule mistakes that Flagsmith accepts without a warning (for example a list with a stray space, or a yes/no rule that never matches). Condition catches 10 of 10 before saving, and blocks 0 of 7 correct rules. These are mistakes we already knew about, so this shows they are caught, not that unknown ones would be.

## Try it

Needs Docker (or colima), [`uv`](https://docs.astral.sh/uv/), and the Flagsmith CLI (`curl -fsSL https://get.flagsmith.com | sh`).

```bash
# 1. Self-hosted Flagsmith + the 64,000-customer experiment (one time)
scripts/infra/up.sh
uv run python scripts/infra/bootstrap.py
uv run python scripts/infra/experiment.py --create
uv run python scripts/infra/experiment.py --start
uv run condition replay --refresh --wait

# 2. The demo: open the dashboard, then run everything with one command
uv run condition dashboard --open
DEMO_PAUSE=1 scripts/demo/record.sh
```

Or run each step yourself:

```bash
set -a; . ./.env; set +a
uv run condition run --source flagsmith --context global --seed 7   # test the rules
uv run condition gate-b --report run/global                         # safety check -> plan
uv run condition approve                                            # a person says yes
uv run condition apply                                              # write via the Flagsmith CLI
uv run condition verify --live-sample 50                            # check every user + the live server
uv run condition rollback                                           # undo exactly what was written
```

`uv run pytest` runs the 126 tests. `uv run condition eval` reruns the 100-run evaluation (about 16 minutes).

## Using it on your own project

- **Safety check** (`condition gate-b`, `condition lint`): works on any Flagsmith environment. It reads the environment document and runs Flagsmith's engine over your users.
- **Rule test** (`condition run`): reads experiment data from Flagsmith's events table. The decision questions and customer fields are currently set up for this dataset, so a new experiment needs its own configuration.
- **Agent skill** (`skills/condition/SKILL.md`): lets an AI coding agent run the commands and stop for human approval. Not yet tested end to end with a real agent.

## Limits

- Tested on one dataset. The data is real, but replayed into Flagsmith with current timestamps.
- Strict by design: it misses some very small effects (see the table).
- The 10 setup mistakes are ones we found first. Flagsmith's missing warning was observed live for 3 of them; the rest is from its source code.
- Pinned to Flagsmith 2.295.2 (`docker/docker-compose.yml`).

## More

- [`docs/DETAILS.md`](docs/DETAILS.md): every table, the 12 Flagsmith findings, statistics, and eval notes
- [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md): the 2-minute demo script
- [`docs/evals/`](docs/evals/): raw evaluation results
- [`NOTES.md`](NOTES.md): every command run and its measured output
- [`PLAN.md`](PLAN.md): design history

Built for the Flagsmith hackathon (Track 3: Build on Open Source Flagsmith). SubQ (a long-context model) read the Flagsmith source and reviewed the design and statistics; Claude agents wrote and tested the code. `src/condition/` makes no AI calls.
