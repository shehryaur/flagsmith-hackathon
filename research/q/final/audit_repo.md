You are doing a final, adversarial pre-submission audit of "Condition", a hackathon project built on self-hosted Flagsmith. All of its source code, tests, scripts, docs (README.md, NOTES.md, PLAN.md, docs/), the agent skill, the dashboard, a snapshot of the eval outputs (research/q/final/evals_snapshot.json) and the output of the last full live demo run (research/q/final/demo_output.txt) are attached.

The team will publish this repo publicly and judges will read the README and watch the dashboard. Goal: we must NOT ship anything wrong. Be brutally honest. Find:

1. CLAIMS vs EVIDENCE: every number or claim in README.md (and the dashboard text in src/condition/dashboard.html) that is not supported by the code, the eval JSON, the demo output or NOTES.md — or that overstates it. Quote the claim, quote the contradicting/missing evidence, and give the corrected wording.
2. CORRECTNESS BUGS in src/condition/*.py (especially evals.py, gate_a.py, gate_b.py, lint.py, dashboard.py, activity.py, cli.py, apply.py): concrete inputs -> wrong output. Especially check that the evals are fair (no strawman "naive" baseline, ground truth really guaranteed, "users_protected" not double-counting in a misleading way, "flagsmith_alone" basis honest).
3. STATISTICS problems in Gate A (estimator, bootstrap, Holm, NOT_ENOUGH_DATA, train/test leakage).
4. SECURITY / PUBLISHING risks: secrets, tokens, passwords, private emails, absolute local paths, anything that must not go into a public repo; anything in .gitignore that is missing.
5. Broken reproduction steps in README quickstart (commands that don't exist, wrong flags, wrong order).

Output: a prioritized list. For each item: severity (MUST-FIX before publishing / SHOULD-FIX / NIT), file:line or quote, the problem, the exact fix. Do not invent issues: if you are unsure, say "unsure" and why. Do not invent numbers. End with a verdict: is it safe to publish as-is after the MUST-FIX items?
