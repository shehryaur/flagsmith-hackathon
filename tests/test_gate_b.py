"""condition.gate_b.check_change on documents shaped like real Flagsmith 2.295.2 output."""

from __future__ import annotations

import copy

from test_harness import AB, cond, doc, fs, mv, segment

from condition.gate_b import check_change, experiment_features

POP = [{"identifier": f"h{i:05d}", "traits": {"womens": i % 2 == 0, "email": f"u{i}@acme.com"}} for i in range(2000)]
EXP_META = {"experiment": {"id": 2, "in_experiment": False, "name": "x"}}


def by_code(report, code):
    return [f for f in report["findings"] if f["code"] == code]


def test_check_change__identical_5050_override__f1_rebucket_about_half_with_cause():
    # Given: a running MV feature; someone adds a segment override with the SAME 50/50 split
    before = doc([fs("f", 7, variants=mv(AB))])
    after = doc([fs("f", 7, variants=mv(AB))], segments=[
        segment(3, "womens", [cond("womens", "EQUAL", "true")], [fs("f", 8, variants=mv(AB, first_id=10), priority=0)])])
    # When
    r = check_change(before, after, POP, {"f"})
    # Then
    f1 = by_code(r, "F1")
    assert r["blocking"] and f1 and f1[0]["severity"] == "block"
    moved_in = sum(u["traits"]["womens"] for u in POP)
    assert 0.4 < f1[0]["count"] / moved_in < 0.6
    assert "environment default (seed 7)" in f1[0]["message"] and "segment 'womens' (seed 8)" in f1[0]["message"]
    assert f1[0]["count"] == r["per_feature"]["f"]["rebucketed"] == r["flips"]


def test_check_change__unkeyed_variants__f1_still_detected():
    # CLI-created variants have key=null: the engine reports variant=None for A and B alike
    before = doc([fs("f", 7, variants=mv(AB, keyed=False))])
    after = doc([fs("f", 7, variants=mv(AB, keyed=False))], segments=[
        segment(3, "w", [cond("womens", "EQUAL", "true")], [fs("f", 8, variants=mv(AB, 10, keyed=False), priority=0)])])
    r = check_change(before, after, POP, {"f"})
    assert by_code(r, "F1") and by_code(r, "F1")[0]["count"] > 300


def test_check_change__not_running__f1_is_warn_not_block():
    before = doc([fs("f", 7, variants=mv(AB))])
    after = doc([fs("f", 7, variants=mv(AB))], segments=[
        segment(3, "w", [cond("womens", "EQUAL", "true")], [fs("f", 8, variants=mv(AB, 10), priority=0)])])
    r = check_change(before, after, POP)
    assert by_code(r, "F1")[0]["severity"] == "warn" and not r["blocking"]


def test_check_change__weights_changed__flip_but_not_f1():
    before = doc([fs("f", 7, variants=mv(AB))])
    after = doc([fs("f", 7, variants=mv([("A", 90), ("B", 10)]))])
    r = check_change(before, after, POP, {"f"})
    assert not by_code(r, "F1")
    assert by_code(r, "FLIP")[0]["severity"] == "block"  # variant changes inside a running experiment


def test_check_change__experiment_create__f12_and_detected_from_metadata():
    # Given: what Core does on experiment create (verified live): default weights -> 0, new system
    # segment experiment-N-rollout (PERCENTAGE_SPLIT 100) with the weights and a NEW seed
    before = doc([fs("f", 1, variants=mv([("mens", 33.33), ("womens", 33.33)]))])
    after = doc([fs("f", 1, variants=mv([("mens", 0), ("womens", 0)]), metadata={"experiment": {"id": 1, "in_experiment": False, "name": "e"}})],
                segments=[{"id": 1, "name": "experiment-1-rollout", "rules": [{"type": "ALL", "rules": [], "conditions": [
                    {"operator": "PERCENTAGE_SPLIT", "property_": "$.identity.key", "value": "100.0"}]}],
                    "feature_states": [fs("f", 2, variants=mv([("mens", 33.33), ("womens", 33.33)], 3), priority=0,
                                          metadata={"experiment": {"id": 1, "in_experiment": True, "name": "e"}})]}])
    # When
    r = check_change(before, after, POP)
    # Then: ~2/3 re-bucketed into 3 arms, attributed to the experiment (F12), not to a user change
    f12 = by_code(r, "F12")
    assert f12 and 0.6 < f12[0]["count"] / len(POP) < 0.73
    assert not by_code(r, "F1")
    assert experiment_features(after) == {"f"}
    assert "seed 1" in f12[0]["message"] and "experiment-1-rollout' (seed 2)" in f12[0]["message"]


