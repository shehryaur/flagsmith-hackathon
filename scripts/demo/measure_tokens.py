"""Track 04: measure what the agent reads, full output vs the projection SKILL.md uses.

Runs the real commands against the live instance (the deploy steps run in run/tokens and are rolled
back at the end; the script answers approve with --yes on the human's behalf). Tokens are counted
with tiktoken ``o200k_base``: a public BPE used as a proxy, NOT Claude's tokenizer, so read the
numbers as relative sizes (ratios), with absolute counts accurate to roughly +-15%.

    uv run python scripts/demo/measure_tokens.py            # writes docs/TOKENS.md
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import tiktoken

ROOT = Path(__file__).resolve().parents[2]
ENC = tiktoken.get_encoding("o200k_base")
RUN = "run/tokens"
sys.path.insert(0, str(ROOT / "src"))
from condition.apply import cli_env

ENV = cli_env()


def tok(s: str) -> int:
    return len(ENC.encode(s))


def sh(cmd: str, ok=(0,)) -> str:
    p = subprocess.run(cmd, shell=True, cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=600, check=False)
    if p.returncode not in ok:
        raise SystemExit(f"{cmd}\n-> rc={p.returncode}\n{p.stderr[-2000:]}")
    return p.stdout


def jq(data: str, expr: str) -> str:
    return subprocess.run(["jq", "-c", expr], input=data, capture_output=True, text=True, check=True).stdout


SKILL = (ROOT / "skills/condition/SKILL.md").read_text()
RUN_PROJ = '{rec: .recommendation.text, rows: [.rows[] | {c: .candidate[0:60], v: .verdict}]}'
PLAN_PROJ = '{plan_hash, feature, new_feature, default, segments, blocking, findings, notes}'
VERIFY_PROJ = '{ok, off: .offline.agreement, reaudit: .reaudit.blocking, live: "\\(.live.agree)/\\(.live.sampled)"}'
DOC_PROJ = '[.feature_states[] | {f: .feature.name, v: .feature_state_value, on: .enabled}]'

rows: list[tuple[str, str, int, str, int]] = []  # what, full cmd, full tokens, projected cmd, projected tokens


def pair(what: str, full_cmd: str, full: str, proj_cmd: str, proj: str) -> None:
    rows.append((what, full_cmd, tok(full), proj_cmd, tok(proj)))


# 1. environment document
doc = sh("flagsmith environment document")
doc_p = sh(f"flagsmith environment document --jq '{DOC_PROJ}'")
pair("environment document", "flagsmith environment document", doc, "--jq '<feature, value, enabled>'", doc_p)
# 2. evaluate
ev_all = sh("flagsmith evaluate --identity h00042 --trait womens=true --json")
ev_one = sh("flagsmith evaluate email_campaign --identity h00042 --trait womens=true --json")
ev_val = sh("flagsmith evaluate email_campaign --identity h00042 --trait womens=true --jq .value")
pair("evaluate (all flags)", "evaluate --identity --json", ev_all, "evaluate email_campaign --jq .value", ev_val)
pair("evaluate (one flag)", "evaluate email_campaign --json", ev_one, "evaluate email_campaign --jq .value", ev_val)
# 3. Gate A report card
run_full = sh("uv run condition run --source flagsmith --context global --seed 7 --json")
pair("condition run (Gate A report)", "condition run --json", run_full, "jq <rec + verdicts>", jq(run_full, RUN_PROJ))

# 4. the deploy half, as the skill drives it (agent reads only the projection)
sh(f"uv run condition rollback --run-dir {RUN}", ok=(0, 1))
gb = sh(f"uv run condition gate-b --report run/global --run-dir {RUN} --json")
plan_full = (ROOT / RUN / "plan.json").read_text()
pair("gate-b plan (vs full plan.json)", "cat run/plan.json", plan_full, "jq <plan summary>", jq(gb, PLAN_PROJ))
appr = sh(f"uv run condition approve --run-dir {RUN} --yes --json 2>/dev/null")
app = sh(f"uv run condition apply --run-dir {RUN} --json 2>/dev/null")
ver = sh(f"uv run condition verify --run-dir {RUN} --json")
pair("verify", "condition verify --json", ver, "jq <ok, agreement, live>", jq(ver, VERIFY_PROJ))
rb = sh(f"uv run condition rollback --run-dir {RUN} --json 2>/dev/null")

# 5. full skill-driven run: SKILL.md + every command the agent issues + what it reads back
steps_proj = [  # (exact command the skill tells the agent to write, what it reads back)
    (f"uv run condition run --source flagsmith --context global --seed 7 --json | jq -c '{RUN_PROJ}'", jq(run_full, RUN_PROJ)),
    (f"uv run condition gate-b --report run/global --json | jq -c '{PLAN_PROJ}'", jq(gb, PLAN_PROJ)),
    ("uv run condition approve --yes --json | jq -c '{approved, plan_hash}'", jq(appr, "{approved, plan_hash}")),
    ("uv run condition apply --plan-hash 0123456789ab --json | jq -c '{applied, created}'", jq(app, "{applied, created}")),
    (f"uv run condition verify --json | jq -c '{VERIFY_PROJ}'", jq(ver, VERIFY_PROJ)),
    ("uv run condition rollback --json | jq -c '{rolled_back, removed, failed}'", jq(rb, "{rolled_back, removed, failed}")),
]
steps_full = [("run", run_full), ("plan.json", plan_full), ("approve", appr), ("apply", app), ("verify", ver),
              ("rollback", rb), ("env document x2 (before/after)", doc + doc)]
cmd_tokens = sum(tok(c) for c, _ in steps_proj)
skill_total = tok(SKILL) + cmd_tokens + sum(tok(o) for _, o in steps_proj)
naive_total = cmd_tokens + sum(tok(o) for _, o in steps_full)

lines = ["# Token measurements (Track 04)", "",
         ("Measured by `uv run python scripts/demo/measure_tokens.py` against the live instance "
         "(64,000-identity experiment, `email_campaign`). Tokenizer: tiktoken `o200k_base`, a public BPE used "
         "as a **proxy** (not Claude's tokenizer): trust the ratios, treat absolute counts as ±15%."), "",
         "| Output the agent reads | Full | Tokens | Projection | Tokens | Saved |", "|---|---|---:|---|---:|---:|"]
for what, fc, ft, pc, pt in rows:
    lines.append(f"| {what} | `{fc}` | {ft:,} | `{pc}` | {pt:,} | {100 * (1 - pt / ft):.0f}% |")
lines += ["", "## A whole skill-driven run (Gate A -> plan -> approve -> apply -> verify -> rollback)", "",
          "| | Tokens |", "|---|---:|",
          f"| SKILL.md (loaded once) | {tok(SKILL):,} |",
          f"| the 6 commands the agent writes | {cmd_tokens:,} |"]
lines += [f"| read: `{c.split(' | ')[0][7:]}` (projected) | {tok(o):,} |" for c, o in steps_proj]
lines += [f"| **total, skill with --json + jq** | **{skill_total:,}** |",
          f"| same run reading full outputs (no skill, plus 2 environment documents) | {naive_total:,} |", "",
          (f"The skill run costs {skill_total / naive_total:.0%} of the naive run "
          f"({naive_total - skill_total:,} tokens less). The heavy work (128,000 engine evaluations in Gate B, "
          "64,000 in verify, Gate A bootstrap) is local code and costs no tokens."), "",
          ("Caveat: this instance's environment document is small (2 features, a few segments); on a real project "
          "it grows with every feature and segment while the projections stay constant, so the saving there is larger."), ""]
(ROOT / "docs/TOKENS.md").write_text("\n".join(lines))
print("\n".join(lines))
