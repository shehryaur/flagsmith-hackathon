"""condition.lint: every trap is checked against the real flag_engine first, then against lint."""

from __future__ import annotations

import pytest
from flag_engine.engine import get_evaluation_result

from condition.lint import lint_document, lint_rules


def codes(findings):
    return {f["code"] for f in findings}


def c(prop, op, value):
    return {"property": prop, "operator": op, "value": value}


def rule(*conds):
    """CLI single-object form."""
    return {"type": "ALL", "rules": [{"type": "ANY", "conditions": list(conds)}]}


def engine_matches(trait_value, op, value) -> bool:
    ctx = {"environment": {"key": "e", "name": "e"},
           "identity": {"identifier": "u", "key": "u", "traits": {"t": trait_value}},
           "segments": {"1": {"key": "1", "name": "s", "rules": [{"type": "ALL", "conditions": [c("t", op, value)]}]}}}
    return bool(get_evaluation_result(ctx)["segments"])


# (trait value, trait type, operator, condition value, expected lint code, engine result that proves the trap)
TRAPS = [
    ("0012345", "str", "IN", "0012345", "F3", False),
    ("0012345", "str", "REGEX", "^00", "F3", False),
    ("0012345", "str", "CONTAINS", "123", "F3", False),
    ("1.50", "str", "IN", "1.50", "F3", False),
    ("CA", "str", "IN", "['US', 'CA']", "F4", False),
    ("CA", "str", "IN", "US, CA", "IN_WHITESPACE", False),
    (True, "bool", "IN", "true,True", "F5", False),
    (1.5, "float", "IN", "1.5", "F5", False),
    (True, "bool", "EQUAL", "FALSE", "BOOL_EQUAL", True),  # "FALSE" means True
    ("3.10.0", "str", "GREATER_THAN", "3.2.0", "F6", False),
    (10, "int", "MODULO", "2", "MODULO", False),
    (5, "int", "CONTAINS", "5", "CONTAINS", False),
    (5, "int", "NOT_CONTAINS", "9", "CONTAINS", False),  # NOT_CONTAINS is False too, not True
]


@pytest.mark.parametrize(("tv", "tt", "op", "value", "code", "engine"), TRAPS)
def test_lint__engine_confirmed_trap__reported_with_fix(tv, tt, op, value, code, engine):
    # Given: the engine really behaves this way
    assert engine_matches(tv, op, value) is engine
    # When
    findings = [f for f in lint_rules(rule(c("t", op, value)), {"t": tt}) if f["code"] == code]
    # Then
    assert findings and findings[0]["fix"] and findings[0]["severity"] in ("block", "warn")


@pytest.mark.parametrize(("tv", "tt", "op", "value"), [
    ("0012345", "str", "EQUAL", "0012345"),  # EQUAL casts the condition to int: still matches
    ("CA", "str", "IN", "US,CA"),
    ("CA", "str", "IN", '["US","CA"]'),
    (2, "int", "IN", "1,2"),
    (False, "bool", "EQUAL", "false"),
    ("3.10.0", "str", "GREATER_THAN", "3.2.0:semver"),
    (10, "int", "MODULO", "2|0"),
    ("hello", "str", "CONTAINS", "ell"),
    ("abc", "str", "REGEX", "^a"),
])
def test_lint__working_condition__clean(tv, tt, op, value):
    assert engine_matches(tv, op, value) is True
    assert lint_rules(rule(c("t", op, value)), {"t": tt}) == []


def test_lint__json_list_value__f4_warn_with_csv_fix():
    f = [x for x in lint_rules(rule(c("country", "IN", ["US", "CA"])), {"country": "str"}) if x["code"] == "F4"]
    assert f and f[0]["severity"] == "warn" and '"US,CA"' in f[0]["fix"]


def test_lint__unanchored_regex__f2():
    assert "F2" in codes(lint_rules(rule(c("email", "REGEX", r"@acme\.com$")), {"email": "str"}))
    assert "F2" not in codes(lint_rules(rule(c("email", "REGEX", r".*@acme\.com$")), {"email": "str"}))


def test_lint__cohort_trait__f10():
    assert "F10" in codes(lint_rules(rule(c("flagsmith_cohort_12", "EQUAL", "true"))))


def test_lint__limits():
    deep = {"type": "ALL", "rules": [{"type": "ANY", "rules": [{"type": "ALL", "conditions": [c("a", "EQUAL", "1")]}]}]}
    assert "LIMIT" in codes(lint_rules(deep))
    assert "LIMIT" in codes(lint_rules(rule(*[c(f"t{i}", "EQUAL", "1") for i in range(101)])))
    assert "LIMIT" not in codes(lint_rules(rule(*[c(f"t{i}", "EQUAL", "1") for i in range(100)])))
    assert "LIMIT" in codes(lint_rules(rule(c("n", "EQUAL", "x" * 1001))))


def test_lint__list_form_and_property_underscore_key():
    rules = [{"type": "ALL", "rules": [{"type": "ANY", "conditions": [{"property_": "b", "operator": "IN", "value": "true"}]}]}]
    assert "F5" in codes(lint_rules(rules, {"b": "bool"}))


def test_lint__flagsmith_type_names_accepted():
    assert "F5" in codes(lint_rules(rule(c("b", "IN", "true")), {"b": "boolean"}))
    assert "F3" in codes(lint_rules(rule(c("z", "IN", "007")), {"z": "unicode"}))
    assert "F5" in codes(lint_rules(rule(c("b", "IN", "true")), {"b": bool}))


def test_lint_document__per_segment():
    d = {"project": {"segments": [
        {"name": "ok", "rules": [rule(c("x", "EQUAL", "1"))]},
        {"name": "bad", "rules": [rule(c("v", "LESS_THAN", "3.2.0"))]}]}}
    assert set(lint_document(d)) == {"bad"}
