"""``condition``: one entry point over the pipeline (docs/INTERFACES.md ## CLI).

``run``, ``replay``, ``ingest`` and ``lint`` forward their arguments to the module's own
``main(argv)`` (so ``condition run --help`` is Gate A's help). The deploy half lives here:
``gate-b`` (compile + simulate + Gate B -> run/plan.json), ``approve``, ``apply``, ``verify``,
``rollback``, ``findings``. Every subcommand takes ``--json``; JSON goes to stdout, human text
to stderr when ``--json`` is set. Exit codes: 0 ok, 1 refused/error, 2 Gate B blocking or
verification failed.
"""

from __future__ import annotations

import argparse
import importlib
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PASSTHROUGH = {
    "run": ("condition.gate_a", "Gate A: prereg -> candidates -> held-out test -> report card (--source --context --seed)"),
    "replay": ("condition.replay", "Replay Hillstrom into the live Flagsmith (events + identities)"),
    "ingest": ("condition.ingest", "Units from Flagsmith's own events table"),
    "eval": ("condition.evals", "Before/after evals: Flagsmith alone vs with Condition (fake wins, silent breaks)"),
    "dashboard": ("condition.dashboard", "Live web dashboard (updates as you run commands): condition dashboard [--port 8765]"),
}
FINDINGS_OFFLINE = ["f1_rebucket.py", "f2_regex_anchor.py", "f4_f5_coercion.py"]


def _out(args: argparse.Namespace, data: Any, text: str | None = None) -> None:
    if args.json:
        print(json.dumps(data, indent=1, default=str))
    elif text is not None:
        print(text)


def _echo(args: argparse.Namespace):
    return (lambda s: print(s, file=sys.stderr)) if args.json else print


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="condition", description="Condition: vet Flagsmith segments before they ship.")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for name, (_, help_text) in PASSTHROUGH.items():
        sub.add_parser(name, help=help_text, add_help=False)

    def cmd(name: str, help_text: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_text, description=help_text)
        sp.add_argument("--json", action="store_true", help="machine-readable output on stdout")
        sp.add_argument("--run-dir", default="run")
        return sp

    g = cmd("gate-b", "Compile a policy, simulate it on the live document, run Gate B -> run/plan.json "
                      "(or compare two documents with --before/--after)")
    g.add_argument("--policy", help="Policy JSON file")
    g.add_argument("--report", help="Gate A output dir (run/<context>): deploys its recommended action (PASS policy or baseline)")
    g.add_argument("--candidate", help="with --report: a specific candidate (non-PASS needs --override-verdict)")
    g.add_argument("--override-verdict", help="deploy a non-PASS --candidate: must equal its verdict (recorded)")
    g.add_argument("--reason", help="with --override-verdict: why (recorded in the approved plan)")
    g.add_argument("--feature", default="email_campaign_policy",
                   help="deploy target (default: a NEW feature, created by apply)")
    g.add_argument("--keep-split", action="store_true", help="copy the serving split into the overrides (F7 fix)")
    g.add_argument("--population", default="units", help="units (64k, events) | persisted | FILE.json")
    g.add_argument("--before", help="raw mode: environment document before")
    g.add_argument("--after", help="raw mode: environment document after")
    g.add_argument("--running-feature", action="append", default=[], help="raw mode: running-experiment feature")
    g.add_argument("--out", help="plan path (default RUN_DIR/plan.json)")

    a = cmd("approve", "Show plan + Gate B, ask [y/N], seal run/approved_plan.json")
    a.add_argument("--plan", help="default RUN_DIR/plan.json")
    a.add_argument("--yes", action="store_true", help="the human already said yes (scripted demo only)")
    a.add_argument("--allow-rebucket", action="store_true")

    ap = cmd("apply", "Write the approved plan through the flagsmith CLI")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--plan-hash", help="refuse unless the approved plan's hash starts with this")
    ap.add_argument("--allow-rebucket", action="store_true")

    r = cmd("rollback", "Remove exactly what apply created (overrides, segments, feature)")
    r.add_argument("--dry-run", action="store_true")

    v = cmd("verify", "Re-pull, re-audit, offline policy parity on every unit, live evaluate parity")
    v.add_argument("--population", default="units")
    v.add_argument("--live-sample", type=int, default=50)
    v.add_argument("--seed", type=int, default=7)

    li = cmd("lint", "Static lint of segment rules (F3-F6, limits): a rules file or a plan's segments")
    li.add_argument("rules", nargs="?", help="segment rules JSON (CLI single-rule or API list form)")
    li.add_argument("--plan", help="lint every segment of a plan.json instead")
    li.add_argument("--trait-types", help='JSON {"trait": "str|int|float|bool"}')

    f = cmd("findings", "Reproduce the Flagsmith findings (engine scripts in scripts/findings)")
    f.add_argument("--live", action="store_true", help="also run live_*.py (write throwaway features)")
    f.add_argument("--dir", default="scripts/findings")
    return p


