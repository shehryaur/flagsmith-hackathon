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
    return f"{100 * x:+.1f} pts".replace("-", "−")


def _policy(name: str | None) -> str:
    return POLICY_WORDS.get(name or "", f"'{name}'")


def _run(argv: list[str], rc: int) -> str:
    ctx = _arg(argv, "--context", "global")
    rep = _load(RUN / ctx / "report.json")
    label = {"global": "Rule test", "womens_campaign": "Women's-email rule test"}.get(ctx, f"Rule test ({ctx})")
    if rc != 0 or not rep:
        return f"{label} did not finish."
    rows = [r for r in rep["rows"] if r.get("verdict") != "BASELINE"]
    passed = sum(r["verdict"] == "PASS" for r in rows)
    line = f"{label}: {len(rows)} rules, {passed} passed."
    best = max(rows, key=lambda r: (r.get("gate_a") or {}).get("train_gain", float("-inf")), default=None)
    g = (best or {}).get("gate_a") or {}
    if ctx == "global" and g.get("train_gain") is not None and g.get("gain") is not None:
        line += f" Best rule: {_pts(g['train_gain'])} → {_pts(g['gain'])} on new customers."
    rec = rep.get("recommendation") or {}
    if ctx == "global" and rec.get("action") == "dont_segment":
        line += f" Use {_policy(rec.get('policy')).replace('the ', '', 1)}."
    if ctx == "global":
        how = (f"Built on {rep['n_train']:,} customers, scored on the other {rep['n_test']:,}. To pass, a rule must "
               f"beat every simple option (Men's email, Women's email, no email for everyone) on the second half, "
               f"with statistical confidence.")
    else:
        how = "Same test, Women's email vs no email, counting a small cost for every email sent."
    return line + "\n" + how


def _gate_b(argv: list[str], rc: int) -> str:
    run_dir = Path(_arg(argv, "--run-dir", "run"))
    plan = _load(Path(_arg(argv, "--out", str(run_dir / "plan.json"))))
    if rc == 1 or not plan:
        return "Plan refused: the rule did not pass.\nOnly rules that passed the test can become a plan."
    gb = plan.get("gate_b") or {}
    codes = {f["code"]: f for f in gb.get("findings", []) if f.get("severity") == "block"}
    if gb.get("blocking"):
        if "F1" in codes:
            return (f"Blocked: {codes['F1']['count']:,} users would switch email mid-experiment.\n"
                    f"Ran Flagsmith's engine for all {gb.get('population', 0):,} users, before and after the change. "
                    f"Even with the same split, a new rule reshuffles users, and Flagsmith drops anyone who saw two emails.")
        if "F7" in codes:
            return (f"Blocked: {codes['F7']['count']:,} users would leave the experiment's A/B split.\n"
                    f"Ran Flagsmith's engine for all {gb.get('population', 0):,} users, before and after the change. "
                    f"This rule has no split, so everyone it matches gets one email and leaves the test.")
        return "Blocked by the safety check."
    return (f"Safety check passed: running experiment untouched.\nSame engine check for all {gb.get('population', 0):,} users: "
            f"the plan only adds a new flag.")


def _approve(argv: list[str], rc: int) -> str:
    if rc != 0:
        return "Approval refused.\nA plan with a blocking problem can never be approved."
    main = "Approved (the script answers yes for the person)." if "--yes" in argv else "Approved by a person."
    return main + "\nThe plan is sealed with a fingerprint, so what gets written is exactly what was approved."


def _apply(argv: list[str], rc: int) -> str:
    if rc != 0:
        return "Write refused.\nNothing is written without an approved plan."
    applied = _load(Path(_arg(argv, "--run-dir", "run")) / "applied.json") or {}
    if "--dry-run" in argv or applied.get("dry_run"):
        return "Dry run: nothing written."
    created = ", ".join(v for c in applied.get("created", []) for v in c.values()) or "nothing"
    return f"Written to Flagsmith: {created}.\nUsing Flagsmith's official command-line tool; every write is logged."


def _verify(argv: list[str], rc: int) -> str:
    v = _load(Path(_arg(argv, "--run-dir", "run")) / "verify.json")
    if not v:
        return "Check did not finish."
    o, lv = v["offline"], v["live"]
    return (f"Checked: {o['agree']:,}/{o['units']:,} users correct. Live server: {lv['agree']}/{lv['sampled']}.\n"
            f"Read the flag back from Flagsmith, ran its engine for every user, and asked the live server about "
            f"{lv['sampled']} random users.")


def _rollback(argv: list[str], rc: int) -> str:
    return "Nothing to undo." if rc != 0 else "Undone: Flagsmith is back to how it was.\nRemoves only what this plan created, using the write log."


def _proof(argv: list[str], rc: int) -> str:
    d = _load(RUN / "live_f1_excluded.json") or {}
    f1, obs = d.get("f1") or {}, d.get("flagsmith_excluded_identities")
    if rc != 0 or obs is None or f1.get("predicted") is None:
        return "Live check did not finish."
    return (f"Live check: predicted {f1['predicted']:,} dropped users. Flagsmith counted {obs:,}.\n"
            f"On a separate {d.get('n', 0):,}-user test experiment: made a change, predicted the drop with Flagsmith's "
            f"engine before saving, then read Flagsmith's own 'excluded identities' count.")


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
