"""LIVE: F12 + F1 closing the loop with Flagsmith's own "excluded identities" number.

A SECOND, throwaway experiment on a throwaway feature (experiment 1 / email_campaign untouched):

 1. feature `condition_f1x` (MULTIVARIATE, default "control", options with keys A/B at 50/50)
 2. doc0, live0 -> create experiment (rollout 100%, A 50 / B 50) -> doc1, live1
    => F12: gate_b(doc0, doc1) predicted vs live observed re-bucketing caused by experiment CREATE
 3. start; post `$flag_exposure` for every identity with its live value (value = variant key)
 4. add segment `condition-f1x-womens` override with IDENTICAL A 50 / B 50 at priority 0 -> doc2, live2
    => F1: gate_b(doc1, doc2, running) predicted vs live observed
 5. every identity comes back: post a second exposure with its live value now
 6. refresh exposures -> Flagsmith's `excluded_identities` should equal the F1 prediction
 7. clean up: complete experiment, delete override/segment/feature, delete this feature's events

    uv run python scripts/findings/live_f1_excluded.py [--n 2000] [--keep]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_common import CLI_ENV, cli, cli_ok, live_evaluate_many, pull_document

from condition.flagsmith_api import Flagsmith, dumps_compact
from condition.gate_b import check_change
from condition.harness import load_persisted_population

ROOT = Path(__file__).resolve().parents[2]
FEATURE = "condition_f1x"
SEG = "condition-f1x-womens"


def _arm(r: dict) -> str:
    return r.get("variant") or "control"


def _finding(rep: dict, code: str) -> dict | None:
    return next((f for f in rep["findings"] if f["code"] == code), None)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args(argv)

    fs = Flagsmith()
    adm = fs._admin()
    pid = int(CLI_ENV["FLAGSMITH_PROJECT_ID"])
    envb = fs._env_base()
    pop = load_persisted_population(limit=a.n)
    out: dict = {"feature": FEATURE, "n": len(pop)}
    exp_id = None
    feature_id = None
    # leftovers from an interrupted earlier run (Ctrl-C before cleanup): remove them first; failures = nothing left
    for args in (("flag", "delete", FEATURE, "--segment", SEG, "--yes"), ("segment", "delete", SEG, "--yes"),
                 ("feature", "delete", FEATURE, "--yes")):
        cli_ok(*args)
    try:
        # 1. feature with KEYED options (experiments need variant keys; the CLI can't set them)
        feat = fs._req("POST", f"/api/v1/projects/{pid}/features/", headers=adm, body={
            "name": FEATURE, "type": "MULTIVARIATE", "initial_value": "control", "default_enabled": True})
        feature_id = feat["id"]
        opt = {}
        for k in ("A", "B"):
            o = fs._req("POST", f"/api/v1/projects/{pid}/features/{feature_id}/mv-options/", headers=adm, body={
                "feature": feature_id, "type": "unicode", "string_value": k, "key": k,
                "default_percentage_allocation": 50})
            opt[k] = o["id"]
        time.sleep(0.5)

        # 2. experiment CREATE -> F12
        doc0 = pull_document()
        live0 = live_evaluate_many(pop, FEATURE)
        exp = fs._req("POST", f"{envb}/experiments/", headers=adm, body={
            "feature": feature_id, "name": "condition-f1x", "hypothesis": "throwaway: F1/F12 demo",
            "metrics": [{"metric": int(CLI_ENV["FLAGSMITH_METRIC_IDS"].split(",")[0].split(":")[1]),
                         "expected_direction": "increase"}],
            "experiment_rollout": {"enabled": True, "rollout_percentage": 100.0,
                                   "feature_state_value": {"type": "string", "value": "control"},
                                   "multivariate_feature_state_values": [
                                       {"multivariate_feature_option": opt["A"], "percentage_allocation": 50},
                                       {"multivariate_feature_option": opt["B"], "percentage_allocation": 50}]}})
        exp_id = exp["id"]
        time.sleep(0.5)
        doc1 = pull_document()
        live1 = live_evaluate_many(pop, FEATURE)
        r12 = check_change(doc0, doc1, pop, set(), detect_experiments=False)
        f12 = _finding(r12, "F12")
        obs12 = sum(_arm(x) != _arm(y) for x, y in zip(live0, live1))
        out["f12"] = {"predicted": f12["count"] if f12 else 0, "observed_live": obs12,
                      "message": f12["message"] if f12 else None}

        # 3. start + first exposures
        fs._req("POST", f"{envb}/experiments/{exp_id}/start/", headers=adm)
        time.sleep(1.2)
        t1 = int(time.time() * 1000) - 500
        ev = [{"event": "$flag_exposure", "feature_name": FEATURE, "identifier": u["identifier"],
               "value": _arm(r), "timestamp": t1, "metadata": {"source": "condition-live-f1x"}}
              for u, r in zip(pop, live1)]
        out["post1"] = fs.post_events_raw(dumps_compact({"events": ev}))["accepted"]

        # 4. the innocent change: identical 50/50 override on a segment, evaluated first
        cli("segment", "create", SEG, "--rules", json.dumps({"type": "ALL", "rules": [{"type": "ANY", "conditions": [
            {"property": "womens", "operator": "EQUAL", "value": "true"}]}]}))
        cli("flag", "update", FEATURE, "--segment", SEG, "--enable", "--weight", "A=50,B=50", "--yes")
        # created last (after the rollout override); move it first so it actually serves its segment
        # The CLI refuses to move it above the system rollout override (`flag reorder` -> 409
        # system_segment_modification; `flag update --priority 0` -> "Duplicate priority: 0").
        # The dashboard's drag-to-reorder endpoint (v1 update-priorities) has no system-segment
        # check (features/feature_segments/serializers.py::FeatureSegmentChangePrioritiesListSerializer).
        fsegs = fs._req("GET", f"/api/v1/features/feature-segments/?environment={CLI_ENV['FLAGSMITH_ENVIRONMENT_ID']}"
                        f"&feature={feature_id}", headers=adm)
        fsegs = fsegs["results"] if isinstance(fsegs, dict) else fsegs
        mine = next(x["id"] for x in fsegs if x["segment_name"] == SEG)
        rollout = next(x["id"] for x in fsegs if x["segment_name"] == f"experiment-{exp_id}-rollout")
        fs._req("POST", "/api/v1/features/feature-segments/update-priorities/", headers=adm,
                body=[{"id": mine, "priority": 0}, {"id": rollout, "priority": 1}])
        out["reordered_via"] = "POST /api/v1/features/feature-segments/update-priorities/ (no system-segment check)"
        time.sleep(0.5)
        doc2 = pull_document()
        live2 = live_evaluate_many(pop, FEATURE)
        for i, d in enumerate((doc0, doc1, doc2)):
            (ROOT / "run" / f"live_f1x_doc{i}.json").write_text(json.dumps(d, indent=1))
        r1 = check_change(doc1, doc2, pop)  # experiment auto-detected from document metadata
        f1 = _finding(r1, "F1")
        moved = [u["identifier"] for u, x, y in zip(pop, live1, live2) if _arm(x) != _arm(y)]
        out["f1"] = {"running_detected": r1["running_experiment_features"], "blocking": r1["blocking"],
                     "predicted": f1["count"] if f1 else 0, "observed_live": len(moved),
                     "message": f1["message"] if f1 else None}

        # 5. everyone comes back
        time.sleep(1.2)
        t2 = int(time.time() * 1000) - 500
        ev = [{"event": "$flag_exposure", "feature_name": FEATURE, "identifier": u["identifier"],
               "value": _arm(r), "timestamp": t2, "metadata": {"source": "condition-live-f1x"}}
              for u, r in zip(pop, live2)]
        out["post2"] = fs.post_events_raw(dumps_compact({"events": ev}))["accepted"]

        # 6. Flagsmith's own number
        time.sleep(2)
        before = (fs.stored("exposures", exp_id).get("exposures") or {}).get("as_of")
        out["refresh_status"] = fs.refresh("exposures", exp_id)
        payload = None
        for _ in range(60):
            try:  # the server sometimes drops a poll while the task processor recomputes; just poll again
                st = fs.stored("exposures", exp_id).get("exposures") or {}
            except requests.exceptions.ConnectionError:
                time.sleep(2)
                continue
            if st.get("as_of") and st.get("as_of") != before:
                payload = st["payload"]
                break
            time.sleep(2)
        out["flagsmith_exposures"] = payload
        out["flagsmith_excluded_identities"] = (payload or {}).get("excluded_identities")
        out["match"] = out["flagsmith_excluded_identities"] == out["f1"]["predicted"] == out["f1"]["observed_live"]
    finally:
        cleanup = []
        if not a.keep:
            if exp_id is not None:
                try:
                    fs._req("POST", f"{envb}/experiments/{exp_id}/complete/", headers=adm,
                            body={"rollout_decision": "control"})
                    cleanup.append(f"experiment {exp_id} completed")
                except Exception as e:  # noqa: BLE001
                    cleanup.append(f"experiment complete failed: {e}")
            if cli_ok("flag", "delete", FEATURE, "--segment", SEG, "--yes"):
                cleanup.append("override")
            if cli_ok("segment", "delete", SEG, "--yes"):
                cleanup.append("segment")
            if cli_ok("feature", "delete", FEATURE, "--yes"):
                cleanup.append("feature")
            if exp_id is not None:
                # completing leaves the (now empty) system segment `experiment-N-rollout`, which still
                # matches everyone; the Admin API won't delete system segments, so use the ORM
                # (same docker-exec route as scripts/infra/bootstrap.py)
                import subprocess

                code = ("from segments.models import Segment\n"
                        f"[s.delete() for s in Segment.objects.filter(managed_by='experiment', "
                        f"name='experiment-{exp_id}-rollout')]\n")
                p = subprocess.run(["docker", "exec", "-i", "condition-flagsmith-1", "python", "manage.py", "shell"],
                                   input=code, capture_output=True, text=True, check=False, timeout=120)
                cleanup.append(f"system segment experiment-{exp_id}-rollout deleted rc={p.returncode}")
            with psycopg.connect(CLI_ENV["CONDITION_PG_DSN"]) as conn:
                n = conn.execute(f"delete from {CLI_ENV['CONDITION_EVENTS_TABLE']} where feature_name = %s",
                                 (FEATURE,)).rowcount
                cleanup.append(f"{n} events deleted")
        out["cleanup"] = cleanup
        out["at"] = datetime.now(UTC).isoformat()
        (ROOT / "run").mkdir(exist_ok=True)
        (ROOT / "run" / "live_f1_excluded.json").write_text(json.dumps(out, indent=2, default=str))
        with (ROOT / "run" / "live_f1_history.jsonl").open("a") as fh:  # dashboard: every live run
            fh.write(json.dumps({"at": out["at"], "f1": out.get("f1"), "f12": out.get("f12"),
                                 "flagsmith_excluded_identities": out.get("flagsmith_excluded_identities"),
                                 "match": out.get("match")}, default=str) + "\n")
        print(json.dumps({k: v for k, v in out.items() if k != "flagsmith_exposures"}, indent=2, default=str))
    return 0 if out.get("match") else 1


if __name__ == "__main__":
    raise SystemExit(main())