def cmd_gate_b(args: argparse.Namespace) -> int:
    from condition import approve as ap
    from condition.apply import environment_document, experiment_features, write_json
    from condition.gate_b import check_change
    from condition.harness import load_document

    population, src = ap.load_population(args.population)
    if args.before or args.after:
        if not (args.before and args.after):
            raise SystemExit("raw mode needs both --before and --after")
        rep = check_change(load_document(args.before), load_document(args.after), population,
                           running_experiment_features=set(args.running_feature))
        for f in rep["findings"]:
            f["examples"] = f.get("examples", [])[:5]
        _out(args, rep, "\n".join([f"Gate B: {'BLOCKING' if rep['blocking'] else 'not blocking'}, {rep['flips']} flips"]
                                  + [f"  [{f['severity']}] {f['code']} ({f['count']}): {f['message']}"
                                     for f in rep["findings"]]))
        return 2 if rep["blocking"] else 0
    policy, prov = ap.load_policy(args.policy, args.report, args.candidate,
                                   override_verdict=args.override_verdict, reason=args.reason)
    plan = ap.make_plan(policy, args.feature, doc_before=environment_document(), population=population,
                        population_source=src, experiments=experiment_features(), provenance=prov,
                        keep_split=args.keep_split, run_dir=args.run_dir)
    path = write_json(args.out or Path(args.run_dir) / "plan.json", plan)
    _out(args, {**ap.plan_to_json_summary(plan), "plan": str(path)}, ap.render(plan) + f"\n-> {path}")
    if plan["gate_b"]["blocking"]:
        _echo(args)(f"BLOCKED: Gate B found blocking issues; `condition approve` will refuse this plan ({path}).")
    return 2 if plan["gate_b"]["blocking"] else 0


def cmd_approve(args: argparse.Namespace) -> int:
    from condition.approve import approve

    res = approve(args.run_dir, plan_path=args.plan, assume_yes=args.yes, allow_rebucket=args.allow_rebucket,
                  echo=_echo(args))
    _out(args, res)
    return 0 if res["approved"] else 1


def cmd_apply(args: argparse.Namespace) -> int:
    from condition.apply import apply

    res = apply(args.run_dir, plan_hash_prefix=args.plan_hash, dry_run=args.dry_run,
                allow_rebucket=args.allow_rebucket, echo=_echo(args))
    _out(args, res, f"{'dry run: nothing written' if args.dry_run else 'applied'} plan {res['plan_hash'][:12]} "
                    f"to {res['feature']!r}; created {res['created']}; log {res['log']}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    from condition.apply import rollback

    res = rollback(args.run_dir, dry_run=args.dry_run, echo=_echo(args))
    _out(args, res, f"rolled back plan {res['plan_hash'][:12]}: removed {res['removed']}"
                    + (f"; FAILED {res['failed']}" if res["failed"] else ""))
    return 0 if not res["failed"] else 1


def cmd_verify(args: argparse.Namespace) -> int:
    from condition.approve import load_population
    from condition.verify import verify

    population, src = load_population(args.population)
    rep = verify(args.run_dir, population=population, population_source=src, live_sample=args.live_sample,
                 seed=args.seed)
    o, ra, lv = rep["offline"], rep["reaudit"], rep["live"]
    _out(args, rep, "\n".join([
        f"verify {rep['feature']!r} plan {rep['plan_hash'][:12]}: {'OK' if rep['ok'] else 'FAILED'}",
        f"  offline engine vs policy: {o['agree']}/{o['units']} agree; served {o['served']}",
        (f"  re-audit Gate B: {'BLOCKING' if ra['blocking'] else 'not blocking'}; flips predicted "
         f"{ra['flips_predicted']}, actual {ra['flips_actual']}"),
        f"  live `flagsmith evaluate` vs offline: {lv['agree']}/{lv['sampled']} agree; served {lv['served']}"]))
    return 0 if rep["ok"] else 2


def cmd_lint(args: argparse.Namespace) -> int:
    from condition.apply import read_json
    from condition.lint import lint_rules

    types_ = read_json(args.trait_types, "trait types") if args.trait_types else None
    if args.plan:
        targets = {s["segment_name"]: s["rules"] for s in read_json(args.plan, "plan")["specs"]}
    elif args.rules:
        targets = {args.rules: read_json(args.rules, "rules file")}
    else:
        raise SystemExit("give a rules file or --plan")
    res = {name: lint_rules(rules, types_) for name, rules in targets.items()}
    _out(args, res, "\n".join(f"{n}: " + ("clean" if not fs else "; ".join(
        f"[{f['severity']}] {f['code']}: {f['message']}" for f in fs)) for n, fs in res.items()))
    return 2 if any(f["severity"] == "block" for fs in res.values() for f in fs) else 0


def cmd_findings(args: argparse.Namespace) -> int:
    d = Path(args.dir)
    scripts = [d / s for s in FINDINGS_OFFLINE if (d / s).exists()]
    if args.live:
        scripts += sorted(p for p in d.glob("live_*.py") if p.name != "live_common.py")
    rows = []
    for s in scripts:
        proc = subprocess.run([sys.executable, str(s)], capture_output=True, text=True, timeout=600, check=False)
        rows.append({"script": str(s), "rc": proc.returncode, "output": (proc.stdout + proc.stderr).strip()})
    _out(args, rows, "\n".join(f"== {r['script']} (rc={r['rc']})\n{r['output']}" for r in rows))
    return 0 if all(r["rc"] == 0 for r in rows) else 1


HANDLERS = {"gate-b": cmd_gate_b, "approve": cmd_approve, "apply": cmd_apply, "rollback": cmd_rollback,
            "verify": cmd_verify, "findings": cmd_findings,
            "lint": cmd_lint}


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "dashboard"):
        return _main(argv)
    from condition.activity import Run

    with Run(argv) as r:
        r.rc = _main(argv)
    return r.rc


def _main(argv: list[str]) -> int:
    if argv and argv[0] in PASSTHROUGH:
        mod_name = PASSTHROUGH[argv[0]][0]
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError:
            print(f"error: {mod_name} is not available yet", file=sys.stderr)
            return 1
        return int(mod.main(argv[1:]) or 0)
    args = build_parser().parse_args(argv)
    from condition.apply import ApplyError

    try:
        return HANDLERS[args.command](args)
    except ApplyError as e:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(e), "refused": True}))
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
