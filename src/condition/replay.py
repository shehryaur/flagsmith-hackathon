"""Replay the Hillstrom randomized email experiment into a live self-hosted Flagsmith.

Real 2008 data, replayed now: each of the 64,000 customers keeps the arm they were
*actually* randomized to in 2008 ("Mens E-Mail" -> mens, "Womens E-Mail" -> womens,
"No E-Mail" -> control). Only the timestamps are new, because the events endpoint
rejects anything older than 10 days (experimentation/sdk_events.py).

Per CSV row (1-based rownum) we send to POST /api/v1/events/ (X-Environment-Key: client key):
  $flag_exposure  feature_name=email_campaign, value=<variant key>, traits={typed Hillstrom traits}
  visit           if visit == 1        (metric "visit", aggregation occurrence)
  conversion      if conversion == 1   (metric "conversion", occurrence)
  spend           value=<spend float>, if spend > 0  (metric "spend", aggregation sum over value)

Timestamps (int ms): the rows are spread evenly over [T_end - span, T_end] where T_end is
a few seconds before the script starts, so every event is strictly after the experiment's
started_at, within 10 days, and already in the past when the results refresh runs (events
stamped after a refresh's as_of are not counted). Metric events follow their exposure by
1-3 ms, which keeps them after that identity's first exposure (results_query.py attribution)
and before the next identity's exposure.

    uv run python -m condition.replay                  # full replay (skips identities already in the DB)
    uv run python -m condition.replay --limit 500      # first 500 rows only
    uv run python -m condition.replay --purge          # delete events for the prefix first, then replay
    uv run python -m condition.replay --refresh --wait # also queue exposures/results refresh and print results
    uv run python -m condition.replay --persist-identities 2000   # also persist 2000 identities + traits
    uv run python -m condition.replay --verify-only    # just refresh (if allowed) and check Flagsmith's results
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from condition.flagsmith_api import (
    REFRESH_THROTTLE_SECONDS,
    ROOT,
    Flagsmith,
    FlagsmithError,
    config,
    dumps_compact,
    parse_ts,
)

CSV_PATH = ROOT / "data" / "hillstrom.csv"
ARM_KEYS = {"Mens E-Mail": "mens", "Womens E-Mail": "womens", "No E-Mail": "control"}
# Hillstrom trait schema -> Python type sent in the exposure's traits (also used by ingest).
TRAIT_TYPES: dict[str, type] = {
    "recency": int, "history_segment": str, "history": float, "mens": bool,
    "womens": bool, "zip_code": str, "newbie": bool, "channel": str,
}
METRIC_EVENTS = ("visit", "conversion", "spend")
BATCH_TARGET_BYTES = 1_800_000  # stay comfortably under the 2 MiB body limit


def identifier(rownum: int, prefix: str = "h") -> str:
    return f"{prefix}{rownum:05d}"


def typed_traits(row: dict[str, str]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, t in TRAIT_TYPES.items():
        v = row[k]
        out[k] = (v.strip() == "1") if t is bool else t(v)
    return out


def load_rows(path: Path = CSV_PATH, limit: int | None = None) -> list[dict]:
    """[{rownum, identifier, arm, traits, visit, conversion, spend}] in CSV order."""
    rows = []
    with path.open(newline="") as f:
        for i, r in enumerate(csv.DictReader(f), start=1):
            if limit is not None and i > limit:
                break
            rows.append({
                "rownum": i, "arm": ARM_KEYS[r["segment"]], "traits": typed_traits(r),
                "visit": int(r["visit"]), "conversion": int(r["conversion"]), "spend": float(r["spend"]),
            })
    return rows


def unit_events(row: dict, ident: str, t_ms: int, feature: str) -> list[dict]:
    meta = {"source": "condition-replay", "dataset": "hillstrom-2008", "row": row["rownum"]}
    ev = [{"event": "$flag_exposure", "feature_name": feature, "identifier": ident,
           "value": row["arm"], "traits": row["traits"], "timestamp": t_ms, "metadata": meta}]
    if row["visit"]:
        ev.append({"event": "visit", "identifier": ident, "timestamp": t_ms + 1})
    if row["conversion"]:
        ev.append({"event": "conversion", "identifier": ident, "timestamp": t_ms + 2})
    if row["spend"] > 0:
        ev.append({"event": "spend", "identifier": ident, "value": row["spend"], "timestamp": t_ms + 3})
    return ev


def batches(groups: list[list[dict]], target: int = BATCH_TARGET_BYTES):
    """Yield serialised {"events": [...]} bodies <= target bytes; an identity's events stay together."""
    cur: list[dict] = []
    size = len(b'{"events":[]}')
    for g in groups:
        gsize = sum(len(dumps_compact(e)) + 1 for e in g)
        if cur and size + gsize > target:
            yield dumps_compact({"events": cur}), len(cur)
            cur, size = [], len(b'{"events":[]}')
        cur.extend(g)
        size += gsize
    if cur:
        yield dumps_compact({"events": cur}), len(cur)


