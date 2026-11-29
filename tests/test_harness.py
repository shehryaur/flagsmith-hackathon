"""condition.harness: offline evaluation over environment documents shaped exactly like
`flagsmith environment document` output from Flagsmith 2.295.2 (see run/env.json)."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import uuid

import pytest
from flag_engine.utils.hashing import get_hashed_percentage_for_object_ids

from condition.harness import (
    Evaluator,
    evaluate,
    evaluate_population,
    identity_key,
    load_document,
)

API_KEY = "testEnvKeyNotReal00000"


def _uuid(n: int) -> str:
    return str(uuid.UUID(int=n))


def mv(pairs, first_id=1, keyed=True):
    return [{"id": first_id + i,
             "multivariate_feature_option": {"id": 100 + i, "key": (k if keyed else None), "value": k},
             "mv_fs_value_uuid": _uuid(first_id + i), "percentage_allocation": w}
            for i, (k, w) in enumerate(pairs)]


def fs(name, seed, value="control", variants=None, priority=None, enabled=True, metadata=None, feature_id=1):
    out = {"django_id": seed, "enabled": enabled,
           "feature": {"id": feature_id, "name": name, "type": "MULTIVARIATE" if variants is not None else "STANDARD"},
           "feature_segment": None if priority is None else {"priority": priority},
           "feature_state_value": value, "featurestate_uuid": _uuid(10_000 + seed),
           "multivariate_feature_state_values": variants or []}
    if metadata:
        out["metadata"] = metadata
    return out


def cond(prop, op, value):
    return {"operator": op, "property_": prop, "value": value}


def segment(seg_id, name, conditions, states=(), rule_type="ALL"):
    return {"id": seg_id, "name": name, "feature_states": list(states),
            "rules": [{"type": "ALL", "conditions": [], "rules": [{"type": rule_type, "conditions": list(conditions), "rules": []}]}]}


def doc(states, segments=(), identity_overrides=(), composite=True):
    return {"allow_client_traits": True, "api_key": API_KEY, "feature_states": list(states),
            "hide_disabled_flags": None, "hide_sensitive_data": False, "id": 1,
            "identity_overrides": list(identity_overrides), "name": "Production",
            "project": {"id": 1, "name": "p", "hide_disabled_flags": False, "enable_realtime_updates": False,
                        "server_key_only_feature_ids": [], "segments": list(segments),
                        "organisation": {"id": 1, "name": "o", "feature_analytics": False,
                                         "stop_serving_flags": False, "persist_trait_data": True}},
            "updated_at": "2026-11-28T09:09:44.123632+00:00",
            "use_identity_composite_key_for_hashing": composite, "use_identity_overrides_in_local_eval": True}


AB = [("A", 50), ("B", 50)]


def test_evaluate__mv_feature__variant_follows_engine_hash_of_seed_and_composite_key():
    # Given
    d = doc([fs("f", 7, variants=mv(AB))])
    # When
    r = evaluate(d, "h00001", {})
    # Then: the bucket is hash([django_id, api_key + "_" + identifier]) against 0-50-100
    pct = get_hashed_percentage_for_object_ids(["7", f"{API_KEY}_h00001"])
    assert r["flags"]["f"]["variant"] == ("A" if pct < 50 else "B")
    assert r["served_by"]["f"] == {"key": "7", "source": "environment", "variants": (("A", 50.0), ("B", 50.0))}


def test_identity_key__composite_off__uses_identifier_or_given_key():
    d = doc([], composite=False)
    assert identity_key(d, "u1") == "u1"
    assert identity_key(d, "u1", key="42") == "42"
    assert identity_key(doc([]), "u1") == f"{API_KEY}_u1"


def test_evaluate__unkeyed_cli_variants__variant_none_value_set():
    d = doc([fs("f", 7, variants=mv(AB, keyed=False))])
    vals = {evaluate(d, f"u{i}", {})["flags"]["f"]["value"] for i in range(50)}
    assert vals == {"A", "B"}
    assert evaluate(d, "u1", {})["flags"]["f"]["variant"] is None


def test_evaluate__segment_override__matched_segment_and_served_by_reported():
    d = doc([fs("f", 1, value="default")],
            segments=[segment(5, "pro", [cond("plan", "EQUAL", "pro")], [fs("f", 2, value="pro-value", priority=0)])])
    r = evaluate(d, "u1", {"plan": "pro"})
    assert r["segments"] == ["pro"]
    assert r["flags"]["f"]["value"] == "pro-value"
    assert r["flags"]["f"]["reason"] == "TARGETING_MATCH; segment=pro"
    assert r["served_by"]["f"]["source"] == "segment:pro"
    assert evaluate(d, "u2", {"plan": "free"})["flags"]["f"]["reason"] == "DEFAULT"


def test_evaluate__two_matching_overrides__lowest_priority_serves():
    d = doc([fs("f", 1)], segments=[
        segment(5, "a", [cond("x", "EQUAL", "1")], [fs("f", 2, value="a", priority=1)]),
        segment(6, "b", [cond("x", "EQUAL", "1")], [fs("f", 3, value="b", priority=0)])])
    r = evaluate(d, "u", {"x": 1})
    assert r["flags"]["f"]["value"] == "b" and r["served_by"]["f"]["key"] == "3"


def test_evaluate__identity_override__wins_and_never_splits():
    d = doc([fs("f", 1, variants=mv(AB))],
            identity_overrides=[{"identifier": "vip", "identity_features": [fs("f", 9, value="vip", enabled=False)]}])
    r = evaluate(d, "vip", {})
    assert (r["flags"]["f"]["value"], r["flags"]["f"]["enabled"], r["flags"]["f"]["variant"]) == ("vip", False, None)
    assert r["served_by"]["f"]["source"] == "identity_override"
    assert evaluate(d, "other", {})["flags"]["f"]["enabled"] is True


def test_evaluate_population__matches_single_evaluations_and_keeps_order():
    d = doc([fs("f", 3, variants=mv(AB))])
    pop = [{"identifier": f"u{i}", "traits": {}} for i in range(20)]
    assert [e["flags"] for e in evaluate_population(d, pop)] == [evaluate(d, u["identifier"])["flags"] for u in pop]


def test_load_document__roundtrip(tmp_path):
    d = doc([fs("f", 1)])
    p = tmp_path / "env.json"
    p.write_text(json.dumps(d))
    assert load_document(p) == d


def test_evaluator__does_not_mutate_document():
    d = doc([fs("f", 1, variants=mv(AB))], identity_overrides=[{"identifier": "x", "identity_features": [fs("f", 9)]}])
    snapshot = copy.deepcopy(d)
    ev = Evaluator(d)
    ev.evaluate("x", {"a": 1})
    ev.evaluate("y", {})
    assert d == snapshot


def _live_ready() -> bool:
    return bool(shutil.which(os.path.expanduser("~/.local/bin/flagsmith"))) and os.path.exists(".env") and \
        os.environ.get("CONDITION_LIVE", "1") != "0"


@pytest.mark.skipif(not _live_ready(), reason="live Flagsmith not configured")
def test_live_parity__sample_of_persisted_identities():
    """Integration: offline == `flagsmith evaluate --identity` for 60 persisted identities."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "findings"))
    import psycopg
    from live_parity import main

    try:
        rc = main(["--n", "60"])
    except (subprocess.SubprocessError, RuntimeError, OSError, psycopg.OperationalError) as e:
        pytest.skip(f"live server unreachable: {e}")
    assert rc == 0
