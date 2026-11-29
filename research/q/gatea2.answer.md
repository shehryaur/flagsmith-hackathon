`src/condition/compile.py`
```python
"""Compile Condition policies into Flagsmith segment specifications.

The emitted JSON is the shape accepted by
``flagsmith/api/segments/serializers.py``:

- ``SegmentSerializer`` declares ``rules = SegmentRuleSerializer(many=True,
  required=True, allow_empty=False)``.
- ``SegmentRuleSerializer.Meta.fields`` is
  ``["id", "type", "rules", "conditions", "delete"]`` and
  ``_NestedSegmentRuleSerializer`` recurses over the same fields.
- ``ConditionSerializer.Meta.fields`` is
  ``["id", "operator", "property", "value", "description", "delete"]``.
- ``ConditionSerializer.to_internal_value`` casts ``value`` with ``str(...)``,
  so booleans are normalised here to lowercase and ``IN`` arrays to JSON
  strings before they reach the API.
- The CLI's ``segment.go`` wraps one rule in the API's ``rules`` array
  (``rulesForWrite``), JSON-encodes ``IN`` arrays (``encodeInValues``), and
  enforces the two-level nesting cap (``checkRuleDepth``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

MAX_CONDITIONS = 100
MAX_DEPTH = 2
MAX_VALUE_LENGTH = 1000
MAX_SEGMENT_NAME_LENGTH = 2000

# Mirrors flagsmith/api/segments/models.py::Condition.CONDITION_TYPES.
OPERATORS = frozenset(
    {
        "EQUAL",
        "GREATER_THAN",
        "LESS_THAN",
        "CONTAINS",
        "GREATER_THAN_INCLUSIVE",
        "LESS_THAN_INCLUSIVE",
        "NOT_CONTAINS",
        "NOT_EQUAL",
        "REGEX",
        "PERCENTAGE_SPLIT",
        "MODULO",
        "IS_SET",
        "IS_NOT_SET",
        "IN",
    }
)


class FlagsmithCondition(TypedDict):
    property: str
    operator: str
    value: str


class FlagsmithRule(TypedDict, total=False):
    type: str
    rules: list["FlagsmithRule"]
    conditions: list[FlagsmithCondition]


class SegmentOverride(TypedDict):
    feature: str
    value: str
    enabled: bool
    priority: int


class SegmentSpec(TypedDict):
    segment_name: str
    rules: list[FlagsmithRule]
    override: SegmentOverride


def compile_policy(policy: Mapping[str, Any], feature: str) -> list[SegmentSpec]:
    """Compile every rule of ``policy`` into one Flagsmith segment spec.

    Each rule becomes one segment whose override serves that rule's variant.
    Rule order is preserved as override priority.
    """
    feature_name = feature if isinstance(feature, str) else str(feature)
    policy_name = str(policy.get("name") or "policy")
    rules = policy.get("rules") or []
    if not _is_sequence(rules):
        raise ValueError("policy rules must be a list")

    specs: list[SegmentSpec] = []
    used_segment_names: set[str] = set()

    for priority, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            raise ValueError(f"rule at priority {priority} must be an object")

        rule_name = str(rule.get("name") or f"rule-{priority}")
        alternatives = _normalise_any_of(rule.get("any_of"), rule_name)

        condition_count = sum(len(alt) for alt in alternatives)
        if condition_count > MAX_CONDITIONS:
            raise ValueError(
                f"rule {rule_name!r} has {condition_count} conditions; "
                f"Flagsmith allows at most {MAX_CONDITIONS} per segment"
            )

        compiled_rules = _compile_rule(rule_name, alternatives)
        for compiled_rule in compiled_rules:
            if _rule_depth(compiled_rule) > MAX_DEPTH:
                raise ValueError(
                    f"rule {rule_name!r} compiles deeper than {MAX_DEPTH} levels"
                )
            if _count_conditions(compiled_rule) > MAX_CONDITIONS:
                raise ValueError(
                    f"rule {rule_name!r} compiles more than {MAX_CONDITIONS} conditions"
                )

        variant = rule.get("variant")
        if variant is None:
            raise ValueError(f"rule {rule_name!r} has no variant")

        specs.append(
            SegmentSpec(
                segment_name=_segment_name(
                    policy_name, rule_name, priority, used_segment_names
                ),
                rules=compiled_rules,
                override=SegmentOverride(
                    feature=feature_name,
                    value=str(variant),
                    enabled=True,
                    priority=priority,
                ),
            )
        )

    return specs


def _normalise_any_of(value: object, rule_name: str) -> list[list[Mapping[str, Any]]]:
    if not _is_sequence(value):
        raise ValueError(f"rule {rule_name!r} any_of must be a list")

    alternatives: list[list[Mapping[str, Any]]] = []
    for alt_index, alternative in enumerate(value):
        if isinstance(alternative, Mapping):
            alternatives.append([alternative])
            continue
        if not _is_sequence(alternative):
            raise ValueError(
                f"rule {rule_name!r} any_of[{alt_index}] must be a condition "
                "or a list of conditions"
            )
        conditions: list[Mapping[str, Any]] = []
        for condition in alternative:
            if not isinstance(condition, Mapping):
                raise ValueError(
                    f"rule {rule_name!r} any_of[{alt_index}] contains a non-object "
                    "condition"
                )
            conditions.append(condition)
        alternatives.append(conditions)

    if not alternatives:
        raise ValueError(f"rule {rule_name!r} has no any_of alternatives")
    return alternatives


def _compile_rule(
    rule_name: str, alternatives: Sequence[Sequence[Mapping[str, Any]]]
) -> list[FlagsmithRule]:
    nested_rules: list[FlagsmithRule] = []
    for alt_index, alternative in enumerate(alternatives):
        conditions = [
            _compile_condition(condition, rule_name, alt_index, condition_index)
            for condition_index, condition in enumerate(alternative)
        ]
        nested_rules.append(FlagsmithRule(type="ALL", conditions=conditions))
    return [FlagsmithRule(type="ANY", rules=nested_rules)]


def _compile_condition(
    condition: Mapping[str, Any],
    rule_name: str,
    alt_index: int,
    condition_index: int,
) -> FlagsmithCondition:
    operator = condition.get("operator")
    if not isinstance(operator, str) or operator not in OPERATORS:
        raise ValueError(
            f"rule {rule_name!r} any_of[{alt_index}][{condition_index}] has "
            f"unsupported operator {operator!r}"
        )

    property_value = condition.get("property")
    value = _wire_value(condition.get("value"), operator=operator)
    if len(value) > MAX_VALUE_LENGTH:
        raise ValueError(
            f"rule {rule_name!r} any_of[{alt_index}][{condition_index}] value is "
            f"{len(value)} characters; Flagsmith allows at most {MAX_VALUE_LENGTH}"
        )

    return FlagsmithCondition(
        property="" if property_value is None else str(property_value),
        operator=operator,
        value=value,
    )


def _wire_value(value: object, *, operator: str) -> str:
    """Normalise to the string Flagsmith stores.

    ``ConditionSerializer.to_internal_value`` would otherwise turn a boolean
    into ``"True"``/``"False"`` and an ``IN`` list into a Python repr.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if operator == "IN" and isinstance(value, (list, tuple, set, frozenset)):
        items = (
            sorted(value, key=str)
            if isinstance(value, (set, frozenset))
            else list(value)
        )
        return json.dumps(items, separators=(",", ":"), default=str)
    return str(value)


def _segment_name(
    policy_name: str,
    rule_name: str,
    priority: int,
    used: set[str],
) -> str:
    base = f"condition: {policy_name}: {rule_name or f'rule-{priority}'}"
    candidate = base[:MAX_SEGMENT_NAME_LENGTH]
    suffix = 2
    while candidate in used:
        suffix_text = f" #{suffix}"
        candidate = (
            base[: MAX_SEGMENT_NAME_LENGTH - len(suffix_text)] + suffix_text
        )
        suffix += 1
    used.add(candidate)
    return candidate


def _is_sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    )


def _rule_depth(rule: Mapping[str, Any]) -> int:
    children = rule.get("rules") or []
    return 1 + max(
        (_rule_depth(child) for child in children if isinstance(child, Mapping)),
        default=0,
    )


def _count_conditions(rule: Mapping[str, Any]) -> int:
    conditions = rule.get("conditions") or []
    rules = rule.get("rules") or []
    return len(conditions) + sum(
        _count_conditions(child) for child in rules if isinstance(child, Mapping)
    )
```