def test_check_change__user_override_on_experiment_feature__f1_not_f12():
    # Core stamps metadata.experiment (in_experiment=False) on every override of an experiment's
    # feature; only the rollout override has in_experiment=True (seen live).
    rollout = {"id": 1, "name": "experiment-2-rollout", "rules": [{"type": "ALL", "rules": [], "conditions": [
        {"operator": "PERCENTAGE_SPLIT", "property_": "$.identity.key", "value": "100.0"}]}],
        "feature_states": [fs("f", 28, variants=mv(AB, 3), priority=1, metadata={"experiment": {"id": 2, "in_experiment": True, "name": "x"}})]}
    before_rollout = copy.deepcopy(rollout)
    before_rollout["feature_states"][0]["feature_segment"]["priority"] = 0
    before = doc([fs("f", 27, variants=mv(AB), metadata=EXP_META)], segments=[before_rollout])
    after = doc([fs("f", 27, variants=mv(AB), metadata=EXP_META)], segments=[rollout, segment(
        9, "w", [cond("womens", "EQUAL", "true")], [fs("f", 29, variants=mv(AB, 20), priority=0, metadata=EXP_META)])])
    r = check_change(before, after, POP)
    assert "f" in r["running_experiment_features"] and r["blocking"]
    assert by_code(r, "F1") and not by_code(r, "F12")
    assert "experiment-2-rollout' (seed 28)" in by_code(r, "F1")[0]["message"]


def test_check_change__override_without_variants__f7_counts_served_identities():
    before = doc([fs("f", 7, variants=mv(AB))])
    after = doc([fs("f", 7, variants=mv(AB))], segments=[
        segment(3, "w", [cond("womens", "EQUAL", "true")], [fs("f", 8, value="control", priority=0)])])
    r = check_change(before, after, POP, {"f"})
    f7 = by_code(r, "F7")
    assert f7 and f7[0]["severity"] == "block" and f7[0]["count"] == 1000
    assert not by_code(r, "F1")  # these are split-stops, not re-buckets


def test_check_change__regex_unanchored__f2_counts_disagreeing_identities():
    d = doc([fs("f", 1)], segments=[segment(3, "acme", [cond("email", "REGEX", r"@acme\.com$")], [fs("f", 2, priority=0)])])
    r = check_change(d, d, POP)
    f2 = by_code(r, "F2")
    assert f2 and f2[0]["count"] == len(POP)
    anchored = doc([fs("f", 1)], segments=[segment(3, "acme", [cond("email", "REGEX", r".*@acme\.com$")])])
    assert not by_code(check_change(anchored, anchored, POP), "F2")


def test_check_change__regex_on_numeric_string_trait__uses_engine_coercion():
    pop = [{"identifier": "z", "traits": {"zip": "0012345"}}]
    d = doc([], segments=[segment(3, "z", [cond("zip", "REGEX", "123")])])
    # engine sees str(12345): re.match("123", "12345") True == re.search -> no disagreement
    assert not by_code(check_change(d, d, pop), "F2")


def test_check_change__cohort_condition__f10():
    d = doc([], segments=[segment(3, "c", [cond("flagsmith_cohort_vip", "EQUAL", "true")])])
    assert by_code(check_change(d, d, []), "F10")


def test_check_change__limits():
    long_value = doc([], segments=[segment(3, "l", [cond("e", "EQUAL", "x" * 1001)])])
    many = doc([], segments=[segment(3, "m", [cond(f"t{i}", "EQUAL", "1") for i in range(101)])])
    deep = doc([], segments=[{"id": 3, "name": "d", "feature_states": [], "rules": [
        {"type": "ALL", "conditions": [], "rules": [{"type": "ANY", "conditions": [], "rules": [
            {"type": "ALL", "conditions": [cond("a", "EQUAL", "1")], "rules": []}]}]}]}])
    for d in (long_value, many, deep):
        assert by_code(check_change(d, d, []), "LIMIT")


def test_check_change__no_change__clean():
    d = doc([fs("f", 7, variants=mv(AB))])
    r = check_change(d, d, POP, {"f"})
    assert r == {**r, "blocking": False, "flips": 0, "findings": []}


def test_check_change__value_flip_counted():
    before = doc([fs("f", 1, value="a")])
    after = doc([fs("f", 2, value="b", enabled=False)])
    r = check_change(before, after, POP[:10])
    assert r["flips"] == 10 and by_code(r, "FLIP")[0]["count"] == 10 and not r["blocking"]
