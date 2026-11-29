"""Compile a Policy into Flagsmith segment specs (docs/INTERFACES.md, PLAN §3.2 stage 5).

One segment per policy Rule, one override per segment, priority = rule order (0 = first match).

Wire shape, verified against the vendored sources:

* Admin API ``SegmentSerializer`` (``api/segments/serializers.py``): ``rules`` is a non-empty
  list of ``SegmentRuleSerializer`` = ``{"type", "rules": [nested], "conditions": [...]}``;
  nested rules (``_NestedSegmentRuleSerializer``) take only ``type`` + ``conditions``;
  ``_validate_rules_depth`` rejects more than ``SEGMENT_RULES_MAX_DEPTH = 2`` levels;
  ``_validate_rules_condition_count`` caps conditions (``SEGMENT_RULES_CONDITIONS_LIMIT``, 100);
  ``Condition.value`` is a CharField of ``SEGMENT_CONDITION_VALUE_LIMIT`` (1000) and
  ``ConditionSerializer.to_internal_value`` stores ``str(value)`` (so ``True`` would become
  ``"True"`` and a list a Python repr - we only ever emit strings).
* CLI ``flagsmith segment create NAME --rules @file`` (``flagsmith-cli/internal/cmd/segment.go``
  ``rulesForWrite``): the file holds a **single** SegmentRule object which the CLI wraps in the
  API's list; ``checkRuleDepth`` refuses sub-rules of sub-rules. ``cli_rules_file(spec)`` returns
  exactly that object (``spec["rules"][0]``).

Compiled tree per Rule (DNF): ``[{"type": "ANY", "rules": [{"type": "ALL", "conditions": [...]}, ...]}]``
(depth 2). Booleans must be ``EQUAL "true"/"false"`` (the engine casts "true"/"false" for EQUAL on a
bool trait but never for IN - finding F5); ``IN`` against a bool value is rejected here.

The policy ``default`` is not a segment: it is the environment default value. ``compile_plan``
says whether the environment default must change. ``certify_policy`` builds an environment
document with the compiled segments and runs Flagsmith's engine (``condition.harness``: official
``flagsmith.mappers`` + ``flag_engine``) over a population, comparing with the policy.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

MAX_DEPTH = 2
MAX_CONDITIONS = 100
MAX_VALUE_LENGTH = 1000
MAX_NAME_LENGTH = 2000
MAX_SEGMENTS_PER_PROJECT = 500
MAX_SEGMENT_OVERRIDES_PER_ENV = 2000  # we treat this as the cap for one plan too

# api/segments/models.py Condition.CONDITION_TYPES
OPERATORS = frozenset({
    "EQUAL", "GREATER_THAN", "LESS_THAN", "LESS_THAN_INCLUSIVE", "CONTAINS", "GREATER_THAN_INCLUSIVE",
    "NOT_CONTAINS", "NOT_EQUAL", "REGEX", "PERCENTAGE_SPLIT", "MODULO", "IS_SET", "IS_NOT_SET", "IN",
})


class CompileError(ValueError):
    pass


class Override(TypedDict):
    feature: str
    value: str
    enabled: bool
    priority: int


class SegmentSpec(TypedDict):
    segment_name: str
    rules: list[dict[str, Any]]
    override: Override


def _wire_value(value: Any, op: str, where: str, trait_types: Mapping[str, type] | None, prop: str) -> str:
    is_bool = isinstance(value, bool) or (trait_types or {}).get(prop) is bool
    if op == "IN" and is_bool:
        raise CompileError(f"{where}: IN on a boolean never matches in Flagsmith (F5); use EQUAL \"true\"/\"false\"")
    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, str):
        raise CompileError(f"{where}: condition values must be strings (got {type(value).__name__}); "
                           "the API would store str(value)")
    if is_bool and op == "EQUAL" and value not in ("true", "false"):
        raise CompileError(f"{where}: boolean EQUAL value must be 'true' or 'false', got {value!r}")
    return value


def compile_condition(c: Mapping[str, Any], where: str = "condition",
                      trait_types: Mapping[str, type] | None = None) -> dict[str, str]:
    op = c.get("operator")
    if op not in OPERATORS:
        raise CompileError(f"{where}: unsupported operator {op!r}")
    if op == "PERCENTAGE_SPLIT":
        raise CompileError(f"{where}: PERCENTAGE_SPLIT re-hashes identities (PLAN §3.3); not compiled")
    prop = c.get("property")
    if not isinstance(prop, str) or not prop:
        raise CompileError(f"{where}: property must be a non-empty string")
    value = _wire_value(c.get("value", ""), op, where, trait_types, prop)
    if len(value) > MAX_VALUE_LENGTH:
        raise CompileError(f"{where}: value is {len(value)} chars; Flagsmith allows {MAX_VALUE_LENGTH}")
    return {"property": prop, "operator": op, "value": value}


def compile_rule(rule: Mapping[str, Any], trait_types: Mapping[str, type] | None = None) -> list[dict[str, Any]]:
    name = rule.get("name", "?")
    any_of = rule.get("any_of")
    if not isinstance(any_of, list) or not any_of or not all(isinstance(cl, list) and cl for cl in any_of):
        raise CompileError(f"rule {name!r}: any_of must be a non-empty list of non-empty condition lists")
    tree = [{"type": "ANY", "rules": [
        {"type": "ALL", "conditions": [compile_condition(c, f"rule {name!r} any_of[{i}][{j}]", trait_types)
                                       for j, c in enumerate(cl)]}
        for i, cl in enumerate(any_of)]}]
    n = count_conditions(tree)
    if n > MAX_CONDITIONS:
        raise CompileError(f"rule {name!r}: {n} conditions; Flagsmith allows {MAX_CONDITIONS} per segment")
    if depth(tree) > MAX_DEPTH:
        raise CompileError(f"rule {name!r}: nests deeper than {MAX_DEPTH}")
    return tree


def compile_policy(policy: Mapping[str, Any], feature: str, *, variant_values: Mapping[str, str] | None = None,
                   trait_types: Mapping[str, type] | None = None, prefix: str = "condition") -> list[SegmentSpec]:
    """Policy -> one SegmentSpec per Rule. ``override.value`` = the variant key (or
    ``variant_values[key]`` when the flag's value for a variant differs from its key)."""
    rules = policy.get("rules") or []
    if len(rules) > MAX_SEGMENTS_PER_PROJECT:
        raise CompileError(f"{len(rules)} rules -> {len(rules)} segments; a project allows {MAX_SEGMENTS_PER_PROJECT}")
    vv = variant_values or {}
    specs: list[SegmentSpec] = []
    used: set[str] = set()
    for prio, rule in enumerate(rules):
        variant = rule.get("variant")
        if not isinstance(variant, str) or not variant:
            raise CompileError(f"rule {rule.get('name')!r}: no variant")
        base = f"{prefix}-{_slug(policy.get('name', 'policy'))}-{prio}"[:MAX_NAME_LENGTH]
        name, k = base, 2
        while name in used:
            name, k = f"{base}-{k}", k + 1
        used.add(name)
        specs.append(SegmentSpec(segment_name=name, rules=compile_rule(rule, trait_types),
                                 override=Override(feature=feature, value=vv.get(variant, variant),
                                                   enabled=True, priority=prio)))
    return specs


def compile_plan(policy: Mapping[str, Any], feature: str, *, current_default: str | None = None,
                 variant_values: Mapping[str, str] | None = None,
                 trait_types: Mapping[str, type] | None = None) -> dict[str, Any]:
    vv = variant_values or {}
    default_value = vv.get(policy["default"], policy["default"])
    return {"feature": feature, "segments": compile_policy(policy, feature, variant_values=vv, trait_types=trait_types),
            "environment_default": default_value,
            "default_change_needed": current_default is not None and current_default != default_value}


def cli_rules_file(spec: SegmentSpec) -> dict[str, Any]:
    """The JSON object for ``flagsmith segment create <name> --rules @file`` (a single rule)."""
    return spec["rules"][0]


def depth(rules: Sequence[Mapping[str, Any]], d: int = 1) -> int:
    return max((depth(r.get("rules") or [], d + 1) if r.get("rules") else d for r in rules), default=d - 1)


def count_conditions(rules: Sequence[Mapping[str, Any]]) -> int:
    return sum(len(r.get("conditions") or []) + count_conditions(r.get("rules") or []) for r in rules)


def _slug(s: str) -> str:
    out = "".join(ch if ch.isalnum() else "-" for ch in s.lower())
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-")[:80] or "policy"


# ---- engine certification ------------------------------------------------------------------

def _doc_rules(rules: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Admin-API rule JSON -> environment-document rule JSON (``property_``)."""
    return [{"type": r["type"],
             "conditions": [{"operator": c["operator"], "property_": c["property"], "value": c["value"]}
                            for c in r.get("conditions") or []],
             "rules": _doc_rules(r.get("rules") or [])} for r in rules]


def to_environment_document(specs: Sequence[SegmentSpec], feature: str, default_value: str,
                            base_doc: Mapping[str, Any] | None = None, *, feature_id: int = 1,
                            first_segment_id: int = 10_000) -> dict[str, Any]:
    """An environment document (``flagsmith environment document`` shape) with ``specs`` applied as
    fixed-value segment overrides. With ``base_doc`` the segments are appended to a copy of it."""
    doc = copy.deepcopy(dict(base_doc)) if base_doc else {
        "api_key": "condition-cert", "name": "condition-cert", "id": 1, "allow_client_traits": True,
        "hide_disabled_flags": None, "hide_sensitive_data": False, "identity_overrides": [],
        "use_identity_composite_key_for_hashing": True, "use_identity_overrides_in_local_eval": False,
        "feature_states": [{"django_id": 1, "enabled": True, "featurestate_uuid": "00000000-0000-0000-0000-000000000001",
                            "feature": {"id": feature_id, "name": feature, "type": "STANDARD"},
                            "feature_segment": None, "feature_state_value": default_value,
                            "multivariate_feature_state_values": []}],
        "project": {"id": 1, "name": "condition-cert", "hide_disabled_flags": False, "enable_realtime_updates": False,
                    "server_key_only_feature_ids": [],
                    "organisation": {"id": 1, "name": "condition", "feature_analytics": False,
                                     "persist_trait_data": True, "stop_serving_flags": False},
                    "segments": []},
    }
    for fs in doc["feature_states"]:
        if fs["feature"]["name"] == feature:
            feature_id = fs["feature"]["id"]
    for i, spec in enumerate(specs):
        sid = first_segment_id + i
        ov = spec["override"]
        doc["project"]["segments"].append({
            "id": sid, "name": spec["segment_name"], "rules": _doc_rules(spec["rules"]),
            "feature_states": [{"django_id": sid, "enabled": ov["enabled"],
                                "featurestate_uuid": f"00000000-0000-0000-0000-{sid:012d}",
                                "feature": {"id": feature_id, "name": ov["feature"], "type": "STANDARD"},
                                "feature_segment": {"priority": ov["priority"]},
                                "feature_state_value": ov["value"], "multivariate_feature_state_values": []}],
        })
    return doc


def certify_policy(policy: Mapping[str, Any], units: Sequence[Mapping[str, Any]], feature: str = "email_campaign",
                   variant_values: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Run Flagsmith's engine on the compiled segments for every unit; compare with the policy.

    The policy's own assignment comes from ``condition.gate_a.UnitIndex`` (per-condition engine
    matcher + DNF composition); this checks the full path (document -> mappers -> engine ->
    override priority) agrees on every unit."""
    from condition.gate_a import UnitIndex
    from condition.harness import Evaluator

    vv = dict(variant_values or {})
    specs = compile_policy(policy, feature, variant_values=vv)
    doc = to_environment_document(specs, feature, vv.get(policy["default"], policy["default"]))
    ev = Evaluator(doc)
    expected = UnitIndex(units).assign(policy)  # type: ignore[arg-type]
    mism = 0
    examples: list[dict[str, Any]] = []
    for u, exp in zip(units, expected):
        got = ev.evaluate(u["identifier"], u["traits"])["flags"][feature]["value"]
        if got != vv.get(exp, exp):
            mism += 1
            if len(examples) < 5:
                examples.append({"identifier": u["identifier"], "traits": u["traits"], "policy": exp, "engine": got})
    n = len(units)
    return {"units": n, "agree": n - mism, "agreement": (n - mism) / n if n else 1.0, "segments": len(specs),
            "conditions": sum(count_conditions(s["rules"]) for s in specs), "mismatch_examples": examples}