`src/condition/report.py`
```python
"""Render Condition report-card rows as a Rich table or JSON."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

VERDICT_STYLES = {
    "PASS": "bold green",
    "REFUSED": "bold red",
    "BLOCKED": "bold red",
    "NOT_ENOUGH_DATA": "bold yellow",
}


def build_report_table(rows: Sequence[Mapping[str, Any]]) -> Table:
    table = Table(
        title="Condition report",
        box=box.SIMPLE_HEAVY,
        header_style="bold",
        show_lines=True,
    )
    table.add_column("Candidate", style="bold", overflow="fold")
    table.add_column("Source", style="cyan", no_wrap=True)
    table.add_column("Held-out gain (95% CI)", justify="right", overflow="fold")
    table.add_column("Data enough?", justify="center", overflow="fold")
    table.add_column("Flagsmith safety", overflow="fold")
    table.add_column("Verdict", overflow="fold")

    for row in rows:
        gate_a = _mapping(row.get("gate_a"))
        verdict = str(row.get("verdict") or "REFUSED")
        reason = str(row.get("reason") or "")

        verdict_text = Text(verdict, style=VERDICT_STYLES.get(verdict, ""))
        if reason:
            verdict_text.append(f"\n{reason}", style="dim")

        table.add_row(
            str(row.get("candidate") or "-"),
            str(row.get("source") or "-"),
            _format_gain(gate_a),
            _format_power(gate_a),
            _format_safety(row.get("gate_b")),
            verdict_text,
        )

    return table


def report_json(rows: Sequence[Mapping[str, Any]], *, indent: int = 2) -> str:
    return json.dumps(list(rows), indent=indent, default=str, ensure_ascii=False)


def render_report(
    rows: Sequence[Mapping[str, Any]],
    *,
    json_output: bool = False,
    console: Console | None = None,
) -> None:
    console = console or Console()
    if json_output:
        console.print(report_json(rows), markup=False, highlight=False)
    else:
        console.print(build_report_table(rows))


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _format_gain(gate_a: Mapping[str, Any]) -> str:
    value = gate_a.get("value")
    if value is None:
        return "-"

    rendered = _format_number(value, signed=True)
    ci = gate_a.get("ci")
    low = high = None
    if isinstance(ci, Mapping):
        low = ci.get("low", ci.get("lower"))
        high = ci.get("high", ci.get("upper"))
    elif (
        isinstance(ci, Sequence)
        and not isinstance(ci, (str, bytes, bytearray))
        and len(ci) >= 2
    ):
        low, high = ci[0], ci[1]

    if low is not None and high is not None:
        rendered += (
            f" (95% CI {_format_number(low, signed=True)} to "
            f"{_format_number(high, signed=True)})"
        )
    return rendered


def _format_power(gate_a: Mapping[str, Any]) -> str:
    power = _mapping(gate_a.get("power"))
    if not power:
        return "-"

    enough = power.get("enough")
    if enough is True:
        return "yes"
    if enough is not False:
        return "-"

    details: list[str] = []
    if (required := power.get("n_required")) is not None:
        details.append(f"needs n={required}")
    wait = power.get("wait_days", power.get("days"))
    if wait is not None:
        details.append(f"≈{_format_number(wait)} days")
    if reason := power.get("reason"):
        details.append(str(reason))
    return "no" + (f" ({'; '.join(details)})" if details else "")


def _format_safety(gate_b: object) -> str:
    if gate_b is None:
        return "-"
    report = _mapping(gate_b)
    findings = report.get("findings") or []
    codes = sorted(
        {
            str(finding.get("code"))
            for finding in findings
            if isinstance(finding, Mapping) and finding.get("code")
        }
    )
    blocking = bool(report.get("blocking"))
    flips = report.get("flips")

    parts = ["block" if blocking else ("warn" if findings else "clean")]
    if codes:
        shown = ", ".join(codes[:3])
        parts.append(shown + ("…" if len(codes) > 3 else ""))
    if flips:
        parts.append(f"{flips} flips")
    return " · ".join(parts)


def _format_number(value: Any, *, signed: bool = False) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        if isinstance(value, float):
            text = f"{value:.4f}".rstrip("0").rstrip(".")
        else:
            text = str(value)
        if signed and value > 0 and not text.startswith("+"):
            text = "+" + text
        return text
    return str(value)
```

