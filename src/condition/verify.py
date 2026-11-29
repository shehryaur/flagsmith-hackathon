"""After apply: re-pull, re-audit, and prove offline == policy == live (PLAN §3.2 stage 8).

1. ``flagsmith environment document`` -> ``run/env_after_apply.json``.
2. Offline: Flagsmith's engine (``condition.harness``: official SDK mappers + flag_engine) on that
   document, for every unit, must serve exactly the variant the policy assigns
   (``condition.gate_a.UnitIndex.assign``, the matcher Gate A used).
3. Re-audit: Gate B ``doc_before`` (from the plan) vs the live document must not be blocking and
   must show the flips Gate B predicted.
4. Live parity: a seeded sample through ``flagsmith evaluate <feature> --identity <id> --trait k=v
   --json`` (``--identity`` is required: without it the server derives an anonymous identifier)
   must equal the offline result in value, enabled and reason (fixed-value overrides carry the
   segment in ``reason``; no variant is hashed).
"""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from condition.apply import (
    RUN_DIR,
    ApplyError,
    environment_document,
    load_approved,
    read_json,
    run_cli,
    write_json,
)


def trait_arg(k: str, v: Any) -> str:
    """CLI trait text. The CLI re-types it (true/false -> bool, digits -> int, float), which
    round-trips every Hillstrom trait type."""
    return f"{k}={'true' if v is True else 'false' if v is False else v}"


def evaluate_live(feature: str, unit: Mapping[str, Any]) -> dict[str, Any]:
    args = ["evaluate", feature, "--identity", str(unit["identifier"])]
    for k, v in sorted((unit.get("traits") or {}).items()):
        if v is not None:
            args += ["--trait", trait_arg(k, v)]
    proc = run_cli([*args, "--json"])
    if proc.returncode != 0:
        raise ApplyError(f"flagsmith evaluate {unit['identifier']}: rc={proc.returncode} {proc.stderr.strip()[:300]}")
    out = json.loads(proc.stdout)
    return out.get("flags", {}).get(feature, {}) if "flags" in out else out


def _sample(population: Sequence[Mapping[str, Any]], expected: Sequence[Any], n: int, seed: int) -> list[int]:
    """n indices, split evenly across expected variants so every override is exercised live."""
    rng = random.Random(seed)
    by: dict[Any, list[int]] = {}
    for i, e in enumerate(expected):
        by.setdefault(e, []).append(i)
    picks: list[int] = []
    groups = sorted(by.values(), key=len)
    for j, idx in enumerate(groups):
        k = min(len(idx), (n - len(picks)) // (len(groups) - j))
        picks += rng.sample(idx, k)
    return picks


def verify(run_dir: str | Path = RUN_DIR, *, population: Sequence[Mapping[str, Any]], population_source: str = "",
           live_sample: int = 50, seed: int = 7, workers: int = 8) -> dict[str, Any]:
    from condition.gate_a import UnitIndex
    from condition.gate_b import check_change
    from condition.harness import Evaluator

    run_dir = Path(run_dir)
    plan = load_approved(run_dir)
    feature = plan["feature"]
    doc = environment_document()
    write_json(run_dir / "env_after_apply.json", doc)
    units = [{"identifier": u["identifier"], "traits": u.get("traits") or {}} for u in population]
    expected = list(UnitIndex(units).assign(plan["policy"]))  # type: ignore[arg-type]
    value_of = {k: k for k in set(expected)}  # compile_policy: override value = variant key
    ev = Evaluator(doc)
    offline = [ev.evaluate(u["identifier"], u["traits"])["flags"].get(feature) for u in units]
    mism = [{"identifier": u["identifier"], "policy": e, "engine": (o or {}).get("value")}
            for u, e, o in zip(units, expected, offline) if o is None or o["value"] != value_of[e]]
    served = Counter((o or {}).get("value") for o in offline)

    before = read_json(plan["doc_before"]["path"], "plan's doc_before")
    exps = set(plan.get("running_experiments") or {})
    reaudit = check_change(before, doc, units, running_experiment_features=exps)
    predicted = plan["gate_b"].get("per_feature", {}).get(feature, {}).get("flips")
    actual = reaudit.get("per_feature", {}).get(feature, {}).get("flips")

    picks = _sample(units, expected, live_sample, seed)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        lives = list(pool.map(lambda i: evaluate_live(feature, units[i]), picks))
    live_mism = []
    for i, live in zip(picks, lives):
        o = offline[i] or {}
        exp = {"value": o.get("value"), "enabled": o.get("enabled"), "reason": o.get("reason")}
        got = {"value": live.get("value"), "enabled": live.get("enabled"), "reason": live.get("reason")}
        if exp != got:
            live_mism.append({"identifier": units[i]["identifier"], "offline": exp, "live": got})
    live_served = Counter(lv.get("value") for lv in lives)
    ok = not mism and not reaudit["blocking"] and not live_mism and predicted == actual
    report = {
        "ok": ok, "feature": feature, "plan_hash": plan["plan_hash"],
        "offline": {"units": len(units), "agree": len(units) - len(mism),
                    "agreement": round((len(units) - len(mism)) / max(len(units), 1), 6),
                    "served": dict(served), "population_source": population_source, "mismatches": mism[:10]},
        "reaudit": {"blocking": reaudit["blocking"], "flips_predicted": predicted, "flips_actual": actual,
                    "findings": [{"code": f["code"], "severity": f["severity"], "count": f["count"]}
                                 for f in reaudit["findings"]]},
        "live": {"sampled": len(picks), "agree": len(picks) - len(live_mism), "served": dict(live_served),
                 "reasons": dict(Counter(lv.get("reason") for lv in lives)), "mismatches": live_mism[:10]},
        "document": str(run_dir / "env_after_apply.json"),
    }
    write_json(run_dir / "verify.json", report)
    return report
