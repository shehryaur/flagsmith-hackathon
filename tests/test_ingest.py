"""condition.ingest: dedupe/quarantine + metric attribution, mirroring Flagsmith's results_query.py."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from condition.flagsmith_api import experiment_propensities
from condition.ingest import (
    attribute_metrics,
    build_units,
    dedupe_exposures,
    float_or_zero,
    restore_traits,
)

T0 = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
WS, WE = T0, T0 + timedelta(hours=1)
METRICS = {"visit": ("visit", "occurrence"), "conversion": ("conversion", "occurrence"), "spend": ("spend", "sum")}
PROPS = {"control": 1 / 3, "mens": 1 / 3, "womens": 1 / 3}


def t(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def expo(ident, value, minutes, traits=None, id_=0):
    return {"id": id_, "identifier": ident, "value": value, "timestamp": t(minutes), "traits": traits}


def met(ident, event, minutes, value=None):
    return {"identifier": ident, "event": event, "timestamp": t(minutes), "value": value}


def test_duplicate_exposures_same_value_are_deduped_first_exposure_kept():
    rows = [expo("a", "mens", 10, '{"recency": 3}', 2), expo("a", "mens", 5, '{"recency": 1}', 1),
            expo("a", "mens", 20, None, 3)]
    out, st = dedupe_exposures(rows, WS, WE)
    assert out["a"]["variant"] == "mens"
    assert out["a"]["first_exposure"] == t(5)
    assert out["a"]["traits_raw"] == '{"recency": 1}'  # traits from the first exposure
    assert st["quarantined"] == 0 and st["identities"] == 1 and st["duplicate_exposure_events"] == 2


def test_conflicting_values_are_quarantined_and_counted():
    rows = [expo("a", "mens", 1), expo("a", "womens", 2), expo("b", "control", 1)]
    out, st = dedupe_exposures(rows, WS, WE)
    assert "a" not in out and set(out) == {"b"}
    assert st["quarantined"] == 1 and st["quarantined_examples"] == ["a"]


def test_null_value_counts_as_empty_string_and_quarantines():
    # coalesce(value, '') : NULL and "mens" are two distinct values; NULL and "" are the same.
    out, st = dedupe_exposures([expo("a", None, 1), expo("a", "mens", 2),
                                expo("b", None, 1), expo("b", "", 2)], WS, WE)
    assert "a" not in out and st["quarantined"] == 1
    assert out["b"]["variant"] == ""


def test_exposure_window_is_half_open():
    rows = [expo("before", "mens", -1), expo("start", "mens", 0), expo("end", "mens", 60)]
    out, st = dedupe_exposures(rows, WS, WE)
    assert set(out) == {"start"}
    assert st["exposure_events_out_of_window"] == 2


def test_out_of_window_exposure_does_not_cause_quarantine():
    # Flagsmith filters by window before grouping, so a conflicting value outside it is ignored.
    out, st = dedupe_exposures([expo("a", "womens", -5), expo("a", "mens", 5)], WS, WE)
    assert out["a"]["variant"] == "mens" and st["quarantined"] == 0


def test_metrics_only_count_after_first_exposure_and_inside_window():
    exposures, _ = dedupe_exposures([expo("a", "mens", 10), expo("b", "control", 10)], WS, WE)
    rows = [met("a", "visit", 9),            # before first exposure: ignored
            met("b", "visit", 10),           # at first exposure: counted (>=)
            met("a", "conversion", 61),      # after window end: ignored
            met("a", "spend", 11, "12.5"), met("a", "spend", 12, "7.5"),
            met("a", "spend", 13, "abc"),    # non-numeric -> 0
            met("z", "visit", 11),           # never exposed: ignored
            met("a", "other", 11)]           # not a metric event
    o = attribute_metrics(exposures, rows, METRICS, WS, WE)
    assert o["a"] == {"visit": 0, "conversion": 0, "spend": 20.0}
    assert o["b"] == {"visit": 1, "conversion": 0, "spend": 0.0}


def test_occurrence_is_binary_count_and_mean_aggregations():
    exposures, _ = dedupe_exposures([expo("a", "mens", 0)], WS, WE)
    rows = [met("a", "visit", 1), met("a", "visit", 2), met("a", "spend", 3, "4"), met("a", "spend", 4, "6")]
    o = attribute_metrics(exposures, rows, {"v": ("visit", "occurrence"), "c": ("visit", "count"),
                                            "m": ("spend", "mean")}, WS, WE)
    assert o["a"] == {"v": 1, "c": 2, "m": 5.0}


def test_build_units_shape_traits_and_propensity():
    from condition.replay import TRAIT_TYPES

    rows = [expo("h00001", "womens", 1, '{"recency": 10, "history": 142, "mens": true, "womens": false,'
                 ' "zip_code": "Surburban", "newbie": false, "channel": "Phone", "history_segment": "2) $100 - $200"}'),
            expo("h00002", "mens", 2, "{}"), expo("h00002", "womens", 3, "{}")]
    units, st = build_units(rows, [met("h00001", "visit", 5)], propensities=PROPS, metrics=METRICS,
                            window_start=WS, window_end=WE, trait_types=TRAIT_TYPES)
    assert st["units"] == 1 and st["quarantined"] == 1
    (u,) = units
    assert u["identifier"] == "h00001" and u["arm"] == "womens" and u["propensity"] == pytest.approx(1 / 3)
    assert u["outcomes"] == {"visit": 1, "conversion": 0, "spend": 0.0}
    assert isinstance(u["traits"]["history"], float) and u["traits"]["history"] == 142.0
    assert u["traits"]["mens"] is True and u["traits"]["recency"] == 10
    assert st["per_arm"]["womens"]["visit_mean"] == 1.0


def test_restore_traits_and_float_or_zero():
    assert restore_traits('{"mens": 1, "recency": "3"}', {"mens": bool, "recency": int}) == {"mens": True, "recency": 3}
    assert restore_traits(None) == {}
    assert float_or_zero("29.99") == 29.99 and float_or_zero("1e3") == 1000.0
    assert float_or_zero("nan") == 0.0 and float_or_zero(None) == 0.0 and float_or_zero('"x"') == 0.0


def test_experiment_propensities_from_rollout_config():
    exp = {"experiment_rollout": {"rollout_percentage": 100.0, "audience": {"segments": []},
                                  "multivariate_feature_state_values": [
                                      {"multivariate_feature_option": 1, "percentage_allocation": 33.33},
                                      {"multivariate_feature_option": 2, "percentage_allocation": 33.33}]},
           "feature": {"multivariate_options": [{"id": 1, "key": "mens"}, {"id": 2, "key": "womens"}]}}
    p = experiment_propensities(exp)
    assert p["mens"] == pytest.approx(0.3333) and p["control"] == pytest.approx(0.3334)
    exp["experiment_rollout"]["rollout_percentage"] = 50.0
    p = experiment_propensities(exp)
    assert p["mens"] == pytest.approx(0.16665) and p["control"] == pytest.approx(1 - 0.3333)


# ---- integration (needs the local Flagsmith + replayed Hillstrom data) ---------------------

def _pg_reachable() -> bool:
    from condition.flagsmith_api import config

    dsn = config().get("CONDITION_PG_DSN") or os.environ.get("CONDITION_PG_DSN")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=2):
            return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _pg_reachable(), reason="CONDITION_PG_DSN not reachable")
def test_integration_hillstrom_units_match_csv():
    from condition.ingest import check_against_csv, load_units_from_flagsmith

    units, stats = load_units_from_flagsmith()
    if stats["units"] == 0:
        pytest.skip("no replayed events (run `python -m condition.replay`)")
    assert stats["quarantined"] == 0
    assert stats["units"] == 64000
    chk = check_against_csv(units)
    assert chk["exact"], chk
    assert stats["per_arm"]["control"]["visit_mean"] == pytest.approx(0.1062, abs=5e-4)
    assert stats["per_arm"]["mens"]["visit_mean"] == pytest.approx(0.1828, abs=5e-4)
    assert stats["per_arm"]["womens"]["visit_mean"] == pytest.approx(0.1514, abs=5e-4)
