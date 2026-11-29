"""Plan (compile -> simulated document -> Gate B) and the human gate (PLAN §3.2 stages 5-7).

``make_plan`` turns one Policy into a deploy plan for one feature and runs Gate B on it:
``doc_before`` = the live ``flagsmith environment document``; ``doc_after`` = the same document
with the compiled segments and fixed-value overrides added (``condition.compile``); population =
real identities' traits. ``approve`` shows the plan and Gate B, asks ``[y/N]``, and only then
writes ``run/approved_plan.json`` sealed with ``plan_hash``. It refuses a blocking Gate B.

Deploy rules (§3.3) as defaults: the target is a NEW feature (``email_campaign_policy``,
STANDARD, string value, default = the policy default), so overrides are fixed values with no
variant hashing and the running experiment's feature is untouched. Targeting an existing feature
puts the new overrides first (priorities 0..n-1) and shifts that feature's existing overrides
behind them, which is what ``flagsmith flag reorder`` would do; ``keep_split`` copies the serving
split into the overrides (the "fix F7" option), which exposes F1 instead.
"""

from __future__ import annotations

import copy
import getpass
import hashlib
import os
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from condition.apply import (
    APPROVED_NAME,
    PLAN_NAME,
    RUN_DIR,
    ApplyError,
    canonical,
    guard_running_experiment,
    now_iso,
    plan_hash,
    read_json,
    write_json,
)

DEFAULT_FEATURE = "email_campaign_policy"


class ApprovalError(ApplyError):
    """Nothing was approved."""


# ---- inputs ------------------------------------------------------------------------------------