def existing_identifiers(cfg: dict, prefix: str) -> set[str] | None:
    """Identifiers that already have an exposure for this env/feature (None if the DB is unreachable)."""
    dsn = cfg.get("CONDITION_PG_DSN")
    if not dsn:
        return None
    try:
        import psycopg
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            rows = conn.execute(
                f"select distinct identifier from {cfg['CONDITION_EVENTS_TABLE']} "
                "where environment_key = %s and event = '$flag_exposure' and feature_name = %s "
                "and identifier like %s",
                (cfg["FLAGSMITH_CLIENT_ENVIRONMENT_KEY"], cfg["FLAGSMITH_FEATURE_NAME"], prefix + "%"),
            ).fetchall()
        return {r[0] for r in rows}
    except Exception as e:  # noqa: BLE001
        print(f"   (could not read existing events from Postgres: {e}; not skipping)", file=sys.stderr)
        return None


def purge(prefix: str) -> None:
    subprocess.run([str(ROOT / "scripts" / "infra" / "purge_events.sh"), prefix], check=True)


def persist_identities(fs: Flagsmith, rows: list[dict], n: int, prefix: str, chunk: int = 1000) -> int:
    """Persist the first n identities with their traits via PUT /api/v1/traits/bulk/ (server key)."""
    items = [{"identity": {"identifier": identifier(r["rownum"], prefix)}, "trait_key": k, "trait_value": v}
             for r in rows[:n] for k, v in r["traits"].items()]
    done = 0
    for i in range(0, len(items), chunk):
        for attempt in range(5):
            try:
                fs.bulk_traits(items[i:i + chunk])
                break
            except FlagsmithError as e:
                if e.status == 429 and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                raise
        done += len(items[i:i + chunk])
    return done // len(TRAIT_TYPES)


# ---- verification against Flagsmith's own results ------------------------------------------

def summarise_results(fs: Flagsmith) -> dict:
    exp = fs.experiment()
    metric_names = {m["metric"]: m["metric_name"] for m in exp.get("metrics", [])}
    expo = fs.stored("exposures")["exposures"]
    res = fs.stored("results")["results"]
    out = {"exposures_as_of": expo.get("as_of"), "results_as_of": res.get("as_of"),
           "excluded_identities": (expo.get("payload") or {}).get("excluded_identities"),
           "srm_p_value": (res.get("payload") or {}).get("srm_p_value"), "metrics": {}}
    for m in (res.get("payload") or {}).get("metrics", []):
        name = metric_names.get(m["metric_id"], str(m["metric_id"]))
        out["metrics"][name] = {
            v: {"n": s["n"], "sum": round(s["sum"], 2), "mean": round(s["sum"] / s["n"], 4) if s["n"] else None}
            for v, s in sorted(m["variants"].items())
        }
        inf = m.get("inference")
        if isinstance(inf, dict):
            out["metrics"][name]["_inference"] = {
                v: ({k: (round(x, 4) if isinstance(x, float) else x) for k, x in d.items()}
                    if isinstance(d, dict) else d)
                for v, d in inf.items()}
    return out


