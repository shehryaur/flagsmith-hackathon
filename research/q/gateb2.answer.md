```python
# src/condition/lint.py
"""Static analysis of Flagsmith segment rules.

Offline by design: nothing here evaluates a flag, so it can only flag rules
whose *shape* stops them matching what they read like. Each check mirrors the
code it warns about, named in its comment:

- F3: ``flag_engine.context.mappers.map_any_value_to_context_value`` coerces
  numeric-looking strings to numbers.
- F4: ``segments.serializers.ConditionSerializer.to_internal_value`` stores
  ``str(value)``, and ``flag_engine.segments.evaluator._parse_in_values_str``
  parses it back.
- F5/F6/CONTAINS: ``flag_engine.segments.evaluator.MATCHERS_BY_OPERATOR``.
- MODULO: ``flag_engine.segments.evaluator._evaluate_modulo``.
- LIMIT: ``api/segments/serializers.py`` (depth, condition count) and
  ``app/settings/common.py`` (``SEGMENT_CONDITION_VALUE_LIMIT``).

The environment document (``api/util/mappers/sdk.py``) carries the same tree
under ``project.segments[].rules``, so the same lint applies to its segments.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, TypedDict

__all__ = (
    "MAX_CONDITIONS",
    "MAX_DEPTH",
    "MAX_VALUE_LENGTH",
    "Finding",
    "lint_rules",
)

MAX_DEPTH = 2
MAX_CONDITIONS = 100
MAX_VALUE_LENGTH = 1000

COMPARISON_OPERATORS = frozenset(
    {
        "EQUAL",
        "NOT_EQUAL",
        "GREATER_THAN",
        "GREATER_THAN_INCLUSIVE",
        "LESS_THAN",
        "LESS_THAN_INCLUSIVE",
    }
)

_NUMERIC = re.compile(r"-?\d+(?:\.\d+)?")
_SEMVER = re.compile(r"\d+\.\d+\.\d+")
_MODULO = re.compile(r"-?\d+(?:\.\d+)?\|-?\d+(?:\.\d+)?")

_TRAIT_TYPE_NAMES = {
    "str": "str",
    "string": "str",
    "unicode": "str",
    "int": "int",
    "integer": "int",
    "float": "float",
    "bool": "bool",
    "boolean": "bool",
}


class Finding(TypedDict):
    code: str
    severity: str  # "block" | "warn" | "info"
    message: str
    condition: dict[str, Any] | None
    fix: str


def lint_rules(
    segment_rules: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    trait_types: Mapping[str, Any] | None = None,
) -> list[Finding]:
    """Lint one segment's rule tree.

    :param segment_rules: the rules JSON posted to the segment API, i.e.
        ``[{"type": "ALL", "rules": [{"type": "ANY", "conditions": [...]}]}]``.
    :param trait_types: optional map of trait key to its type, given as
        Flagsmith's own names (``"int"``, ``"unicode"``, ``"bool"``,
        ``"float"``) or the matching Python types.
    :return: findings, empty when nothing is suspect.
    """
    nodes = (
        [segment_rules] if isinstance(segment_rules, Mapping) else list(segment_rules or ())
    )
    findings: list[Finding] = []

    depth = max(_node_depths(nodes), default=0)
    if depth > MAX_DEPTH:
        findings.append(
            _finding(
                "LIMIT",
                "block",
                f"Rules nest {depth} levels deep; Flagsmith accepts at most {MAX_DEPTH}.",
                None,
                "Flatten the tree: one top-level rule whose sub-rules hold the conditions.",
            )
        )

    conditions = list(_iter_conditions(nodes))
    if len(conditions) > MAX_CONDITIONS:
        findings.append(
            _finding(
                "LIMIT",
                "block",
                f"The tree holds {len(conditions)} conditions; Flagsmith accepts at most {MAX_CONDITIONS}.",
                None,
                "Move conditions into traits, or split the segment.",
            )
        )

    for condition in conditions:
        findings.extend(_lint_condition(condition, trait_types))

    return findings


def _lint_condition(
    condition: Mapping[str, Any],
    trait_types: Mapping[str, Any] | None,
) -> list[Finding]:
    findings: list[Finding] = []
    property_ = condition.get("property") or ""
    operator = condition.get("operator") or ""
    value = condition.get("value")
    text = "" if value is None else str(value)
    trait_type = _trait_type(trait_types, property_)

    if len(text) > MAX_VALUE_LENGTH:
        findings.append(
            _finding(
                "LIMIT",
                "block",
                f"Condition value is {len(text)} characters; Flagsmith stores at most {MAX_VALUE_LENGTH}.",
                condition,
                "Shorten the value, or split the rule across conditions.",
            )
        )

    if operator == "IN":
        if _looks_like_python_list(text):
            findings.append(
                _finding(
                    "F4",
                    "block",
                    "IN value is a Python list repr. The serializer stores it verbatim and the "
                    "engine parses it as comma-separated text, so it matches nobody.",
                    condition,
                    'Send JSON (["US","CA"]) or a comma-separated string ("US,CA").',
                )
            )
        if trait_type == "bool":
            findings.append(
                _finding(
                    "F5",
                    "block",
                    "IN never casts a boolean trait: the engine only stringifies integers, so a "
                    "bool is compared against the list's strings and never matches.",
                    condition,
                    'Use EQUAL with "true" / "false" instead.',
                )
            )

    if trait_type == "str" and operator in {"IN", "CONTAINS"}:
        values = _in_values(text) if operator == "IN" else [text]
        changed = [v for v in values if _coercion_changes(v)]
        if changed:
            findings.append(
                _finding(
                    "F3",
                    "warn",
                    "The engine coerces numeric-looking string trait values to numbers "
                    f"(map_any_value_to_context_value), so {changed[0]!r} is compared as "
                    f"{_coerced(changed[0])!r} and cannot match.",
                    condition,
                    "Compare against the coerced form, or store the trait as a non-numeric string.",
                )
            )

    if trait_type == "str" and operator == "REGEX" and text.startswith("^0"):
        findings.append(
            _finding(
                "F3",
                "warn",
                "The engine matches the regex against str() of the coerced value, which drops "
                "leading zeros: a ^0-anchored pattern never matches a numeric-looking trait.",
                condition,
                "Anchor on the numeric form, or store the trait as a non-numeric string.",
            )
        )

    if operator == "MODULO" and not _MODULO.fullmatch(text):
        findings.append(
            _finding(
                "MODULO",
                "block",
                f"Modulo value {text!r} is not '<divisor>|<remainder>'; _evaluate_modulo rejects it.",
                condition,
                "Write the divisor and remainder as '2|0'.",
            )
        )

    if operator in {"CONTAINS", "NOT_CONTAINS"} and trait_type in {"int", "float", "bool"}:
        findings.append(
            _finding(
                "CONTAINS",
                "block",
                f"{operator} needs a string trait; the engine's matcher raises TypeError for a "
                f"{trait_type} and returns False.",
                condition,
                "Cast the trait to a string, or use a numeric operator.",
            )
        )

    if (
        operator in COMPARISON_OPERATORS
        and trait_type in (None, "str")
        and _SEMVER.match(text)
        and not text.endswith(":semver")
    ):
        findings.append(
            _finding(
                "F6",
                "warn",
                f"{text!r} looks like a semantic version but has no ':semver' suffix, so the "
                f"engine compares it as a string, where {text!r} may sort below an older version.",
                condition,
                f"Append ':semver' ({text}:semver) to compare versions as versions.",
            )
        )

    return findings


def _finding(
    code: str,
    severity: str,
    message: str,
    condition: Mapping[str, Any] | None,
    fix: str,
) -> Finding:
    return Finding(
        code=code,
        severity=severity,
        message=message,
        condition=dict(condition) if condition is not None else None,
        fix=fix,
    )


def _node_depths(
    nodes: Iterable[Mapping[str, Any]], depth: int = 1
) -> Iterator[int]:
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        yield depth
        yield from _node_depths(node.get("rules") or (), depth + 1)


def _iter_conditions(
    nodes: Iterable[Mapping[str, Any]],
) -> Iterator[dict[str, Any]]:
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        for condition in node.get("conditions") or ():
            if isinstance(condition, Mapping):
                yield dict(condition)
        yield from _iter_conditions(node.get("rules") or ())


def _trait_type(trait_types: Mapping[str, Any] | None, property_: str) -> str | None:
    if not trait_types or not property_:
        return None
    raw = trait_types.get(property_)
    if raw is None:
        return None
    name = getattr(raw, "__name__", raw)  # a Python type names itself
    return _TRAIT_TYPE_NAMES.get(str(name).lower())


def _in_values(text: str) -> list[str]:
    """The elements an IN value compares against, as the engine reads them."""
    stripped = text.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            pass
        else:
            if isinstance(parsed, list):
                return [str(v) for v in parsed]
    return [v.strip() for v in stripped.split(",")]


def _looks_like_python_list(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith("[") and stripped.endswith("]") and "'" in stripped


def _coerced(value: str) -> str:
    return str(float(value)) if "." in value else str(int(value))


def _coercion_changes(value: str) -> bool:
    """Whether the engine's numeric coercion rewrites this literal before it is
    compared, as it does for "0012345" (-> 12345) or "1.50" (-> 1.5)."""
    return bool(_NUMERIC.fullmatch(value)) and _coerced(value) != value
```