`tests/test_compile.py`
```python
from __future__ import annotations

import random
from typing import Any

import pytest
from flag_engine.context.types import EvaluationContext
from flag_engine.engine import get_evaluation_result
from flag_engine.segments.evaluator import context_matches_condition

from condition.compile import compile_policy

FEATURE = "checkout"

POLICY: dict[str, Any] = {
    "name": "checkout-experiment",
    "rules": [
        {
            "name": "north-america-adults",
            "any_of": [
                [
                    {"property": "country", "operator": "IN", "value": ["US", "CA"]},
                    {"property": "age", "operator": "GREATER_THAN", "value": 18},
                ],
                [{"property": "beta", "operator": "EQUAL", "value": True}],
            ],
            "variant": "treatment",
        },
        {
            "name": "pro-plan",
            "any_of": [[{"property": "plan", "operator": "EQUAL", "value": "pro"}]],
            "variant": "pro",
        },
    ],
    "default": "control",
}


def _max_depth(rule: dict[str, Any]) -> int:
    children = rule.get("rules") or []
    return 1 + max((_max_depth(child) for child in children), default=0)


def _iter_conditions(rule: dict[str, Any]):
    yield from rule.get("conditions") or []
    for child in rule.get("rules") or []:
        yield from _iter_conditions(child)


def _condition_count(rule: dict[str, Any]) -> int:
    return sum(1 for _ in _iter_conditions(rule))


def test_compile_policy__two_rules__emits_serializer_shape() -> None:
    # When
    specs = compile_policy(POLICY, FEATURE)

    # Then
    assert len(specs) == 2
    assert specs[0]["override"] == {
        "feature": FEATURE,
        "value": "treatment",
        "enabled": True,
        "priority": 0,
    }
    assert specs[1]["override"]["priority"] == 1

    top = specs[0]["rules"][0]
    assert top["type"] == "ANY"
    assert "conditions" not in top
    assert [nested["type"] for nested in top["rules"]] == ["ALL", "ALL"]

    first_condition = top["rules"][0]["conditions"][0]
    assert set(first_condition) == {"property", "operator", "value"}
    assert first_condition == {
        "property": "country",
        "operator": "IN",
        "value": '["US","CA"]',
    }
    assert top["rules"][1]["conditions"][0]["value"] == "true"


def test_compile_policy__respects_flagsmith_limits() -> None:
    # When
    specs = compile_policy(POLICY, FEATURE)

    # Then
    for spec in specs:
        for rule in spec["rules"]:
            assert _max_depth(rule) <= 2
            assert _condition_count(rule) <= 100
            for condition in _iter_conditions(rule):
                assert isinstance(condition["value"], str)
                assert len(condition["value"]) <= 1000


def test_compile_policy__boolean_condition_values_are_lowercase() -> None:
    # Given
    policy = {
        "name": "boolean",
        "rules": [
            {
                "name": "false-rule",
                "any_of": [
                    [{"property": "beta", "operator": "EQUAL", "value": False}]
                ],
                "variant": "v",
            }
        ],
    }

    # When
    condition = compile_policy(policy, "flag")[0]["rules"][0]["rules"][0][
        "conditions"
    ][0]

    # Then
    assert condition["value"] == "false"


def test_compile_policy__too_many_conditions__raises() -> None:
    # Given
    many = [
        {"property": f"trait_{i}", "operator": "IS_SET", "value": ""}
        for i in range(101)
    ]
    policy = {
        "name": "too-big",
        "rules": [{"name": "big", "any_of": [many], "variant": "v"}],
    }

    # When / Then
    with pytest.raises(ValueError, match="100"):
        compile_policy(policy, "flag")


def _condition_matches(traits: dict[str, Any], condition: dict[str, Any]) -> bool:
    context: EvaluationContext = {
        "environment": {"key": "env", "name": "Test"},
        "identity": {"identifier": "user", "key": "user", "traits": traits},
    }
    return context_matches_condition(context, condition, "test-segment")


def _policy_variant(policy: dict[str, Any], traits: dict[str, Any]) -> str:
    for rule in policy["rules"]:
        if any(
            all(_condition_matches(traits, condition) for condition in alternative)
            for alternative in rule["any_of"]
        ):
            return str(rule["variant"])
    return str(policy["default"])


def _engine_context(
    specs: list[dict[str, Any]],
    traits: dict[str, Any],
    default: str,
) -> EvaluationContext:
    segments = {}
    for priority, spec in enumerate(specs):
        variant = spec["override"]["value"]
        segments[str(priority)] = {
            "key": str(priority),
            "name": spec["segment_name"],
            "rules": spec["rules"],
            "overrides": [
                {
                    "key": str(priority),
                    "name": "flag",
                    "enabled": True,
                    "value": variant,
                    "variants": [
                        {
                            "key": variant,
                            "value": variant,
                            "weight": 100.0,
                            "priority": 0,
                        }
                    ],
                    "priority": priority,
                }
            ],
        }

    return {
        "environment": {"key": "env", "name": "Test"},
        "identity": {"identifier": "user", "key": "user", "traits": traits},
        "features": {
            "flag": {
                "key": "env",
                "name": "flag",
                "enabled": True,
                "value": default,
                "variants": [],
            }
        },
        "segments": segments,
    }


def test_compiled_segments_assign_the_same_variants_as_the_policy() -> None:
    # Given
    specs = compile_policy(POLICY, FEATURE)
    rng = random.Random(20261128)

    def synthetic_traits() -> dict[str, Any]:
        return {
            "country": rng.choice(["US", "CA", "GB", "DE"]),
            "age": rng.randint(10, 70),
            "plan": rng.choice(["free", "pro", "enterprise"]),
            "beta": rng.choice([True, False]),
            "score": round(rng.uniform(0, 1), 3),
        }

    # When
    mismatches = []
    for _ in range(200):
        traits = synthetic_traits()
        expected = _policy_variant(POLICY, traits)
        result = get_evaluation_result(_engine_context(specs, traits, POLICY["default"]))
        actual = result["flags"]["flag"]["value"]
        if actual != expected:
            mismatches.append((traits, expected, actual))

    # Then
    assert mismatches == []
```