def csv_truth(rows: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for arm in ("control", "mens", "womens"):
        rs = [r for r in rows if r["arm"] == arm]
        n = len(rs)
        out[arm] = {"n": n, "visit": sum(r["visit"] for r in rs) / n, "conversion": sum(r["conversion"] for r in rs) / n,
                    "spend_sum": round(sum(r["spend"] for r in rs), 2)}
    return out


def refresh_and_wait(fs: Flagsmith, wait: bool, timeout: int = 900) -> None:
    """Queue exposures+results recomputes. With wait=True, sleeps out the 5-minute throttle
    (from the stored refresh_requested_at) instead of giving up on 429, then polls until as_of moves."""
    whats = ("exposures", "results")
    before = {w: fs.stored(w)[w] for w in whats}
    codes = {w: fs.refresh(w) for w in whats}
    print(f"==> refresh: {codes}  (202 queued, 429 = within 5 min of last refresh, 400 = not running)")
    if wait:
        for w in whats:
            if codes[w] == 429:
                last = before[w].get("refresh_requested_at") or before[w].get("as_of")
                ready = parse_ts(last) + timedelta(seconds=REFRESH_THROTTLE_SECONDS + 2)
                delay = (ready - datetime.now(UTC)).total_seconds()
                if 0 < delay < REFRESH_THROTTLE_SECONDS + 5:
                    print(f"   {w}: throttled, sleeping {delay:.0f}s until {ready:%H:%M:%S} UTC")
                    time.sleep(delay)
                codes[w] = fs.refresh(w)
                print(f"   {w}: retry -> {codes[w]}")
    if not wait or all(c != 202 for c in codes.values()):
        return
    t0 = time.time()
    while time.time() - t0 < timeout:
        now = {w: fs.stored(w)[w].get("as_of") for w in whats}
        if all(now[w] != before[w].get("as_of") for w, c in codes.items() if c == 202):
            print(f"==> refreshed in {time.time() - t0:.1f}s: as_of {now}")
            return
        time.sleep(2)
    print("!! refresh did not complete within timeout", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", type=Path, default=CSV_PATH)
    ap.add_argument("--prefix", default="h", help="identifier prefix (identifiers are <prefix><rownum:05d>)")
    ap.add_argument("--limit", type=int, help="only the first N rows")
    ap.add_argument("--span-minutes", type=float, default=30.0, help="spread exposures over the last N minutes")
    ap.add_argument("--purge", action="store_true", help="delete existing events for the prefix first")
    ap.add_argument("--no-skip", action="store_true", help="don't skip identifiers already present")
    ap.add_argument("--persist-identities", type=int, default=0, metavar="N",
                    help="also persist the first N identities + traits (PUT /api/v1/traits/bulk/)")
    ap.add_argument("--refresh", action="store_true", help="queue exposures+results refresh after posting")
    ap.add_argument("--wait", action="store_true", help="with --refresh: wait for the task processor")
    ap.add_argument("--verify-only", action="store_true", help="skip posting; refresh (if allowed) + compare")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    cfg = config()
    fs = Flagsmith(cfg)
    feature = cfg["FLAGSMITH_FEATURE_NAME"]
    rows = load_rows(a.csv, a.limit)
    report: dict = {"rows": len(rows), "label": "real 2008 Hillstrom data, replayed now"}

    if not a.verify_only:
        exp = fs.experiment()
        if exp["status"] != "running" or not exp.get("started_at"):
            sys.exit(f"experiment {exp['id']} is {exp['status']}; start it first (scripts/infra/experiment.py --start)")
        started = parse_ts(exp["started_at"])
        if a.purge and not a.dry_run:
            purge(a.prefix)
        skip = set() if (a.no_skip or a.dry_run) else (existing_identifiers(cfg, a.prefix) or set())
        todo = [r for r in rows if identifier(r["rownum"], a.prefix) not in skip]
        report["skipped_existing"] = len(rows) - len(todo)

        t_end = datetime.now(UTC) - timedelta(seconds=5)
        t_start = max(t_end - timedelta(minutes=a.span_minutes), started + timedelta(seconds=1),
                      t_end - timedelta(days=9))
        if t_start >= t_end:
            sys.exit("experiment started too recently to fit the replay window; wait a minute")
        start_ms, end_ms = int(t_start.timestamp() * 1000), int(t_end.timestamp() * 1000)
        step = (end_ms - start_ms - 10) / max(len(todo), 1)
        if todo and step < 4:
            sys.exit(f"span too short for {len(todo)} rows (need >= 4 ms per row); raise --span-minutes")
        groups = [unit_events(r, identifier(r["rownum"], a.prefix), start_ms + int(i * step), feature)
                  for i, r in enumerate(todo)]
        report["window"] = [t_start.isoformat(), t_end.isoformat()]
        report["events"] = sum(len(g) for g in groups)
        print(f"==> {len(todo)} identities to post ({report['skipped_existing']} already present), "
              f"{report['events']} events, stamped {t_start:%H:%M:%S}..{t_end:%H:%M:%S} UTC "
              f"(experiment started {started:%Y-%m-%d %H:%M:%S})")
        accepted, rejected, nb, t0 = 0, [], 0, time.time()
        for body, n in batches(groups):
            nb += 1
            if a.dry_run:
                accepted += n
                continue
            res = fs.post_events_raw(body)
            accepted += res.get("accepted", 0)
            rejected += res.get("rejected", [])
            print(f"   batch {nb}: {n} events, {len(body)/1e6:.2f} MB -> accepted {res.get('accepted')}, "
                  f"rejected {len(res.get('rejected', []))}")
        report.update(batches=nb, accepted=accepted, rejected=len(rejected), post_seconds=round(time.time() - t0, 1))
        if rejected:
            print(f"!! {len(rejected)} rejected, first: {rejected[:3]}", file=sys.stderr)
        if a.persist_identities and not a.dry_run:
            t1 = time.time()
            report["persisted_identities"] = persist_identities(fs, rows, a.persist_identities, a.prefix)
            report["persist_seconds"] = round(time.time() - t1, 1)
            print(f"==> persisted {report['persisted_identities']} identities with traits "
                  f"in {report['persist_seconds']}s")

    if (a.refresh or a.verify_only) and not a.dry_run:
        # Results only count events with timestamp < as_of (= refresh time); ours end 5 s before start.
        refresh_and_wait(fs, wait=a.wait or a.verify_only)
        report["flagsmith_results"] = summarise_results(fs)
        report["csv_truth"] = csv_truth(rows)

    if a.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        if "flagsmith_results" in report:
            fr = report["flagsmith_results"]
            print(f"==> Flagsmith results (as_of {fr['results_as_of']}), excluded_identities={fr['excluded_identities']}, "
                  f"srm_p_value={fr['srm_p_value']}")
            for name, by in fr["metrics"].items():
                print(f"   {name:<10} " + "  ".join(f"{v}: n={s['n']} mean={s['mean']}" for v, s in by.items()
                                                   if not v.startswith("_")))
            print("==> CSV truth: " + "  ".join(f"{k}: n={v['n']} visit={v['visit']:.4f}"
                                                for k, v in report["csv_truth"].items()))
        print(json.dumps({k: v for k, v in report.items() if k not in ("flagsmith_results", "csv_truth")},
                         default=str))
    return 0 if not report.get("rejected") else 1


if __name__ == "__main__":
    raise SystemExit(main())
