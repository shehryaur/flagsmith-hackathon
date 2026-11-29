"""``condition dashboard``: a small live web page for judges / demo viewers.

It serves one static page (dashboard.html) and ``/api/state``, which is rebuilt on every
request from (a) the files the CLI writes under run/ and (b) the live self-hosted Flagsmith
(health, environment document, experiment exposures + results). Nothing is cached on disk and
no number is typed in by hand: if a file is missing the panel says so.

    uv run condition dashboard            # http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from condition import activity

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / "run"
PAGE = Path(__file__).with_name("dashboard.html")            # simple story for everyone
DETAILS = Path(__file__).with_name("dashboard_details.html")  # full numbers for technical readers
MAIN_CONTEXTS = ("global", "womens_campaign")


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _mtime(path: Path) -> str | None:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(path.stat().st_mtime))
    except OSError:
        return None


# --------------------------------------------------------------------------- files under run/
def _gate_a() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for rep_path in sorted(RUN.glob("*/report.json")):
        rep = _load(rep_path)
        if not rep or "rows" not in rep:
            continue
        rows = []
        for r in rep["rows"]:
            g = r.get("gate_a") or {}
            rows.append({"candidate": r["candidate"], "source": r.get("source"), "verdict": r.get("verdict"),
                         "reason": r.get("reason"), "train_gain": g.get("train_gain"), "gain": g.get("gain"),
                         "ci": g.get("ci"), "certified": (g.get("engine_certified") or {}).get("agreement")})
        out[rep_path.parent.name] = {
            "at": _mtime(rep_path), "context": rep.get("context"), "source": rep.get("source"),
            "n_train": rep.get("n_train"), "n_test": rep.get("n_test"), "best_baseline": rep.get("best_baseline"),
            "min_effect": rep.get("min_effect"), "recommendation": rep.get("recommendation"),
            "multiplicity": rep.get("multiplicity"), "rows": rows,
        }
    return out


def _plan_summary(path: Path) -> dict[str, Any] | None:
    plan = _load(path)
    if not plan:
        return None
    gb = plan.get("gate_b") or {}
    return {"at": _mtime(path), "path": str(path.relative_to(ROOT)), "feature": plan.get("feature"),
            "plan_hash": (plan.get("plan_hash") or "")[:12], "candidate": (plan.get("provenance") or {}).get("candidate"),
            "verdict": (plan.get("provenance") or {}).get("gate_a_verdict"),
            "blocking": gb.get("blocking"), "population": gb.get("population"), "flips": gb.get("flips"),
            "segments": (plan.get("summary") or {}).get("segments"),
            "findings": [{k: f.get(k) for k in ("code", "severity", "count", "message")} for f in gb.get("findings", [])]}


def _deploy() -> dict[str, Any]:
    plan = _load(RUN / "plan.json") or {}
    approved = _load(RUN / "approved_plan.json") or {}
    applied = _load(RUN / "applied.json")
    verify = _load(RUN / "verify.json")
    ph = plan.get("plan_hash")
    return {
        "plan": _plan_summary(RUN / "plan.json"),
        "unsafe": _plan_summary(max((p for p in (RUN / "unsafe" / "plan.json", RUN / "demo-unsafe" / "plan.json")
                                     if p.exists()), key=lambda p: p.stat().st_mtime, default=RUN / "unsafe" / "plan.json")),
        "approved": bool(approved) and approved.get("plan_hash") == ph,
        "approved_at": _mtime(RUN / "approved_plan.json"),
        "applied": None if not applied else {
            "at": applied.get("finished_at"), "feature": applied.get("feature"), "created": applied.get("created"),
            "rolled_back_at": applied.get("rolled_back_at"), "dry_run": applied.get("dry_run"),
            "plan_hash": (applied.get("plan_hash") or "")[:12]},
        "verify": None if not verify else {
            "at": _mtime(RUN / "verify.json"), "ok": verify.get("ok"),
            "offline": {k: verify["offline"].get(k) for k in ("agree", "units", "served")},
            "live": {k: verify["live"].get(k) for k in ("agree", "sampled", "served")},
            "reaudit": {k: verify["reaudit"].get(k) for k in ("blocking", "flips_predicted", "flips_actual")}},
    }


def _f1_history() -> list[dict[str, Any]]:
    out = []
    p = RUN / "live_f1_history.jsonl"
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            out.append({"at": d.get("at"), "predicted": (d.get("f1") or {}).get("predicted"),
                        "observed": d.get("flagsmith_excluded_identities"), "match": d.get("match"),
                        "f12_predicted": (d.get("f12") or {}).get("predicted"),
                        "f12_observed": (d.get("f12") or {}).get("observed_live")})
    return out


# --------------------------------------------------------------------------- live Flagsmith
_live_cache: dict[str, Any] = {"t": 0.0, "v": None}
_live_lock = threading.Lock()


def _doc_counts(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    if not doc:
        return None
    segs = doc.get("project", {}).get("segments", [])
    per_feature: dict[str, int] = {}
    for s in segs:
        for fs in s.get("feature_states", []):
            per_feature[fs["feature"]["name"]] = per_feature.get(fs["feature"]["name"], 0) + 1
    features = []
    for fs in doc.get("feature_states", []):
        name = fs["feature"]["name"]
        features.append({"name": name, "enabled": fs.get("enabled"),  # values omitted: may be secret
                         "variants": len(fs.get("multivariate_feature_state_values") or []),
                         "overrides": per_feature.get(name, 0)})
    return {"features": sorted(features, key=lambda f: f["name"]), "segments": len(segs),
            "overrides": sum(per_feature.values()),
            "segment_names": sorted(s["name"] for s in segs)}


def _live() -> dict[str, Any]:
    with _live_lock:
        if time.time() - _live_cache["t"] < 2.0 and _live_cache["v"] is not None:
            return _live_cache["v"]
        v: dict[str, Any] = {"up": False}
        try:
            import requests

            from condition.flagsmith_api import Flagsmith

            f = Flagsmith()
            v["url"] = f.base
            ver = requests.get(f"{f.base}/version/", timeout=3).json()
            v.update(up=True, version=ver.get("image_tag") or ver.get("package_versions", {}).get("."))
            doc = requests.get(f"{f.base}/api/v1/environment-document/",
                               headers={"X-Environment-Key": f.server_key}, timeout=10).json()
            v["doc"] = _doc_counts(doc)
            try:
                exp = f.experiment()
                v["experiment"] = {k: exp.get(k) for k in ("id", "name", "status", "started_at")}
                ex = (f.stored("exposures").get("exposures") or {})
                pts = ((ex.get("payload") or {}).get("timeseries") or {}).get("points", [])
                by: dict[str, int] = {}
                for p in pts:
                    for k, n in (p.get("new_identities") or {}).items():
                        by[k] = by.get(k, 0) + n
                v["exposures"] = {"as_of": ex.get("as_of"), "by_variant": by,
                                  "excluded": (ex.get("payload") or {}).get("excluded_identities")}
                names = {mid: m["name"] for mid, m in f.metric_definitions().items()}
                res = (f.stored("results").get("results") or {}).get("payload") or {}
                metrics = []
                for m in res.get("metrics", []):
                    rates = {k: (x["sum"] / x["n"] if x.get("n") else None) for k, x in m.get("variants", {}).items()}
                    metrics.append({"name": names.get(m.get("metric_id"), str(m.get("metric_id"))), "rates": rates,
                                    "inference": m.get("inference")})
                v["results"] = metrics
            except Exception as e:  # noqa: BLE001
                v["experiment_error"] = str(e)[:200]
        except Exception as e:  # noqa: BLE001
            v["error"] = str(e)[:200]
        _live_cache.update(t=time.time(), v=v)
        return v


STALE_SECONDS = 5 * 60  # a "start" with no "end" after this long was interrupted, not running


def _open_runs(acts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    from datetime import datetime, timezone

    open_runs: dict[str, dict[str, Any]] = {}
    for a in acts:  # in order, so a later start with a reused id reopens it
        if a.get("event") == "start":
            open_runs[a.get("id")] = a
        elif a.get("event") == "end":
            open_runs.pop(a.get("id"), None)
    now = datetime.now(timezone.utc)
    return {k: v for k, v in open_runs.items()
            if (now - datetime.fromisoformat(v["at"])).total_seconds() < STALE_SECONDS}


def state() -> dict[str, Any]:
    acts = activity.tail(60)
    open_runs = _open_runs(acts)
    return {
        "now": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "flagsmith": _live(),
        "before": _doc_counts(_load(RUN / "env_before.json")),
        "before_at": _mtime(RUN / "env_before.json"),
        "gate_a": _gate_a(),
        "deploy": _deploy(),
        "f1_live": _f1_history(),
        "evals": {"gate_a": _load(RUN / "evals" / "eval_gate_a.json") or _load(ROOT / "docs" / "evals" / "eval_gate_a.json"),
                  "gate_b": _load(RUN / "evals" / "eval_gate_b.json") or _load(ROOT / "docs" / "evals" / "eval_gate_b.json")},
        "tests": _load(RUN / "tests.json"),
        "demo_started": (_load(RUN / "demo_started.json") or {}).get("at"),
        "activity": [a for a in acts if a.get("event") == "end"][-40:],
        "running": list(open_runs.values()),
    }


# --------------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/api/reset":
            with _live_lock:
                _live_cache["t"] = 0.0
            res = reset_run()
            self._send(200 if res["ok"] else 409, json.dumps(res).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/state"):
            self._send(200, json.dumps(state(), default=str).encode(), "application/json")
        elif self.path in ("/", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif self.path.rstrip("/") == "/details":
            self._send(200, DETAILS.read_bytes(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")


RESET_PATHS = ("global", "womens_campaign", "unsafe", "demo-unsafe", "demo-segment", "plan.json",
               "approved_plan.json", "applied.json", "verify.json", "apply_log.jsonl", "env_before.json",
               "env_after_plan.json", "env_after_apply.json", "activity.jsonl", "demo_started.json")


def reset_run() -> dict[str, Any]:
    """Clear the dashboard for a fresh run: undo anything still applied, then archive (not delete) results.

    The 100-trial evals and the live-proof history are kept (they are not part of a single run)."""
    if _open_runs(activity.tail(60)):
        return {"ok": False, "error": "a command is still running"}
    rb = subprocess.run([sys.executable, "-m", "condition.cli", "rollback"], cwd=ROOT, capture_output=True,
                        text=True, check=False, timeout=300)
    arch = RUN / "archive" / time.strftime("%Y%m%d-%H%M%S")
    moved = []
    for name in RESET_PATHS:
        p = RUN / name
        if p.exists():
            arch.mkdir(parents=True, exist_ok=True)
            p.rename(arch / name)
            moved.append(name)
    from datetime import datetime, timezone

    # fresh start marker: results (incl. live-proof history) from before now no longer count as "this run"
    (RUN / "demo_started.json").write_text(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds")}))
    return {"ok": True, "archived_to": str(arch.relative_to(ROOT)) if moved else None, "moved": moved,
            "rollback_rc": rb.returncode}


def record_tests() -> int:
    """Run pytest and store the counts for the dashboard (run/tests.json)."""
    t0 = time.time()
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=ROOT,
                       capture_output=True, text=True, check=False)
    last = [ln for ln in p.stdout.splitlines() if ln.strip()][-1:] or [""]
    import re

    counts = {k: int(n) for n, k in re.findall(r"(\d+) (passed|failed|errors?|skipped)", last[0])}
    RUN.mkdir(exist_ok=True)
    (RUN / "tests.json").write_text(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "rc": p.returncode,
                                                "summary": last[0], "seconds": round(time.time() - t0, 1),
                                                **counts}, indent=1))
    print(last[0])
    return p.returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="condition dashboard", description=__doc__)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open the browser")
    ap.add_argument("--tests", action="store_true", help="run pytest, record run/tests.json, exit")
    ap.add_argument("--dump", action="store_true", help="print /api/state JSON and exit")
    ap.add_argument("--reset", action="store_true", help="clear this run's results (undo + archive), exit")
    a = ap.parse_args(argv)
    if a.tests:
        return record_tests()
    if a.reset:
        res = reset_run()
        print(json.dumps(res))
        return 0 if res["ok"] else 1
    if a.dump:
        print(json.dumps(state(), indent=1, default=str))
        return 0
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    url = f"http://127.0.0.1:{a.port}/"
    print(f"Condition dashboard: {url}  (Ctrl-C to stop). Run condition commands in another terminal.")
    if a.open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
