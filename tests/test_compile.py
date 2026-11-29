"""compile.py: Flagsmith wire shape + limits, and the engine-certified claim:
evaluating the compiled segments through Flagsmith's engine (official SDK mappers +
flag_engine, via condition.harness) assigns the policy's variant to all 64,000 Hillstrom records."""

from __future__ import annotations

import json

import pytest

from condition import candidates as cand
from condition.compile import (
    CompileError,
    certify_policy,
    cli_rules_file,
    compile_plan,
    compile_policy,
    count_conditions,
    depth,
    to_environment_document,
)
from condition.data import load_csv
from condition.harness import Evaluator
from condition.prereg import CONTEXTS

FEATURE = "email_campaign"
VALUES = {"control": "none"}  # the flag's value for the control variant (replay/bootstrap)
W = {"property": "womens", "operator": "EQUAL", "value": "true"}
POLICY = {"name": "womens buyers -> womens, else mens", "source": "human", "default": "mens",
          "rules": [{"name": "womens == true", "any_of": [[W]], "variant": "womens"}]}

# Fields the Admin API serializers accept (api/segments/serializers.py)
RULE_FIELDS = {"id", "type", "rules", "conditions", "delete"}
NESTED_RULE_FIELDS = {"id", "type", "conditions", "delete"}
CONDITION_FIELDS = {"id", "operator", "property", "value", "description", "delete"}


@pytest.fixture(scope="module")
def units():
    return load_csv()


def test_wire_shape_matches_serializer():
    pol = {"name": "p", "default": "mens", "rules": [
        {"name": "a", "variant": "womens", "any_of": [[W, {"property": "recency", "operator": "LESS_THAN", "value": "4"}],
                                                    [{"property": "channel", "operator": "EQUAL", "value": "Web"}]]},
        {"name": "b", "variant": "control", "any_of": [[{"property": "mens", "operator": "EQUAL", "value": "false"}]]}]}
    specs = compile_policy(pol, FEATURE)
    assert [s["override"] for s in specs] == [
        {"feature": FEATURE, "value": "womens", "enabled": True, "priority": 0},
        {"feature": FEATURE, "value": "control", "enabled": True, "priority": 1}]
    top = specs[0]["rules"]
    assert isinstance(top, list) and len(top) == 1
    assert set(top[0]) <= RULE_FIELDS and top[0]["type"] == "ANY"
    for sub in top[0]["rules"]:
        assert set(sub) <= NESTED_RULE_FIELDS and sub["type"] == "ALL"
        for c in sub["conditions"]:
            assert set(c) <= CONDITION_FIELDS and isinstance(c["value"], str)
    assert depth(top) == 2 and count_conditions(top) == 3
    json.dumps(specs)  # plain JSON


def test_cli_rules_file_is_one_rule_within_cli_depth():
    spec = compile_policy(POLICY, FEATURE)[0]
    f = cli_rules_file(spec)
    assert isinstance(f, dict) and f["type"] == "ANY"
    # flagsmith-cli segment.go checkRuleDepth: sub-rules may not have sub-rules
    assert all(not sub.get("rules") for sub in f["rules"])


def test_bools_use_equal_true_false_never_in():
    spec = compile_policy({"name": "b", "default": "x", "rules": [
        {"name": "r", "variant": "y", "any_of": [[{"property": "newbie", "operator": "EQUAL", "value": False}]]}]}, "f")
    assert spec[0]["rules"][0]["rules"][0]["conditions"][0]["value"] == "false"
    with pytest.raises(CompileError, match="IN"):
        compile_policy({"name": "b", "default": "x", "rules": [
            {"name": "r", "variant": "y", "any_of": [[{"property": "newbie", "operator": "IN", "value": "true"}]]}]},
            "f", trait_types={"newbie": bool})
    with pytest.raises(CompileError, match="true"):
        compile_policy({"name": "b", "default": "x", "rules": [
            {"name": "r", "variant": "y", "any_of": [[{"property": "newbie", "operator": "EQUAL", "value": "True"}]]}]},
            "f", trait_types={"newbie": bool})


def test_limits():
    many = [[{"property": f"t{i}", "operator": "EQUAL", "value": "1"}] for i in range(101)]
    with pytest.raises(CompileError, match="100"):
        compile_policy({"name": "big", "default": "x", "rules": [{"name": "r", "variant": "y", "any_of": many}]}, "f")
    with pytest.raises(CompileError, match="1000"):
        compile_policy({"name": "v", "default": "x", "rules": [
            {"name": "r", "variant": "y", "any_of": [[{"property": "p", "operator": "EQUAL", "value": "a" * 1001}]]}]}, "f")
    with pytest.raises(CompileError):
        compile_policy({"name": "v", "default": "x", "rules": [
            {"name": "r", "variant": "y", "any_of": [[{"property": "p", "operator": "EQUAL", "value": 3}]]}]}, "f")
    exactly = [[{"property": f"t{i}", "operator": "EQUAL", "value": "1"}] for i in range(100)]
    assert count_conditions(compile_policy({"name": "ok", "default": "x", "rules": [
        {"name": "r", "variant": "y", "any_of": exactly}]}, "f")[0]["rules"]) == 100


def test_plan_reports_default_change():
    plan = compile_plan(POLICY, FEATURE, current_default="none", variant_values=VALUES)
    assert plan["environment_default"] == "mens" and plan["default_change_needed"]


def test_document_goes_through_official_mappers():
    specs = compile_policy(POLICY, FEATURE, variant_values=VALUES)
    ev = Evaluator(to_environment_document(specs, FEATURE, "mens"))
    r = ev.evaluate("h1", {"womens": True})
    assert r["flags"][FEATURE]["value"] == "womens" and r["segments"] == [specs[0]["segment_name"]]
    assert ev.evaluate("h2", {"womens": False})["flags"][FEATURE]["value"] == "mens"


def _all_candidate_policies(units):
    train = units[1::2]
    out = []
    for ctx in ("global", "womens_campaign"):
        out += cand.generate_candidates(train, CONTEXTS[ctx])
    return out


def test_engine_certified_on_all_64000_hillstrom_records(units):
    """Every candidate either context can produce (incl. the 68+-segment fine-cell tree and
    float/int threshold rules) + the PLAN §2.1 policies: 100% agreement on all records."""
    assert len(units) == 64000
    pols = [POLICY] + [p for p in _all_candidate_policies(units) if p["rules"]]
    assert any(p["name"].startswith("fine-cell") for p in pols)
    for p in pols:
        cert = certify_policy(p, units, FEATURE, VALUES)
        assert cert["agree"] == 64000, (p["name"], cert["mismatch_examples"])


def test_engine_matches_plain_truth_on_hillstrom(units):
    """Independent of condition's own matcher: the plain reading of the PLAN §2.1 policy."""
    specs = compile_policy(POLICY, FEATURE, variant_values=VALUES)
    ev = Evaluator(to_environment_document(specs, FEATURE, "mens"))
    bad = [u["identifier"] for u in units
           if ev.evaluate(u["identifier"], u["traits"])["flags"][FEATURE]["value"]
           != ("womens" if u["traits"]["womens"] else "mens")]
    assert bad == []
