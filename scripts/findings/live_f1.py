"""LIVE reproduction of F1 (and F7) on the running Flagsmith instance.

Uses a THROWAWAY multivariate feature (never email_campaign; experiment 1 is untouched):

 1. create feature `condition_f1_demo` (default "control", variants A 50 / B 50) and segment
    `condition-f1-womens` (womens == true)
 2. doc_before; live variant of all persisted identities (`flagsmith evaluate --identity`)
 3. add a segment override with IDENTICAL explicit variants: `flag update --segment ... --weight A=50,B=50`
 4. doc_after; gate_b.check_change(doc_before, doc_after, population, {feature}) -> predicted re-bucketed set
 5. live variant again -> observed flipped set; predicted == observed?
 6. F7: second segment `condition-f7-newbie` (newbie == true), override with NO variants -> split stops
 7. clean up (overrides, segments, feature) unless --keep

    uv run python scripts/findings/live_f1.py [--n 2000] [--keep] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_common import (
    CLI_ENV,
    admin_post,
    cli,
    cli_ok,
    live_evaluate_many,
    pull_document,
)

from condition.gate_b import check_change
from condition.harness import Evaluator, load_persisted_population

ROOT = Path(__file__).resolve().parents[2]
FEATURE = "condition_f1_demo"
SEG_F1 = "condition-f1-womens"
SEG_F7 = "condition-f7-newbie"


def _rules(prop: str, value: str) -> str:
    return json.dumps({"type": "ALL", "rules": [{"type": "ANY", "conditions": [
        {"property": prop, "operator": "EQUAL", "value": value}]}]})


def cleanup() -> list[str]:
    done = []
    for seg in (SEG_F7, SEG_F1):
        if cli_ok("flag", "delete", FEATURE, "--segment", seg, "--yes"):
            done.append(f"override {seg}")
    for seg in (SEG_F7, SEG_F1):
        if cli_ok("segment", "delete", seg, "--yes"):
            done.append(f"segment {seg}")
    if cli_ok("feature", "delete", FEATURE, "--yes"):
        done.append(f"feature {FEATURE}")
    return done


def _live_arm(r: dict) -> tuple:
    return (r.get("variant"), r["value"], r["enabled"])


def _off_arm(f: dict) -> tuple:
    return (f["variant"], f["value"], f["enabled"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--keep", action="store_true", help="leave the throwaway feature/segments in place")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    pop = load_persisted_population(limit=a.n)
    out: dict = {"feature": FEATURE, "n": len(pop), "pre_cleanup": cleanup()}
    try:
        created = json.loads(cli("feature", "create", FEATURE, "--enabled", "--value", "control", "--variants",
                                 json.dumps([{"value": "A", "weight": 50}, {"value": "B", "weight": 50}]), "--json"))
        vid = {v["value"]: v["id"] for v in created["variants"]}  # CLI-created options have key=null
        cli("segment", "create", SEG_F1, "--rules", _rules("womens", "true"))

        # ---- F1 -----------------------------------------------------------------------------
        doc_before = pull_document()
        live_before = live_evaluate_many(pop, FEATURE)
        cli("flag", "update", FEATURE, "--segment", SEG_F1, "--enable", "--weight", f"{vid['A']}=50,{vid['B']}=50", "--yes")
        time.sleep(0.5)
        doc_after = pull_document()
        ov = [fs for s in doc_after["project"]["segments"] if s["name"] == SEG_F1 for fs in s["feature_states"]]
        out["override_in_document"] = [{
            "django_id(seed)": fs["django_id"], "priority": fs["feature_segment"]["priority"],
            "variants": [(m["multivariate_feature_option"]["value"], m["percentage_allocation"])
                         for m in fs["multivariate_feature_state_values"]]} for fs in ov]
        default_seed = next(fs["django_id"] for fs in doc_after["feature_states"] if fs["feature"]["name"] == FEATURE)
        out["default_seed"] = default_seed

        t0 = time.time()
        report = check_change(doc_before, doc_after, pop, {FEATURE}, detect_experiments=False)
        out["gate_b_seconds"] = round(time.time() - t0, 2)
        f1 = next((f for f in report["findings"] if f["code"] == "F1"), None)
        ev_b, ev_a = Evaluator(doc_before), Evaluator(doc_after)
        pred = {u["identifier"] for u in pop
                if _off_arm(ev_b.evaluate(u["identifier"], u["traits"])["flags"][FEATURE])
                != _off_arm(ev_a.evaluate(u["identifier"], u["traits"])["flags"][FEATURE])}
        live_after = live_evaluate_many(pop, FEATURE)
        obs = {u["identifier"] for u, b, c in zip(pop, live_before, live_after) if _live_arm(b) != _live_arm(c)}
        moved_in = sum(1 for u in pop if u["traits"].get("womens") is True)
        out["f1"] = {
            "identities_matching_new_segment": moved_in,
            "predicted_rebucketed": f1["count"] if f1 else 0,
            "predicted_flips_total": len(pred),
            "observed_live_flips": len(obs),
            "predicted_equals_observed_set": pred == obs,
            "only_predicted": sorted(pred - obs)[:5],
            "only_observed": sorted(obs - pred)[:5],
            "rate": round(len(obs) / moved_in, 4) if moved_in else None,
            "blocking": report["blocking"],
            "gate_b_message": f1["message"] if f1 else None,
            "offline_vs_live_after_mismatches": sum(
                _off_arm(ev_a.evaluate(u["identifier"], u["traits"])["flags"][FEATURE]) != _live_arm(lv)
                for u, lv in zip(pop, live_after)),
        }

        # ---- F7 -----------------------------------------------------------------------------
        # The CLI (PATCH /api/__future__/...) copies the default's variants into a new override
        # (features/future/services.py), so F7 cannot happen through it. The classic v1 path the
        # dashboard uses (feature-segments + featurestates) creates the override WITHOUT variants
        # (features/models.py::create_multivariate_feature_state_values skips segment states).
        seg7 = json.loads(cli("segment", "create", SEG_F7, "--rules", _rules("newbie", "true"), "--json"))
        env_id = int(CLI_ENV["FLAGSMITH_ENVIRONMENT_ID"])
        fseg = admin_post("/api/v1/features/feature-segments/",
                          {"feature": created["id"], "segment": seg7["id"], "environment": env_id})
        admin_post("/api/v1/features/featurestates/", {
            "feature": created["id"], "environment": env_id, "feature_segment": fseg["id"], "enabled": True,
            "feature_state_value": {"type": "unicode", "string_value": "control"}})
        time.sleep(0.5)
        doc_f7 = pull_document()
        r7 = check_change(doc_after, doc_f7, pop, {FEATURE}, detect_experiments=False)
        f7 = next((f for f in r7["findings"] if f["code"] == "F7"), None)
        ev7 = Evaluator(doc_f7)
        served = [u for u in pop if ev7.evaluate(u["identifier"], u["traits"])["served_by"][FEATURE]["source"]
                  == f"segment:{SEG_F7}"]
        live7 = live_evaluate_many(served, FEATURE)
        ov7 = [fs for s in doc_f7["project"]["segments"] if s["name"] == SEG_F7 for fs in s["feature_states"]]
        out["f7"] = {
            "override_mv_values_in_document": [len(fs["multivariate_feature_state_values"]) for fs in ov7],
            "predicted_identities_split_stopped": f7["count"] if f7 else 0,
            "live_values_for_them": dict(Counter(r["value"] for r in live7)),
            "severity": f7["severity"] if f7 else None,
            "gate_b_message": f7["message"] if f7 else None,
        }
    finally:
        out["cleanup"] = [] if a.keep else cleanup()

    (ROOT / "run").mkdir(exist_ok=True)
    (ROOT / "run" / "live_f1.json").write_text(json.dumps(out, indent=2, default=str))
    if a.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        f = out.get("f1", {})
        print(f"override in doc: {out.get('override_in_document')} (default seed {out.get('default_seed')})")
        print(f"F1: {f.get('identities_matching_new_segment')} identities enter the identical-50/50 override; "
              f"gate_b predicted {f.get('predicted_rebucketed')} re-bucketed, live observed {f.get('observed_live_flips')} "
              f"flips; same set: {f.get('predicted_equals_observed_set')}; rate {f.get('rate')}; "
              f"offline-vs-live mismatches after: {f.get('offline_vs_live_after_mismatches')}")
        print(f"F7: {out.get('f7')}")
        print(f"cleanup: {out['cleanup']}")
    ok = out.get("f1", {}).get("predicted_equals_observed_set") is True
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
