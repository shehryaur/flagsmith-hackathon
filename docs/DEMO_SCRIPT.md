# Demo video script (about 2 minutes)

## Before you record (not on camera)

```bash
cd ~/Desktop/flagsmith-hackathon
curl -s localhost:8000/health/          # Flagsmith running? If not: scripts/infra/up.sh
uv run condition dashboard --open       # opens http://127.0.0.1:8765
```

Dashboard big on screen; a small terminal in a corner, in the project folder. Do one practice run first.

The dashboard runs a little ahead of your voice. That's fine: each box stays filled, so point at it as you talk about it.

## Recording

**0:00, dashboard on screen, nothing typed yet**

> "Flagsmith runs A/B experiments and lets you target customer segments. After an experiment, teams usually ask: should different segments get different versions? Two things can go wrong. First, a segment that looks better in the data you analysed can be worse on new users. Second, adding a segment rule to a feature whose experiment is still running moves some users to a different version, and Flagsmith drops them from the results. Flagsmith shows that number afterwards. Condition is a command-line tool that checks both before anything is saved."

**0:25, paste and press Enter**

```bash
DEMO_PAUSE=1 scripts/demo/record.sh
```

> "One command runs every step; the dashboard shows the results as they come in."

**0:30, "Data: 64,000 users"**

> "The data is a public experiment from 2008: an online retailer randomly sent 64,000 real customers a men's email, a women's email, or no email, and recorded who visited the website within two weeks. I loaded it into a self-hosted Flagsmith as experiment data."

**0:45, "Rules tested: 6 tested, 0 passed" and "+1.5 → −0.8 pts"**

> "Condition splits the customers into two halves of 32,000, fixed before it looks at any results. On the first half it builds six candidate rules: two simple ones, like 'women's buyers get the women's email', three from an automatic search, and one very detailed rule with 68 customer groups. Then it scores each one on the second half against the best single option, the men's email for everyone. The detailed rule was 1.5 points better on the first half, and 0.8 points worse on the second. No rule was reliably better, so it recommends: no segments, men's email for everyone."

**1:15, "Unsafe change blocked: 23,321 people protected"**

> "Next, a plan to give women's buyers the women's email inside the running experiment. Before saving, Condition evaluates the change for all 64,000 users with Flagsmith's own evaluation engine: 23,321 of them would switch to a different version from the one they already saw, and Flagsmith would drop them from the experiment. The plan is blocked, and approval refuses it."

**1:35, "Approved", "64,000 / 64,000 correct", "Undone cleanly"**

> "The safe plan, men's email for everyone on a new flag, is approved by a person, written through Flagsmith's command-line tool, checked for all 64,000 users plus 50 live API calls, and then undone."

**1:50, terminal shows "11. Live proof"; wait for the box**

> "Now a live check on a separate 2,000-user test experiment. Condition predicts how many users a change will drop from the experiment, then Flagsmith calculates its own count."

**2:05, "Prediction vs Flagsmith: N = N"**

> "They match exactly."

**2:10, scroll down to the dots**

> "To test whether it can be trusted, we ran it 100 times on data where we shuffled who got which email, so no rule can really help. Picking the best-looking rule went live every time. Holding back half the data with one significance test went live 6 times. Condition: zero. With a real 2-point improvement hidden in the data, Condition found it 79 times out of 100. The cost: it misses more very small effects."

**2:35, back to the top**

> "No AI makes these decisions: it's Flagsmith's own engine and standard statistics, and a person approves every change."

## Claims and where they come from

| Claim | Source |
|---|---|
| 64,000 customers, 3 random groups, visit within 2 weeks | Hillstrom MineThatData dataset (`data/hillstrom.csv`) |
| 32,000 / 32,000 split fixed before looking | `run/global/prereg.json` (written before candidates are scored) |
| 6 rules: 2 simple, 3 search, 1 with 68 groups | `run/global/report.json` rows |
| +1.5 → −0.8 points vs men's email for everyone | same file, "fine-cell tree" row |
| 23,321 users would switch version | `run/demo-unsafe/plan.json`, Gate B F1 finding |
| 64,000/64,000 + 50 live calls | `run/verify.json` |
| Prediction = Flagsmith's excluded count | `scripts/findings/live_f1_excluded.py`, `run/live_f1_history.jsonl` |
| 100 / 6 / 0 fake; 79/100 found at +2 points | `docs/evals/eval_gate_a.json` |

## Don't say

- "Nobody checks this", or "teams guess". Serious teams do analyse; say exactly what Condition adds.
- That it works for every product (it was tested on one dataset).
- That the AI skill was tested end to end (it wasn't).
- That it catches unknown problems (the breaking changes it checks are known ones).
