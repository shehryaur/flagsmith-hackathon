"""Read experiment units back from Flagsmith's own Postgres events table.

Mirrors Flagsmith's results pipeline (vendor .../api/experimentation/results_query.py) so the
units we analyse are exactly the identities Flagsmith counts:

* exposures (`exposures_cte`): `$flag_exposure` events for this environment + feature with
  `window_start <= timestamp < window_end`, grouped by identifier. An identity whose exposures
  carry more than one distinct `coalesce(value, '')` is **quarantined** (dropped, counted as
  Flagsmith's "excluded identities"); otherwise its variant is the value and its
  `first_exposure` the earliest timestamp.
* metrics (`_MetricSlot`): metric events joined by identifier, inside the same window, and only
  if `timestamp >= first_exposure`. `occurrence` -> 1 if any such event, `count` -> number,
  `sum` / `mean` -> sum / mean of `value` read like `PostgresDialect.float_or_zero` (non-numeric -> 0).
* window = `[experiment.started_at, experiment.ended_at or now)` (tasks.py).

Unit shape (docs/INTERFACES.md):
    {"identifier", "traits", "arm", "propensity", "outcomes": {"visit", "conversion", "spend"}}
Traits come from the identity's first exposure event (`traits` JSON), with Hillstrom types
restored (`condition.replay.TRAIT_TYPES`). Propensity = the experiment's configured split
(`condition.flagsmith_api.experiment_propensities`).

    uv run python -m condition.ingest --json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from condition.flagsmith_api import Flagsmith, config, experiment_propensities, parse_ts

EXPOSURE_EVENT = "$flag_exposure"
DEFAULT_METRICS = {  # outcome name -> (event, aggregation); used when the API is unavailable
    "visit": ("visit", "occurrence"),
    "conversion": ("conversion", "occurrence"),
    "spend": ("spend", "sum"),
}
_NUMERIC = re.compile(r"^[-+]?([0-9]{1,30}([.][0-9]{0,30})?|[.][0-9]{1,30})([eE][-+]?[0-9]{1,2})?$")


def float_or_zero(v: Any) -> float:
    """PostgresDialect.float_or_zero on the stored text value."""
    if v is None:
        return 0.0
    s = v if isinstance(v, str) else str(v)
    if not _NUMERIC.match(s):
        return 0.0
    f = float(s)
    return f if math.isfinite(f) else 0.0


def restore_traits(raw: Any, types: dict[str, type] | None = None) -> dict[str, Any]:
    """Parse the stored traits JSON text; coerce known keys to their declared types."""
    if raw is None or raw == "":
        return {}
    traits = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if not isinstance(traits, dict):
        return {}
    for k, t in (types or {}).items():
        if k in traits and traits[k] is not None and not isinstance(traits[k], t):
            v = traits[k]
            if t is bool:
                traits[k] = v in (1, "1", "true", "True") if not isinstance(v, bool) else v
            else:
                try:
                    traits[k] = t(v)
                except (TypeError, ValueError):
                    pass
    return traits


def _in_window(ts: datetime, ws: datetime | None, we: datetime | None) -> bool:
    return (ws is None or ts >= ws) and (we is None or ts < we)


def dedupe_exposures(rows: Iterable[dict], window_start: datetime | None = None,
                     window_end: datetime | None = None) -> tuple[dict[str, dict], dict[str, Any]]:
    """Flagsmith's `exposures_cte` in Python.

    rows: dicts with identifier, value, timestamp (tz-aware datetime), optional traits, id.
    Returns ({identifier: {"variant", "first_exposure", "traits_raw"}}, stats). Quarantined
    identities are not in the dict; stats["quarantined"] counts them.
    """
    groups: dict[str, list[dict]] = defaultdict(list)
    stats = Counter()
    for r in rows:
        if not _in_window(r["timestamp"], window_start, window_end):
            stats["exposure_events_out_of_window"] += 1
            continue
        if r.get("identifier") is None:
            # Flagsmith would GROUP BY NULL into one pseudo-identity; we can't use it as a unit.
            stats["exposure_events_null_identifier"] += 1
            continue
        stats["exposure_events"] += 1
        groups[r["identifier"]].append(r)
    out: dict[str, dict] = {}
    quarantined: list[str] = []
    for ident, evs in groups.items():
        values = {(e.get("value") if e.get("value") is not None else "") for e in evs}
        if len(values) > 1:
            quarantined.append(ident)
            continue
        first = min(evs, key=lambda e: (e["timestamp"], e.get("id", 0)))
        out[ident] = {"variant": values.pop(), "first_exposure": first["timestamp"],
                      "traits_raw": first.get("traits"), "n_exposures": len(evs)}
    stats["identities"] = len(groups)
    stats["quarantined"] = len(quarantined)
    stats["duplicate_exposure_events"] = sum(max(0, len(e) - 1) for e in groups.values())
    s = dict(stats)
    s["quarantined_examples"] = sorted(quarantined)[:10]
    return out, s


def attribute_metrics(exposures: dict[str, dict], metric_rows: Iterable[dict],
                      metrics: dict[str, tuple[str, str]], window_start: datetime | None = None,
                      window_end: datetime | None = None) -> dict[str, dict[str, float]]:
    """Per identity, each outcome per Flagsmith's `_MetricSlot.unit_select`.

    metric_rows: dicts with identifier, event, value, timestamp. metrics: name -> (event, aggregation).
    """
    by_event: dict[str, list[str]] = defaultdict(list)
    for name, (event, _agg) in metrics.items():
        by_event[event].append(name)
    acc: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for m in metric_rows:
        e = exposures.get(m.get("identifier"))
        if e is None or m["event"] not in by_event:
            continue
        if not _in_window(m["timestamp"], window_start, window_end) or m["timestamp"] < e["first_exposure"]:
            continue
        for name in by_event[m["event"]]:
            acc[m["identifier"]][name].append(float_or_zero(m.get("value")))
    out: dict[str, dict[str, float]] = {}
    for ident in exposures:
        vals = acc.get(ident, {})
        o: dict[str, float] = {}
        for name, (_event, agg) in metrics.items():
            xs = vals.get(name, [])
            if agg == "occurrence":
                o[name] = 1 if xs else 0
            elif agg == "count":
                o[name] = len(xs)
            elif agg == "sum":
                o[name] = float(sum(xs))
            elif agg == "mean":
                o[name] = float(sum(xs) / len(xs)) if xs else 0.0
            else:
                raise ValueError(f"unsupported aggregation {agg!r}")
        out[ident] = o
    return out


def build_units(exposure_rows: Iterable[dict], metric_rows: Iterable[dict], *,
                propensities: dict[str, float], metrics: dict[str, tuple[str, str]] | None = None,
                window_start: datetime | None = None, window_end: datetime | None = None,
                trait_types: dict[str, type] | None = None) -> tuple[list[dict], dict[str, Any]]:
    metrics = metrics or DEFAULT_METRICS
    exposures, stats = dedupe_exposures(exposure_rows, window_start, window_end)
    outcomes = attribute_metrics(exposures, metric_rows, metrics, window_start, window_end)
    units, unknown = [], Counter()
    for ident in sorted(exposures):
        e = exposures[ident]
        p = propensities.get(e["variant"])
        if p is None:
            unknown[e["variant"]] += 1
        units.append({"identifier": ident, "traits": restore_traits(e["traits_raw"], trait_types),
                      "arm": e["variant"], "propensity": p, "outcomes": outcomes[ident]})
    stats["units"] = len(units)
    stats["unknown_arms"] = dict(unknown)
    stats["per_arm"] = arm_summary(units, list(metrics))
    return units, stats


def arm_summary(units: list[dict], outcome_names: list[str]) -> dict[str, dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for u in units:
        by[u["arm"]].append(u)
    out = {}
    for arm in sorted(by):
        us = by[arm]
        n = len(us)
        row: dict[str, Any] = {"n": n}
        for k in outcome_names:
            s = sum(u["outcomes"][k] for u in us)
            row[f"{k}_sum"] = round(s, 2)
            row[f"{k}_mean"] = round(s / n, 6)
        out[arm] = row
    return out


# ---- live -----------------------------------------------------------------------------------

def fetch_rows(dsn: str, table: str, environment_key: str, feature: str, events: list[str],
               window_start: datetime, window_end: datetime) -> tuple[list[dict], list[dict]]:
    import psycopg
    from psycopg.rows import dict_row

    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", table):
        raise ValueError(f"bad table name {table!r}")
    with psycopg.connect(dsn, connect_timeout=5, row_factory=dict_row) as conn:
        expo = conn.execute(
            f"select id, identifier, value, traits, timestamp from {table} "
            "where environment_key = %s and event = %s and feature_name = %s "
            "and timestamp >= %s and timestamp < %s",
            (environment_key, EXPOSURE_EVENT, feature, window_start, window_end)).fetchall()
        mets = conn.execute(
            f"select identifier, event, value, timestamp from {table} "
            "where environment_key = %s and event = any(%s) and timestamp >= %s and timestamp < %s",
            (environment_key, events, window_start, window_end)).fetchall()
    return expo, mets


def experiment_metrics(fs: Flagsmith, exp: dict) -> dict[str, tuple[str, str]]:
    defs = fs.metric_definitions()
    out = {}
    for m in exp.get("metrics", []):
        d = defs.get(m["metric"])
        if d:
            out[d["name"]] = (d["event"], d["aggregation"])
    return out or dict(DEFAULT_METRICS)


def load_units_from_flagsmith(environment_key: str | None = None, feature: str = "email_campaign",
                              experiment_id: int | str | None = None,
                              window_end: datetime | None = None) -> tuple[list[dict], dict[str, Any]]:
    """Units for the running/completed experiment on `feature`, read from Flagsmith's Postgres."""
    from condition.replay import TRAIT_TYPES

    cfg = config()
    fs = Flagsmith(cfg)
    env_key = environment_key or cfg["FLAGSMITH_CLIENT_ENVIRONMENT_KEY"]
    exp = fs.experiment(experiment_id, env_key)
    if exp["feature"]["name"] != feature:
        raise ValueError(f"experiment {exp['id']} is on {exp['feature']['name']!r}, not {feature!r}")
    if not exp.get("started_at"):
        raise ValueError(f"experiment {exp['id']} has not started")
    ws = parse_ts(exp["started_at"])
    we = window_end or (parse_ts(exp["ended_at"]) if exp.get("ended_at") else datetime.now(UTC))
    props = experiment_propensities(exp)
    metrics = experiment_metrics(fs, exp)
    t0 = time.time()
    expo, mets = fetch_rows(cfg["CONDITION_PG_DSN"], cfg["CONDITION_EVENTS_TABLE"], env_key, feature,
                            sorted({e for e, _ in metrics.values()}), ws, we)
    units, stats = build_units(expo, mets, propensities=props, metrics=metrics, window_start=ws,
                               window_end=we, trait_types=TRAIT_TYPES)
    stats.update(experiment_id=exp["id"], experiment_status=exp["status"], feature=feature,
                 window=[ws.isoformat(), we.isoformat()], propensities=props,
                 metrics={k: list(v) for k, v in metrics.items()}, metric_events=len(mets),
                 seconds=round(time.time() - t0, 2), source="flagsmith-postgres")
    return units, stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--feature", default=None)
    ap.add_argument("--environment-key", default=None)
    ap.add_argument("--experiment", default=None)
    ap.add_argument("--out", help="write units as JSON lines to this path")
    ap.add_argument("--check-csv", action="store_true",
                    help="compare per-arm counts/outcomes with data/hillstrom.csv (replay prefix h)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    feature = a.feature or config()["FLAGSMITH_FEATURE_NAME"]
    units, stats = load_units_from_flagsmith(a.environment_key, feature, a.experiment)
    if a.out:
        with open(a.out, "w") as f:
            f.writelines(json.dumps(u) + "\n" for u in units)
        stats["written"] = a.out
    if a.check_csv:
        stats["csv_check"] = check_against_csv(units)
    if a.json:
        print(json.dumps(stats, indent=2, default=str))
    else:
        print(f"units={stats['units']} identities={stats['identities']} quarantined={stats['quarantined']} "
              f"window={stats['window']}")
        for arm, r in stats["per_arm"].items():
            print(f"  {arm:<8} " + "  ".join(f"{k}={v}" for k, v in r.items()))
        if "csv_check" in stats:
            print("  csv_check:", json.dumps(stats["csv_check"]))
    return 0


def check_against_csv(units: list[dict]) -> dict[str, Any]:
    """Unit-by-unit comparison with the source CSV (identifier h<rownum> -> CSV row)."""
    from condition.replay import identifier, load_rows

    rows = {identifier(r["rownum"]): r for r in load_rows()}
    mism = Counter()
    seen = 0
    for u in units:
        r = rows.get(u["identifier"])
        if r is None:
            mism["not_in_csv"] += 1
            continue
        seen += 1
        if u["arm"] != r["arm"]:
            mism["arm"] += 1
        if u["traits"] != r["traits"]:
            mism["traits"] += 1
        for k in ("visit", "conversion"):
            if u["outcomes"].get(k) != r[k]:
                mism[k] += 1
        if abs(u["outcomes"].get("spend", 0.0) - r["spend"]) > 1e-9:
            mism["spend"] += 1
    return {"csv_rows": len(rows), "matched_units": seen, "missing_from_flagsmith": len(rows) - seen,
            "mismatches": dict(mism), "exact": seen == len(rows) and not mism}


if __name__ == "__main__":
    sys.exit(main())
