# Demo video script (about 2 minutes)

## Before recording (not on camera)

1. Dashboard open and full screen: http://127.0.0.1:8765. If it is not running: `uv run condition dashboard --open`.
2. Click the round arrow (top right) so the log is empty.
3. A terminal ready in the project folder (`cd ~/Desktop/flagsmith-hackathon`).
4. Do one practice run, then click the round arrow again.

The numbers below are what the run prints on this data. The live-check number changes every run: read it from the screen.

## Recording

### 0:00 Intro (dashboard on screen, log empty)

> "Flagsmith runs A/B experiments and lets teams target customer segments. Condition is a command-line tool on top of Flagsmith that checks a targeting change before it goes live: does the rule really do better on new customers, and does the change disturb an experiment that is still running."

> "The data is a public experiment from 2008: an online retailer randomly sent 64,000 real customers a men's email, a women's email, or no email, and recorded who visited the website within two weeks. It's loaded into my own self-hosted Flagsmith."

### 0:25 Start it (paste in the terminal, press Enter)

```bash
DEMO_PAUSE=1 scripts/demo/record.sh
```

> "One command runs the whole process. Each step writes one line to this log."

### 0:30 "Rule test: 6 rules, 0 passed. Best rule: +1.5 pts → −0.8 pts on new customers."

> "It built six rules on half of the customers and scored them on the other half. None passed: the best one looked 1.5 points better, but on new customers it was 0.8 points worse. So: the men's email to everyone."

### 0:50 Red lines: "Blocked: 23,321 users would switch email mid-experiment"

> "Next, someone tries a rule inside the running experiment. Before saving anything, Condition runs Flagsmith's own engine on all 64,000 users: 23,321 would switch to a different email mid-experiment. Blocked, and approval and writing are both refused."

### 1:05 Green lines: passed, approved, written, checked, undone

> "The safe plan goes on a new flag. It's approved, written to Flagsmith, every user checked, and undone."

### 1:15 While the last step runs: point at the right side

> "On the right: without and with Condition, 100 test runs each. A rule with no real effect: picking the best-looking one ships it 100 times, a holdout with one significance test 6 times, Condition zero. A real 2-point effect: 72 against 79. A tiny 1-point effect: here Condition is weaker, 19 against 41. And ten known rule mistakes Flagsmith accepts without a warning: Condition catches all ten."

### 1:50 Last line: "Live check: predicted N dropped users. Flagsmith counted N."

> "And the live check: before saving a change, Condition predicted how many users Flagsmith would drop from a running experiment. Flagsmith counted the same number."

### 2:00 Close

> "No AI makes these decisions: it's Flagsmith's own engine and standard statistics, and a person approves every change."

## If something goes wrong

- Round arrow does nothing: a step is still running; wait for it, or wait 5 minutes after an interrupted run.
- "Flagsmith off" at the top: run `scripts/infra/up.sh`, then click the round arrow.
- Talking slower than the log: use `DEMO_PAUSE=3` instead of `DEMO_PAUSE=1`.

## Don't say

- "Nobody checks this" or "teams guess". Say exactly what Condition adds.
- That it works for every product (tested on one dataset).
- That the AI skill was tested end to end (it wasn't).
- That it catches unknown problems (the ten rule mistakes are known ones).
