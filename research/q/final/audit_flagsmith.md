You have the full Flagsmith source (server, flag-engine, CLI, SDKs) in the bundle. Attached are README.md, NOTES.md, src/condition/gate_b.py, src/condition/lint.py, src/condition/evals.py and skills/condition/references/flagsmith-traps.md of "Condition", a project that claims specific Flagsmith behaviours (findings F1–F12 and the lint rules) and claims in its evals that "Flagsmith alone accepts these changes with no warning".

Adversarially verify every Flagsmith-behaviour claim against the actual source. For each of F1, F2, F3, F4, F5, F6, F7, F8, F9, F10, F11, F12 and each extra lint rule (IN on float, IN "a, b" whitespace, bool EQUAL "FALSE"/"0"/"no", NOT_CONTAINS on non-string), and each eval case's "flagsmith_alone" claim (accepted, no warning — e.g. does the Flagsmith API/dashboard/serializer validate or warn for any of these?):
- verdict: CONFIRMED / WRONG / OVERSTATED / UNSURE
- cite file path + function in the Flagsmith source that proves it
- if WRONG/OVERSTATED: the exact corrected wording for README.

Also flag anything else in README.md about Flagsmith (versions, API endpoints, experiment semantics, excluded identities, SRM, warehouse) that is wrong. Do not invent; say UNSURE when the source doesn't settle it. Be concise: a table plus short notes.
