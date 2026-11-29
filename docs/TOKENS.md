# Token measurements (Track 04)

Measured by `uv run python scripts/demo/measure_tokens.py` against the live instance (64,000-identity experiment, `email_campaign`). Tokenizer: tiktoken `o200k_base`, a public BPE used as a **proxy** (not Claude's tokenizer): trust the ratios, treat absolute counts as ±15%.

| Output the agent reads | Full | Tokens | Projection | Tokens | Saved |
|---|---|---:|---|---:|---:|
| environment document | `flagsmith environment document` | 971 | `--jq '<feature, value, enabled>'` | 16 | 98% |
| evaluate (all flags) | `evaluate --identity --json` | 85 | `evaluate email_campaign --jq .value` | 3 | 96% |
| evaluate (one flag) | `evaluate email_campaign --json` | 47 | `evaluate email_campaign --jq .value` | 3 | 94% |
| condition run (Gate A report) | `condition run --json` | 6,538 | `jq <rec + verdicts>` | 184 | 97% |
| gate-b plan (vs full plan.json) | `cat run/plan.json` | 719 | `jq <plan summary>` | 79 | 89% |
| verify | `condition verify --json` | 258 | `jq <ok, agreement, live>` | 22 | 91% |

## A whole skill-driven run (Gate A -> plan -> approve -> apply -> verify -> rollback)

| | Tokens |
|---|---:|
| SKILL.md (loaded once) | 914 |
| the 6 commands the agent writes | 199 |
| read: `condition run --source flagsmith --context global --seed 7 --json` (projected) | 184 |
| read: `condition gate-b --report run/global --json` (projected) | 79 |
| read: `condition approve --yes --json` (projected) | 39 |
| read: `condition apply --plan-hash 0123456789ab --json` (projected) | 16 |
| read: `condition verify --json` (projected) | 22 |
| read: `condition rollback --json` (projected) | 19 |
| **total, skill with --json + jq** | **1,472** |
| same run reading full outputs (no skill, plus 2 environment documents) | 9,904 |

The skill run costs 15% of the naive run (8,432 tokens less). The heavy work (128,000 engine evaluations in Gate B, 64,000 in verify, Gate A bootstrap) is local code and costs no tokens.

Caveat: this instance's environment document is small (2 features, a few segments); on a real project it grows with every feature and segment while the projections stay constant, so the saving there is larger.