def load_policy(policy: str | None = None, report: str | None = None, candidate: str | None = None, *,
                override_verdict: str | None = None, reason: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """(policy, provenance). The deployable artifact of a Gate A run is its RECOMMENDED ACTION: a PASS
    policy (segments) or a baseline ("everyone gets X": no segments, just the default). Any other
    candidate needs ``override_verdict`` equal to its actual verdict plus a ``reason``; both are
    recorded in the plan and shown in red at approval. A policy file is marked "not Gate A vetted"."""
    if policy:
        data = read_json(policy, "policy file")
        pol = data.get("policy", data)
        if not isinstance(pol, dict) or "rules" not in pol or "default" not in pol:
            raise ApprovalError(f"{policy} is not a Policy ({{name, rules, default}})")
        return pol, {"from": str(policy), "gate_a_verdict": None,
                     "warning": "policy file: not vetted by Gate A in this run"}
    if not report:
        raise ApprovalError("give --policy FILE or --report RUN_DIR")
    d = Path(report)
    rep = read_json(d / "report.json" if d.is_dir() else d, "Gate A report")
    cands = read_json((d if d.is_dir() else d.parent) / "candidates.json", "candidates")
    rec = rep.get("recommendation") or {}
    name = candidate or rec.get("policy")
    if not name:
        raise ApprovalError(f"Gate A made no recommendation ({rec.get('text', '?')}); nothing to deploy")
    row = next((r for r in rep.get("rows", []) if r.get("candidate") == name), None)
    verdict = row and row.get("verdict")
    prov: dict[str, Any] = {"from": str(d), "candidate": name, "gate_a_verdict": verdict,
                            "recommendation": rec.get("text"), "candidates_sha256": cands.get("sha256"),
                            "reason": row and row.get("reason")}
    recommended = name == rec.get("policy") and rec.get("action") in ("ship_policy", "dont_segment")
    if not (recommended or verdict == "PASS"):
        if not override_verdict or override_verdict != verdict or not (reason or "").strip():
            raise ApprovalError(
                f"candidate {name!r} is {verdict}, not PASS or the recommended action; refusing to plan it. "
                f"To deploy it anyway pass --override-verdict {verdict} --reason \"...\" (recorded and shown at approval).")
        prov["override"] = {"verdict": verdict, "reason": reason.strip()}
    pol = next((p for p in cands.get("policies", []) if p.get("name") == name), None)
    if pol is None:
        raise ApprovalError(f"candidate {name!r} not in candidates.json")
    return pol, prov


def load_population(spec: str = "units") -> tuple[list[dict[str, Any]], str]:
    """``units`` = every exposed identity's traits from Flagsmith's events (64,000);
    ``persisted`` = identities persisted in Flagsmith (their stored traits); else a JSON file."""
    if spec == "units":
        from condition.ingest import load_units_from_flagsmith

        units, _ = load_units_from_flagsmith()
        return [{"identifier": u["identifier"], "traits": u["traits"]} for u in units], \
            "units: traits of every exposed identity (Flagsmith events table)"
    if spec == "persisted":
        from condition.harness import load_persisted_population

        return load_persisted_population(), "persisted: identities + traits stored in Flagsmith"
    data = read_json(spec, "population file")
    data = data.get("population", data) if isinstance(data, dict) else data
    return [{"identifier": u["identifier"], "traits": u.get("traits") or {}} for u in data], f"file: {spec}"


# ---- doc_after ---------------------------------------------------------------------------------

def _feature_states(doc: Mapping[str, Any], feature: str) -> tuple[dict | None, list[tuple[dict, dict]]]:
    env = next((fs for fs in doc["feature_states"] if fs["feature"]["name"] == feature), None)
    segs = [(s, fs) for s in doc["project"]["segments"] for fs in s.get("feature_states") or []
            if fs["feature"]["name"] == feature]
    return env, sorted(segs, key=lambda p: (p[1].get("feature_segment") or {}).get("priority", 0))


def simulate(doc_before: Mapping[str, Any], specs: Sequence[Mapping[str, Any]], feature: str,
             default_value: str, *, keep_split: bool = False) -> dict[str, Any]:
    """``doc_before`` + the plan, in environment-document form (what the CLI writes would produce)."""
    from condition.compile import to_environment_document

    doc = copy.deepcopy(dict(doc_before))
    env_fs, existing = _feature_states(doc, feature)
    ids = [fs["django_id"] for fs in doc["feature_states"]] + [fs["django_id"] for _, fs in existing] + [0]
    if env_fs is None:  # feature create --value <default> --enabled
        fid = max([fs["feature"]["id"] for fs in doc["feature_states"]] + [0]) + 1000
        doc["feature_states"].append({
            "django_id": max(ids) + 1000, "enabled": True, "featurestate_uuid": str(uuid.uuid4()),
            "feature": {"id": fid, "name": feature, "type": "STANDARD"}, "feature_segment": None,
            "feature_state_value": default_value, "multivariate_feature_state_values": []})
    elif env_fs["feature_state_value"] != default_value:  # flag update <f> --value <default>
        env_fs["feature_state_value"] = default_value
    for _, fs in existing:  # new overrides go first
        fs["feature_segment"]["priority"] = fs["feature_segment"].get("priority", 0) + len(specs)
    after = to_environment_document(specs, feature, default_value, base_doc=doc,
                                    first_segment_id=max(ids) + 10_000)
    if keep_split and env_fs is not None and specs:
        src = existing[0][1] if existing else env_fs
        for seg in after["project"]["segments"][-len(specs):]:
            for fs in seg["feature_states"]:
                fs["feature"]["type"] = src["feature"]["type"]
                fs["feature_state_value"] = src["feature_state_value"]
                fs["multivariate_feature_state_values"] = [
                    {**mv, "id": 900_000 + i, "mv_fs_value_uuid": str(uuid.uuid4())}
                    for i, mv in enumerate(src.get("multivariate_feature_state_values") or [])]
    return after


def _sha(obj: Any) -> str:
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def make_plan(policy: Mapping[str, Any], feature: str, *, doc_before: Mapping[str, Any],
              population: Sequence[Mapping[str, Any]], population_source: str,
              experiments: Mapping[str, list[str]], provenance: Mapping[str, Any] | None = None,
              keep_split: bool = False, run_dir: str | Path = RUN_DIR) -> dict[str, Any]:
    from condition.compile import compile_policy, count_conditions
    from condition.gate_b import check_change

    run_dir = Path(run_dir)
    env_fs, existing = _feature_states(doc_before, feature)
    specs = compile_policy(policy, feature)
    current = None if env_fs is None else env_fs["feature_state_value"]
    # A baseline ("everyone gets X") sets the default; a segment policy on an existing feature keeps it.
    default_value = str(policy["default"]) if env_fs is None or not specs else current
    set_default = {"from": current, "to": default_value} if env_fs is not None and current != default_value else None
    doc_after = simulate(doc_before, specs, feature, default_value, keep_split=keep_split)
    gb = check_change(doc_before, doc_after, population, running_experiment_features=set(experiments))
    write_json(run_dir / "env_before.json", doc_before)
    write_json(run_dir / "env_after_plan.json", doc_after)
    notes = []
    if env_fs is not None and str(policy["default"]) != str(default_value):
        notes.append(f"policy default {policy['default']!r} != current default {default_value!r} of {feature!r}; "
                     "the plan does not change the environment default")
    if existing:
        notes.append(f"{len(existing)} existing override(s) on {feature!r} would have to move behind the new ones "
                     "(flagsmith flag reorder)")
    if feature in experiments:
        notes.append(f"{feature!r} has a non-completed experiment: {', '.join(experiments[feature])}")
    for f in gb["findings"]:
        f["examples"] = f.get("examples", [])[:5]
    from condition.lint import lint_rules

    trait_types = {k: type(v).__name__ for u in population[:1000] for k, v in (u.get("traits") or {}).items()}
    lint = {s["segment_name"]: lint_rules(s["rules"], trait_types) for s in specs}
    plan = {
        "feature": feature,
        "create_feature": None if env_fs is not None else {
            "value": default_value, "description": f"condition policy: {policy.get('name', '')}"[:200]},
        "environment_default": default_value, "set_default": set_default,
        "specs": specs, "policy": dict(policy), "provenance": dict(provenance or {}), "keep_split": keep_split,
        "running_experiments": dict(experiments), "notes": notes,
        "summary": {"segments": len(specs), "conditions": sum(count_conditions(s["rules"]) for s in specs)},
        "lint": lint,
        "gate_b": {**gb, "population": len(population), "population_source": population_source},
        "doc_before": {"path": str(run_dir / "env_before.json"), "sha256": _sha(doc_before)},
        "doc_after": {"path": str(run_dir / "env_after_plan.json"), "sha256": _sha(doc_after)},
        "created_at": now_iso(),
    }
    plan["plan_hash"] = plan_hash(plan)
    return plan


# ---- the human gate ----------------------------------------------------------------------------

def _red(s: str) -> str:
    return s if os.environ.get("NO_COLOR") else f"\033[1;31m{s}\033[0m"


def render(plan: Mapping[str, Any]) -> str:
    gb = plan["gate_b"]
    out = [f"Plan {plan['plan_hash'][:12]} -> feature {plan['feature']!r}"
           + (" (NEW: created with default " + repr(plan["create_feature"]["value"]) + ")" if plan["create_feature"] else ""),
           f"  policy: {plan['policy'].get('name')}  [{plan['provenance'].get('gate_a_verdict') or 'not Gate A vetted'}]"]
    for s in plan["specs"]:
        conds = " OR ".join(" AND ".join(f"{c['property']} {c['operator']} {c['value']}" for c in r.get("conditions", []))
                            for top in s["rules"] for r in top.get("rules", []))
        out.append(f"  priority {s['override']['priority']}: segment {s['segment_name']} [{conds}] -> "
                   f"{s['override']['value']!r}")
    if not plan["specs"]:
        out.append(f"  no segments: baseline policy, everyone -> {plan['environment_default']!r}")
    else:
        out.append(f"  everyone else -> {plan['environment_default']!r}")
    if plan.get("set_default"):
        out.append(f"  environment default of {plan['feature']!r}: {plan['set_default']['from']!r} -> "
                   f"{plan['set_default']['to']!r}")
    if ov := plan["provenance"].get("override"):
        out.append(_red(f"  GATE A VERDICT OVERRIDDEN: candidate is {ov['verdict']}, not PASS. Reason given: {ov['reason']}"))
    if w := plan["provenance"].get("warning"):
        out.append(_red(f"  WARNING: {w}"))
    out += [f"  note: {n}" for n in plan.get("notes", [])]
    out.append(f"Gate B over {gb['population']} identities ({gb['population_source']}): "
               f"{'BLOCKING' if gb['blocking'] else 'not blocking'}, {gb['flips']} flag changes")
    for f in gb["findings"]:
        out.append(f"  [{f['severity']}] {f['code']} ({f['count']}): {f['message'][:300]}")
    for seg, fs in (plan.get("lint") or {}).items():
        out += [f"  lint {seg}: [{f['severity']}] {f['code']}: {f['message'][:200]}" for f in fs]
    return "\n".join(out)


def approve(run_dir: str | Path = RUN_DIR, *, plan_path: str | Path | None = None, assume_yes: bool = False,
            allow_rebucket: bool = False, input_fn: Callable[[str], str] | None = None,
            echo: Callable[[str], None] = print, experiments: Mapping[str, list[str]] | None = None) -> dict[str, Any]:
    run_dir = Path(run_dir)
    plan = read_json(plan_path or run_dir / PLAN_NAME, "plan (run `condition gate-b --policy ...` first)")
    if plan_hash(plan) != plan.get("plan_hash"):
        raise ApprovalError("plan.json was edited after Gate B ran (hash mismatch); re-run gate-b")
    echo(render(plan))
    if plan["gate_b"]["blocking"] and not allow_rebucket:
        raise ApprovalError("Gate B is BLOCKING; refusing to approve. Use the safe plan (a separate feature), or "
                            "--allow-rebucket only if a human accepts the re-bucket count above.")
    guard_running_experiment(plan["feature"], allow_rebucket, experiments)
    if assume_yes:
        via = "--yes"
    else:
        if input_fn is None:
            if not sys.stdin.isatty():
                raise ApprovalError("no terminal to ask [y/N]; a human must approve (or pass --yes on their behalf)")
            input_fn = input
        if input_fn(f"Apply plan {plan['plan_hash'][:12]} to {plan['feature']!r}? [y/N] ").strip().lower() not in ("y", "yes"):
            echo("Not approved. Nothing written.")
            return {"approved": False, "plan_hash": plan["plan_hash"]}
        via = "prompt"
    approved = {**plan, "approval": {"by": os.environ.get("USER") or getpass.getuser(), "at": now_iso(),
                                     "via": via, "allow_rebucket": bool(allow_rebucket)}}
    path = write_json(run_dir / APPROVED_NAME, approved, mode=0o600)
    echo(f"Approved -> {path}")
    return {"approved": True, "plan_hash": plan["plan_hash"], "path": str(path), "via": via}


def plan_to_json_summary(plan: Mapping[str, Any]) -> dict[str, Any]:
    """The small projection printed by ``condition gate-b --json`` (full plan stays in run/plan.json)."""
    gb = plan["gate_b"]
    return {"plan_hash": plan["plan_hash"], "feature": plan["feature"], "new_feature": bool(plan["create_feature"]),
            "segments": [{"name": s["segment_name"], "value": s["override"]["value"],
                          "priority": s["override"]["priority"]} for s in plan["specs"]],
            "default": plan["environment_default"], "set_default": plan.get("set_default"),
            "gate_a_verdict": plan["provenance"].get("gate_a_verdict"),
            "verdict_override": plan["provenance"].get("override"), "blocking": gb["blocking"], "flips": gb["flips"],
            "population": gb["population"],
            "findings": [{"code": f["code"], "severity": f["severity"], "count": f["count"]} for f in gb["findings"]],
            "lint": {k: [f["code"] for f in v] for k, v in (plan.get("lint") or {}).items()},
            "notes": plan["notes"]}


__all__ = ["DEFAULT_FEATURE", "ApprovalError", "approve", "load_policy", "load_population", "make_plan",
           "plan_to_json_summary", "render", "simulate"]
