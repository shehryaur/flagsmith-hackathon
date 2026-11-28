"""Create / start / inspect the Hillstrom experiment on `email_campaign` over the Admin API.

    uv run python scripts/infra/experiment.py --create     # metrics + experiment (status "created")
    uv run python scripts/infra/experiment.py --start      # created -> running (sets started_at)
    uv run python scripts/infra/experiment.py --status     # experiment detail + feature states in the env document
    uv run python scripts/infra/experiment.py --refresh    # queue exposures + results recompute (5-min throttle each)
    uv run python scripts/infra/experiment.py --results    # print stored exposures/results payloads
    uv run python scripts/infra/experiment.py --probe 300  # live variant of N transient identities (flip check)

The flagsmith CLI has no experiment/metric commands, so this uses the Admin API with
the admin user's token (FLAGSMITH_ADMIN_TOKEN in .env). Ids are written back to .env:
FLAGSMITH_EXPERIMENT_ID, FLAGSMITH_EXPERIMENT_STARTED_AT, FLAGSMITH_METRIC_IDS.
Use --json for machine-readable output of --status/--results.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import requests

from _fs import ROOT, APIError, admin_client, dump, write_env

EXPERIMENT_NAME = "hillstrom-email"
METRICS = [  # (name, aggregation, direction, event, expected_direction)
    ("visit", "occurrence", "up", "visit", "increase"),
    ("conversion", "occurrence", "up", "conversion", "increase"),
    ("spend", "sum", "up", "spend", "increase"),
]
ROLLOUT_PCT = 100.0
WEIGHT = 33.33  # per variant inside the rollout; control gets the remainder (33.34)


def ctx():
    c, env = admin_client()
    ek = env["FLAGSMITH_CLIENT_ENVIRONMENT_KEY"]
    return c, env, ek, f"/api/v1/environments/{ek}"


def current_experiment(c, base) -> dict | None:
    exps = c.list_all(f"{base}/experiments/")
    exps = [e for e in exps if e["name"] == EXPERIMENT_NAME and e["status"] != "completed"]
    return max(exps, key=lambda e: e["id"]) if exps else None


def ensure_metrics(c, base) -> dict[str, int]:
    existing = {m["name"]: m for m in c.list_all(f"{base}/experiment-metrics/")}
    ids = {}
    for name, agg, direction, event, _ in METRICS:
        m = existing.get(name)
        if m is None:
            body = {"name": name, "aggregation": agg, "direction": direction,
                    "definition": {"version": 1, "event": event}}
            m = c.post(f"{base}/experiment-metrics/", body)
            print(f"==> metric {name!r} created (id {m['id']}): POST {base}/experiment-metrics/ {json.dumps(body)}")
        else:
            print(f"==> metric {name!r} exists (id {m['id']})")
        ids[name] = m["id"]
    return ids


def create(args) -> None:
    c, env, ek, base = ctx()
    metric_ids = ensure_metrics(c, base)
    exp = current_experiment(c, base)
    if exp:
        print(f"==> experiment {EXPERIMENT_NAME!r} exists (id {exp['id']}, status {exp['status']})")
    else:
        opts = dict(kv.split(":") for kv in env["FLAGSMITH_VARIANT_OPTION_IDS"].split(","))
        body = {
            "feature": int(env["FLAGSMITH_FEATURE_ID"]),
            "name": EXPERIMENT_NAME,
            "hypothesis": "Hillstrom replay: which email (none/mens/womens) drives site visits.",
            "metrics": [{"metric": metric_ids[n], "expected_direction": ed} for n, _, _, _, ed in METRICS],
            "experiment_rollout": {
                "enabled": True,
                "rollout_percentage": ROLLOUT_PCT,
                "feature_state_value": {"type": "string", "value": "none"},
                "multivariate_feature_state_values": [
                    {"multivariate_feature_option": int(opts["mens"]), "percentage_allocation": WEIGHT},
                    {"multivariate_feature_option": int(opts["womens"]), "percentage_allocation": WEIGHT},
                ],
            },
        }
        print(f"==> POST {base}/experiments/\n{dump(body)}")
        exp = c.post(f"{base}/experiments/", body)
        print(f"==> experiment created (id {exp['id']}, status {exp['status']})")
    write_env({"FLAGSMITH_EXPERIMENT_ID": str(exp["id"]),
               "FLAGSMITH_METRIC_IDS": ",".join(f"{k}:{v}" for k, v in metric_ids.items())})


def start(args) -> None:
    c, env, ek, base = ctx()
    exp = current_experiment(c, base)
    if exp is None:
        sys.exit("no experiment; run --create first")
    if exp["status"] == "created" or exp["status"] == "paused":
        exp = c.post(f"{base}/experiments/{exp['id']}/start/")
        print(f"==> POST {base}/experiments/{exp['id']}/start/ -> status {exp['status']}, started_at {exp['started_at']}")
    else:
        print(f"==> experiment {exp['id']} already {exp['status']} (started_at {exp['started_at']})")
    write_env({"FLAGSMITH_EXPERIMENT_ID": str(exp["id"]),
               "FLAGSMITH_EXPERIMENT_STARTED_AT": str(exp["started_at"])})


def env_document(env) -> dict:
    r = requests.get(f"{env['FLAGSMITH_API_URL']}/api/v1/environment-document/",
                     headers={"X-Environment-Key": env["FLAGSMITH_SERVER_KEY"]}, timeout=30)
    r.raise_for_status()
    return r.json()


def feature_state_summary(env) -> dict:
    """What the env document says about email_campaign: default + every segment override."""
    doc = env_document(env)
    fname = env["FLAGSMITH_FEATURE_NAME"]

    def fs_row(fs):
        return {
            "enabled": fs["enabled"], "value": fs["feature_state_value"],
            "mv_hashing_seed(django_id)": fs.get("django_id"),
            "variants": {mv["multivariate_feature_option"]["key"]: mv["percentage_allocation"]
                         for mv in fs.get("multivariate_feature_state_values", [])},
        }

    out = {"environment_default": [fs_row(fs) for fs in doc["feature_states"] if fs["feature"]["name"] == fname],
           "segment_overrides": []}
    for seg in doc["project"]["segments"]:
        for fs in seg.get("feature_states", []):
            if fs["feature"]["name"] == fname:
                out["segment_overrides"].append({
                    "segment": seg["name"], "segment_id": seg["id"],
                    "priority": (fs.get("feature_segment") or {}).get("priority"),
                    "rules": seg["rules"], **fs_row(fs)})
    return out


def status(args) -> None:
    c, env, ek, base = ctx()
    exp = current_experiment(c, base)
    detail = c.get(f"{base}/experiments/{exp['id']}/") if exp else None
    out = {"experiment": detail, "feature_states": feature_state_summary(env)}
    if args.json:
        print(dump(out))
        return
    if detail:
        keep = {k: detail.get(k) for k in ("id", "name", "status", "created_at", "started_at", "ended_at", "experiment_rollout")}
        keep["metrics"] = [(m["metric_name"], m["aggregation"], m["expected_direction"]) for m in detail.get("metrics", [])]
        print("experiment:", dump(keep))
    else:
        print("experiment: none")
    print("feature states for", env["FLAGSMITH_FEATURE_NAME"], dump(out["feature_states"]))


def refresh(args) -> None:
    c, env, ek, base = ctx()
    exp = current_experiment(c, base)
    if exp is None:
        sys.exit("no experiment")
    for what in ("exposures", "results"):
        try:
            c.post(f"{base}/experiments/{exp['id']}/{what}/refresh/")
            print(f"==> {what} refresh queued (202)")
        except APIError as e:
            print(f"==> {what} refresh refused: HTTP {e.status} {e.body[:200]}")


def results(args) -> None:
    c, env, ek, base = ctx()
    exp = current_experiment(c, base)
    if exp is None:
        sys.exit("no experiment")
    out = {w: c.get(f"{base}/experiments/{exp['id']}/{w}/") for w in ("exposures", "results")}
    print(dump(out))


def probe(args) -> None:
    """Evaluate N transient identities live (SDK API) and save their variants to
    run/probe-<label>.json; diff against a previous label with --against."""
    _, env, ek, _ = ctx()
    url = f"{env['FLAGSMITH_API_URL']}/api/v1/identities/"
    s = requests.Session()
    s.headers["X-Environment-Key"] = ek
    fname = env["FLAGSMITH_FEATURE_NAME"]
    res = {}
    for i in range(args.probe):
        ident = f"probe-{i}"
        r = s.post(url, json={"identifier": ident, "traits": [], "transient": True}, timeout=30)
        r.raise_for_status()
        flag = next(f for f in r.json()["flags"] if f["feature"]["name"] == fname)
        res[ident] = flag["feature_state_value"]
    counts: dict[str, int] = {}
    for v in res.values():
        counts[v] = counts.get(v, 0) + 1
    path = ROOT / "run" / f"probe-{args.label}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(res, indent=1))
    print(f"==> probe {args.label}: n={len(res)} value counts {counts} -> {path.relative_to(ROOT)}")
    if args.against:
        prev = json.loads((ROOT / "run" / f"probe-{args.against}.json").read_text())
        flips = sum(1 for k in res if k in prev and prev[k] != res[k])
        print(f"==> vs {args.against}: {flips}/{len(res)} identities changed value")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--create", action="store_true")
    g.add_argument("--start", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--refresh", action="store_true")
    g.add_argument("--results", action="store_true")
    g.add_argument("--probe", type=int, metavar="N")
    ap.add_argument("--label", default="now", help="--probe: label for run/probe-<label>.json")
    ap.add_argument("--against", help="--probe: earlier label to diff against")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    try:
        if args.create: create(args)
        elif args.start: start(args)
        elif args.status: status(args)
        elif args.refresh: refresh(args)
        elif args.results: results(args)
        else: probe(args)
    except APIError as e:
        sys.exit(f"API error: {e}")


if __name__ == "__main__":
    main()
