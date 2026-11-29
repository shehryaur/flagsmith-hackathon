## Audit: README.md + dashboard.html vs attached evidence

**1. MUST-FIX (reconcile before publishing)** - README §6b, evals table
- Claim: `"Excluded identities" predicted, live | – | 3/3 exact (563, 567, 551); F12 999, 1,002, 974`
- Evidence: §1 says `577 / 553 / 563`; NOTES says `3 runs: gate_b predicted 577 / 553 / 563 = live flips = Flagsmith excluded_identities 577 / 553 / 563` and F12 throwaways `987, 1026, 1000, 1014, 1023, 999`. No attached file contains `567`, `551`, `1,002` or `974`.
- Replacement: `3/3 exact (577, 553, 563)` and either drop the F12 numbers or quote NOTES's set. (Unsure whether the §6b numbers are a later run; if so, cite its file.)

**2. SHOULD-FIX** - README §4
- Claim: `F1–F12 are Flagsmith behaviours; Gate B blocks them before writing.`
- Evidence: evals_snapshot summary `"harmful": 10, "caught": 10, "blocked": 8`; F6 and F2 are `"blocked": false, "severity": "warn"`. NOTES: F8–F10 are code-verified only.
- Replacement: `Gate B catches them before writing (eval: 10/10 caught, 8 blocked, 2 warned).`

**3. SHOULD-FIX** - dashboard.html, "Flagsmith alone vs. with Condition" (wrong flag served)
- Claim: rendered `0` in the + Condition column, sub-label `8 blocked, 2 warned before save`
- Evidence: evals_snapshot F6 `"blocked": false` (13,401 users affected), F2 `"blocked": false` (1,308); `users_protected` (248,168) counts warned cases as protected.
- Replacement: show `0 blocked; 14,709 users only warned (F6 13,401 + F2 1,308)`.

**4. SHOULD-FIX** - README §6 quickstart
- Claim: `uv run pytest                                         # 124 tests`
- Evidence: NOTES Gate A: `bare uv run pytest also collects vendor/ and errors; pyproject needs [tool.pytest.ini_options] testpaths = ["tests"] (not my file)`; the notes show `39 passed`, 52 Gate B tests, 10 ingest tests, not 124.
- Replacement: `uv run pytest tests` (drop `124` unless regenerated; the dashboard `--tests` tile is the count's home). Unsure whether `testpaths` was added after that note.

**5. SHOULD-FIX** - README §6
- Claim: `scripts/demo/full_demo.sh ... (~46 s, exit 0)`
- Evidence: NOTES Integration: `scripts/demo/full_demo.sh # whole PLAN §6 story, unattended, ~56 s, exit 0`
- Replacement: `(~56 s, exit 0)` or re-measure and update both files.

**6. NIT** - README §5
- Claim: `SubQ (subq-savant-1.4, a long-context model) read the entire Flagsmith source (~1.2M tokens) in every pass. It critiqued the plan over five rounds`
- Evidence: no evidence found for the model id, ~1.2M tokens or five rounds (NOTES only has "What SubQ's draft got wrong").
- Replacement: `SubQ read the Flagsmith source, critiqued the plan, and drafted the modules; each agent documented what SubQ got wrong (NOTES.md).`

**7. NIT** - README §6
- Claim: `uv run condition replay --refresh --wait`
- Evidence: NOTES Replay documents `--persist-identities`, `--limit`, `--purge`, `--prefix`, `--span-minutes`, `--dry-run`, `--verify-only`; refresh is `experiment.py --refresh` or `--verify-only`.
- Replacement: `uv run condition replay && uv run python scripts/infra/experiment.py --refresh` (or document the flags). Unsure whether the CLI wrapper added them.

**8. NIT** - README §3, F2 row
- Claim: `known issue flagsmith-engine#207`
- Evidence: no evidence found in the attached files (NOTES only says F2 is offline engine-verified).
- Replacement: `a known upstream flagsmith-engine issue` (keep `#207` only with a cited source).

**9. NIT** - README §8
- Claim: `The demo says so on screen.` (about the 2008 → now replay)
- Evidence: demo_output.txt only shows `Hillstrom replay: control=none (no email), variants mens/womens`; no 2008/now line.
- Replacement: `The feature description and README say it is a replay of the 2008 Hillstrom data.`

**10. NIT** - README §6b
- Claim: `No number on it is typed in by hand.`
- Evidence: dashboard.html hardcodes `same 50/50 weights` (f1Note) and `64k users each` (versus).
- Replacement: `Every live number comes from run files or the API (a few design constants, e.g. 64k users, appear in labels).`

**11. NIT** - README §7
- Claim: `The recommended baseline is chosen on train, never on the held-out set.`
- Evidence: no evidence found in NOTES; the report shows train and held-out gains but not how `best_baseline` is chosen. Unsure.
- Replacement: keep only with a code/test citation, else drop the sentence.

**12. NIT** - README §3, F1 row
- Claim: `~50% of the users it captures switch variant`
- Evidence: NOTES's 48–53% is the 2-arm A/B (`live_f1`); the demo's 3-arm case re-bucketed `23,321` of `35,182` matched (~66%).
- Replacement: `~50% in the 2-arm A/B (48–53%); ~2/3 in a 3-arm split (23,321 of 35,182)`.

**Verdict:** the headline numbers (§1, Gate A table, eval summary) are backed; fix the §6b excluded-identities row, the "blocks" shorthand and the dashboard's `0`, and run `pytest tests`.