"""One plain-English line per finished command, for the dashboard's live log.

Every number comes from the result file the command just wrote. ``narrate`` never raises: if a file
is missing it falls back to a neutral sentence without numbers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

RUN = Path("run")
POLICY_WORDS = {"all mens": "the Men's email to everyone", "all womens": "the Women's email to everyone",
                "all control": "no email to anyone"}


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _arg(argv: list[str], flag: str, default: str | None = None) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv and argv.index(flag) + 1 < len(argv) else default


def _pts(x: float) -> str:
    return f"{100 * x:+.1f} points"


def _policy(name: str | None) -> str:
    return POLICY_WORDS.get(name or "", f"'{name}'")


def _run(argv: list[str], rc: int) -> str:
    ctx = _arg(argv, "--context", "global")
    rep = _load(RUN / ctx / "report.json")
    question = {"global": "which email should each customer get",
                "womens_campaign": "who should get the Women's email, compared with no email"}.get(ctx, ctx)
    if rc != 0 or not rep:
        return f"Rule test ({question}) did not finish."
    rows = [r for r in rep["rows"] if r.get("verdict") != "BASELINE"]
    passed = sum(r["verdict"] == "PASS" for r in rows)
    rec = rep.get("recommendation") or {}
    line = (f"Rule test ({question}): built {len(rows)} rules on {rep['n_train']:,} customers and scored them on "
            f"{rep['n_test']:,} other customers. {passed} passed. ")
    best = max(rows, key=lambda r: (r.get("gate_a") or {}).get("train_gain", float("-inf")), default=None)
    g = (best or {}).get("gate_a") or {}
    if ctx == "global" and g.get("train_gain") is not None and g.get("gain") is not None:
        line += (f"The best-looking rule scored {_pts(g['train_gain'])} on the customers it was built from "
                 f"and {_pts(g['gain'])} on the other customers. ")
    if rec.get("action") == "dont_segment":
        line += f"Recommendation: {_policy(rec.get('policy'))}."
    elif rec.get("policy"):
        line += f"Recommendation: '{rec['policy']}'."
    return line


def _gate_b(argv: list[str], rc: int) -> str:
    run_dir = Path(_arg(argv, "--run-dir", "run"))
    plan = _load(Path(_arg(argv, "--out", str(run_dir / "plan.json"))))
    if rc == 1 or not plan:
        return "Plan refused: this rule did not pass the rule test, so no plan is built for it."
    gb = plan.get("gate_b") or {}
    codes = {f["code"]: f for f in gb.get("findings", []) if f.get("severity") == "block"}
    target = f"the flag '{plan.get('feature')}'"
    if gb.get("blocking"):
        if "F1" in codes:
            what = (f"{codes['F1']['count']:,} of {gb.get('population', 0):,} users would switch to a different "
                    f"email in the middle of the running experiment")
        elif "F7" in codes:
            what = (f"{codes['F7']['count']:,} of {gb.get('population', 0):,} users would be taken out of the "
                    f"running experiment's A/B split")
        else:
            what = "; ".join(f["message"] for f in codes.values())[:200]
        return f"Safety check on a plan for {target}, which has a running experiment: {what}. Blocked."
    pol = (plan.get("policy") or {}).get("name")
    new = " (a new flag)" if plan.get("create_feature") else ""
    return (f"Safety check on the plan '{_policy(pol)}' for {target}{new}: "
            f"the running experiment is not affected. Passed.")


def _approve(argv: list[str], rc: int) -> str:
    if rc != 0:
        return "Approval refused: the plan is blocked by the safety check."
    if "--yes" in argv:
        return "Approved. (In this recording the script answers 'yes' for the person.)"
    return "Approved by a person."


def _apply(argv: list[str], rc: int) -> str:
    if rc != 0:
        return "Write refused: the plan was never approved."
    applied = _load(Path(_arg(argv, "--run-dir", "run")) / "applied.json") or {}
    if "--dry-run" in argv or applied.get("dry_run"):
        return "Dry run: nothing was written to Flagsmith."
    created = ", ".join(v for c in applied.get("created", []) for v in c.values()) or "nothing"
    return f"Written to Flagsmith with the Flagsmith command-line tool: created {created}."


def _verify(argv: list[str], rc: int) -> str:
    v = _load(Path(_arg(argv, "--run-dir", "run")) / "verify.json")
    if not v:
        return "Check did not finish."
    o, lv = v["offline"], v["live"]
    return (f"Checked: {o['agree']:,} of {o['units']:,} users get exactly the planned email (Flagsmith's engine), "
            f"and the live Flagsmith server agrees for {lv['agree']} of {lv['sampled']} users asked.")


def _rollback(argv: list[str], rc: int) -> str:
    if rc != 0:
        return "Nothing to undo."
    applied = _load(Path(_arg(argv, "--run-dir", "run")) / "applied.json") or {}
    removed = ", ".join(v for c in applied.get("created", []) for v in c.values()) or "what was created"
    return f"Undone: removed {removed}. Flagsmith is back to how it was."


def _proof(argv: list[str], rc: int) -> str:
    d = _load(RUN / "live_f1_excluded.json") or {}
    f1, obs = d.get("f1") or {}, d.get("flagsmith_excluded_identities")
    if rc != 0 or obs is None or f1.get("predicted") is None:
        return "Live check did not finish."
    verdict = "Exact match." if d.get("match") else "They differ."
    return (f"Live check on a separate {d.get('n', 0):,}-user test experiment: before the change was saved, Condition "
            f"predicted {f1['predicted']:,} users would be dropped from the experiment. Flagsmith counted "
            f"{obs:,}. {verdict}")


NARRATORS = {"run": _run, "gate-b": _gate_b, "approve": _approve, "apply": _apply, "verify": _verify,
             "rollback": _rollback, "proof": _proof}


def narrate(command: str, argv: list[str], rc: int | None) -> str | None:
    fn = NARRATORS.get(command)
    if fn is None:
        return None
    try:
        return fn(list(argv), int(rc or 0))
    except Exception:  # noqa: BLE001 - narration must never break a command
        return None