```python
# tests/test_lint.py
import pytest

from condition.lint import lint_rules


def codes(findings):
    return {finding["code"] for finding in findings}


def condition(property_, operator, value):
    return {"property": property_, "operator": operator, "value": value}


def rule(*conditions, type_="ANY"):
    return [{"type": "ALL", "rules": [{"type": type_, "conditions": list(conditions)}]}]


def test_f3_numeric_looking_string_trait_in():
    findings = lint_rules(
        rule(condition("user_id", "IN", "0012345")), {"user_id": "str"}
    )
    assert "F3" in codes(findings)


def test_f3_regex_anchored_on_zero():
    findings = lint_rules(
        rule(condition("user_id", "REGEX", "^00")), {"user_id": "unicode"}
    )
    assert "F3" in codes(findings)


def test_f3_ignores_numeric_trait_and_plain_numbers():
    assert "F3" not in codes(
        lint_rules(rule(condition("age", "IN", "0018")), {"age": "int"})
    )
    assert "F3" not in codes(
        lint_rules(rule(condition("user_id", "IN", "12345")), {"user_id": "str"})
    )


def test_f4_python_list_repr():
    findings = lint_rules(
        rule(condition("country", "IN", "['US', 'CA']")), {"country": "str"}
    )
    assert "F4" in codes(findings)


def test_f4_json_array_is_clean():
    findings = lint_rules(
        rule(condition("country", "IN", '["US","CA"]')), {"country": "str"}
    )
    assert "F4" not in codes(findings)


def test_f5_bool_trait_with_in():
    findings = lint_rules(
        rule(condition("beta", "IN", "true,True")), {"beta": "bool"}
    )
    assert "F5" in codes(findings)


def test_f6_semver_without_suffix():
    findings = lint_rules(
        rule(condition("version", "GREATER_THAN", "3.2.0")), {"version": "str"}
    )
    assert "F6" in codes(findings)


def test_f6_semver_with_suffix_is_clean():
    assert lint_rules(
        rule(condition("version", "GREATER_THAN", "3.2.0:semver")), {"version": "str"}
    ) == []


def _engine_matches(version, rule_value):
    from flag_engine.engine import get_evaluation_result

    context = {
        "environment": {"key": "env", "name": "Env"},
        "identity": {"identifier": "u", "key": "u", "traits": {"version": version}},
        "segments": {
            "1": {
                "key": "1",
                "name": "s",
                "rules": [
                    {
                        "type": "ALL",
                        "conditions": [
                            {
                                "property": "version",
                                "operator": "GREATER_THAN",
                                "value": rule_value,
                            }
                        ],
                    }
                ],
            }
        },
    }
    return bool(get_evaluation_result(context)["segments"])


def test_f6_engine_really_compares_versions_as_strings():
    # 3.10.0 is newer than 3.2.0, but sorts before it as text.
    assert _engine_matches("3.10.0", "3.2.0") is False
    assert _engine_matches("3.10.0", "3.2.0:semver") is True


def test_modulo_malformed_value():
    assert "MODULO" in codes(
        lint_rules(rule(condition("user_id", "MODULO", "2-0")), {"user_id": "int"})
    )
    assert "MODULO" not in codes(
        lint_rules(rule(condition("user_id", "MODULO", "2|0")), {"user_id": "int"})
    )


def test_contains_on_non_string_trait():
    assert "CONTAINS" in codes(
        lint_rules(rule(condition("age", "CONTAINS", "1")), {"age": "int"})
    )
    assert "CONTAINS" not in codes(
        lint_rules(rule(condition("email", "CONTAINS", "@")), {"email": "str"})
    )


def test_limits_depth_conditions_and_value_length():
    deep = [
        {
            "type": "ALL",
            "rules": [
                {"type": "ANY", "rules": [{"type": "ALL", "conditions": []}]}
            ],
        }
    ]
    assert "LIMIT" in codes(lint_rules(deep))

    many = rule(*[condition(f"t{i}", "EQUAL", "1") for i in range(101)])
    assert "LIMIT" in codes(lint_rules(many))

    long_value = rule(condition("name", "EQUAL", "x" * 1001))
    assert "LIMIT" in codes(lint_rules(long_value))


def test_clean_rules_report_nothing():
    rules = rule(
        condition("country", "IN", "US,CA"),
        condition("age", "GREATER_THAN", "18"),
    )
    assert lint_rules(rules, {"country": "str", "age": "int"}) == []
```

Summary:

- `lint.py` is purely static: it walks a segment rule tree and reports traps, never evaluating a flag.
- F3 flags numeric literals that the engine's coercion rewrites (`"0012345"` → `12345`) on string traits, plus `^0`-anchored regexes.
- F4 catches Python list reprs in `IN`, F5 catches `IN` on bool traits, F6 catches semver-looking comparison values without `:semver`.
- `MODULO` and `CONTAINS` checks mirror `_evaluate_modulo` and the `MATCHERS_BY_OPERATOR` matchers.
- `LIMIT` covers nesting depth, total condition count and value length; project-wide caps are out of a single rule tree's reach.
- Tests are hand-built rule trees, plus one that runs the real `flag_engine` to prove the F6 string-comparison claim.

Unsure about:

- The shape of `trait_types: Mapping[str, Any]` isn't pinned in INTERFACES.md; I accept Flagsmith's type names or Python types.
- F3 is a heuristic: it only fires where coercion provably rewrites the literal, since a plain `"12345"` still matches after coercion.
- Severity reuses gate_b's `"block" | "warn" | "info"` vocabulary, though lint findings are advisory.
- F1/F2/F7/F10 are runtime checks in `gate_b`, so they are out of scope here (the requested F1 ~50% test belongs there).