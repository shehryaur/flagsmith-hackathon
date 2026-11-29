Implemented the two requested modules, plus their harness/Gate B tests. `lint.py` and its F3–F6 tests are intentionally omitted per your instruction that lint is written separately.

```python
# src/condition/harness.py
"""Local Flagsmith flag evaluation over an environment document.

Mirrors the server's SDK context construction using the official Python SDK
mappers from ``flagsmith.mappers`` and the shared engine's
``flag_engine.engine.get_evaluation_result``. Nothing here re-implements rule
matching or multivariate bucketing.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

from flag_engine.engine import get_evaluation_result
from flagsmith import mappers

TraitRecord = Mapping[str, Any]
Unit = Mapping[str, Any]


class FlagEvaluation(TypedDict):
    enabled: bool
    value: Any
    variant: str | None
    reason: str


class Evaluation(TypedDict):
    flags: dict[str, FlagEvaluation]
    segments: list[str]


def load_document(path: str) -> dict[str, Any]:
    """Read a document produced by ``flagsmith environment document``."""
    with open(path, encoding="utf-8") as fh:
        document: dict[str, Any] = json.load(fh)
    return document


def _call_mapper(func: Any, **values: Any) -> Any:
    """Call an SDK mapper with the arguments its signature accepts.

    The mappers are public SDK API but their parameter names have moved between
    minor releases. Passing only known names keeps this working across those
    moves without duplicating any mapping logic here.
    """
    params = inspect.signature(func).parameters
    kwargs = {
        name: values[name]
        for name, param in params.items()
        if name in values
        and param.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    return func(**kwargs)


def _base_context(document: dict[str, Any]) -> dict[str, Any]:
    context: dict[str, Any] = _call_mapper(
        mappers.map_environment_document_to_context,
        environment_document=document,
        document=document,
        environment=document,
    )
    return context


def _merge_segments(context: dict[str, Any], segments: Any) -> None:
    if not segments:
        return
    target: dict[str, Any] = context.setdefault("segments", {})
    if isinstance(segments, Mapping):
        target.update(segments)
        return
    if isinstance(segments, Iterable) and not isinstance(segments, (str, bytes)):
        for index, segment in enumerate(segments):
            if isinstance(segment, Mapping):
                key = str(segment.get("key", segment.get("name", index)))
                target[key] = segment


def _set_identity(
    context: dict[str, Any],
    document: dict[str, Any],
    identifier: str,
    traits: TraitRecord,
) -> None:
    identity: dict[str, Any] = context.setdefault(
        "identity", {"identifier": identifier}
    )
    identity["identifier"] = identifier

    # Mirrors the server's Identity.get_hash_key: with the setting on, the
    # composite key is environment api_key + "_" + identifier; with it off, a
    # local-evaluation identity has no django_id, so the identifier is used.
    if document.get("use_identity_composite_key_for_hashing"):
        identity["key"] = f"{document.get('api_key', '')}_{identifier}"
    else:
        identity["key"] = identifier

    identity["traits"] = {
        **dict(traits),
        **dict(identity.get("traits") or {}),
    }


def _context_for_unit(
    base_context: dict[str, Any],
    document: dict[str, Any],
    unit: Unit,
) -> dict[str, Any]:
    identifier = str(unit["identifier"])
    traits: TraitRecord = unit.get("traits") or {}
    identity_data = {"identifier": identifier, "traits": dict(traits)}

    context: dict[str, Any] = {**base_context}
    if "segments" in base_context:
        context["segments"] = dict(base_context["segments"])

    context = _call_mapper(
        mappers.map_context_and_identity_data_to_context,
        context=context,
        environment_document=document,
        document=document,
        identity_data=identity_data,
        identity=identity_data,
        identifier=identifier,
        traits=dict(traits),
    )

    identity_segments = _call_mapper(
        mappers.map_environment_document_to_identity_overrides_segments,
        environment_document=document,
        document=document,
        context=context,
        identity_data=identity_data,
        identity=identity_data,
        identifier=identifier,
        traits=dict(traits),
    )
    _merge_segments(context, identity_segments)
    _set_identity(context, document, identifier, traits)
    return context


def _evaluate_context(context: dict[str, Any]) -> Evaluation:
    result = get_evaluation_result(context)
    flags: dict[str, FlagEvaluation] = {}
    for name, flag in result.get("flags", {}).items():
        flags[name] = FlagEvaluation(
            enabled=bool(flag.get("enabled")),
            value=flag.get("value"),
            variant=flag.get("variant"),
            reason=str(flag.get("reason", "")),
        )
    segments = [str(segment.get("name", "")) for segment in result.get("segments", [])]
    return Evaluation(flags=flags, segments=segments)


def evaluate(
    document: dict[str, Any],
    identifier: str,
    traits: TraitRecord,
) -> Evaluation:
    """Evaluate one identity against an environment document."""
    base = _base_context(document)
    return _evaluate_context(_context_for_unit(base, document, {"identifier": identifier, "traits": traits}))


def evaluate_population(
    document: dict[str, Any],
    population: Iterable[Unit],
) -> list[Evaluation]:
    """Evaluate every unit against an environment document.

    The environment-level context is built once; each unit gets a shallow copy
    so identity data and identity-override segments cannot leak between units.
    """
    base = _base_context(document)
    return [_evaluate_context(_context_for_unit(base, document, unit)) for unit in population]
```

```python
# src/condition/gate_b.py
"""Gate B: will this Flagsmith change do what we think it will?

Every check mirrors a place in the Flagsmith API, SDK or engine that decides
what is served. Document shapes follow ``api/util/mappers/sdk.py`` and the
Python SDK's ``flagsmith.mappers``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

from condition import harness


class GateBFinding(TypedDict):
    code: str
    severity: str
    message: str
    count: int
    examples: list[str]


class GateBReport(TypedDict):
    blocking: bool
    findings: list[GateBFinding]
    flips: int


def _finding(
    code: str,
    severity: str,
    message: str,
    count: int = 0,
    examples: list[str] | None = None,
) -> GateBFinding:
    return GateBFinding(
        code=code,
        severity=severity,
        message=message,
        count=count,
        examples=examples or [],
    )


def _feature_name(feature_state: Mapping[str, Any]) -> str:
    feature = feature_state.get("feature") or {}
    return str(feature.get("name") or "")


def _feature_state_key(feature_state: Mapping[str, Any]) -> str:
    # In SDK documents django_id is the multivariate bucketing seed for the
    # state (api/util/mappers/engine.py sets it from mv_hashing_seed); the uuid
    # is the fallback the engine uses when django_id is absent.
    if (key := feature_state.get("django_id")) is not None:
        return str(key)
    if (uuid := feature_state.get("featurestate_uuid")) is not None:
        return str(uuid)
    return "unknown"


def _iter_feature_states(document: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    yield from document.get("feature_states") or ()
    for segment in (document.get("project") or {}).get("segments") or ():
        yield from segment.get("feature_states") or ()
    for identity_override in document.get("identity_overrides") or ():
        yield from identity_override.get("identity_features") or ()


def _iter_conditions(
    document: Mapping[str, Any],
) -> Iterable[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    for segment in (document.get("project") or {}).get("segments") or ():
        for condition in _iter_rule_conditions(segment.get("rules") or ()):
            yield segment, condition


def _iter_rule_conditions(
    rules: Iterable[Mapping[str, Any]],
) -> Iterable[Mapping[str, Any]]:
    for rule in rules:
        yield from rule.get("conditions") or ()
        yield from _iter_rule_conditions(rule.get("rules") or ())


def _condition_property(condition: Mapping[str, Any]) -> str:
    return str(condition.get("property_") or condition.get("property") or "")


def _resolve_property(unit: Mapping[str, Any], prop: str) -> Any:
    traits = unit.get("traits") or {}
    if prop in traits:
        return traits[prop]
    if prop == "$.identity.identifier":
        return unit.get("identifier")
    if prop == "$.identity.key":
        return unit.get("key") or unit.get("identifier")
    if prop.startswith("$.identity.traits."):
        return traits.get(prop.rsplit(".", 1)[-1])
    return None


def _flag_changed(
    before: harness.FlagEvaluation | None,
    after: harness.FlagEvaluation | None,
) -> bool:
    if before is None and after is None:
        return False
    if before is None or after is None:
        return True
    return (
        before["enabled"],
        before["value"],
        before.get("variant"),
    ) != (
        after["enabled"],
        after["value"],
        after.get("variant"),
    )


def _flip_findings(
    population: list[harness.Unit],
    before: list[harness.Evaluation],
    after: list[harness.Evaluation],
) -> tuple[list[GateBFinding], int]:
    findings: list[GateBFinding] = []
    total = 0
    feature_names = {
        feature
        for evaluation in (*before, *after)
        for feature in evaluation["flags"]
    }
    for feature in sorted(feature_names):
        changed: list[str] = []
        for unit, b, a in zip(population, before, after):
            if _flag_changed(b["flags"].get(feature), a["flags"].get(feature)):
                changed.append(str(unit["identifier"]))
        if changed:
            total += len(changed)
            findings.append(
                _finding(
                    "FLIP",
                    "warn",
                    f"{len(changed)} identities see a changed value, enabled state "
                    f"or variant for feature '{feature}'.",
                    len(changed),
                    changed[:5],
                )
            )
    return findings, total


def _weight_signatures(
    document: Mapping[str, Any],
) -> dict[str, frozenset[tuple[tuple[str, float], ...]]]:
    signatures: defaultdict[
        str, set[tuple[tuple[str, float], ...]]
    ] = defaultdict(set)
    for feature_state in _iter_feature_states(document):
        name = _feature_name(feature_state)
        if not name:
            continue
        allocation = tuple(
            sorted(
                (
                    str(
                        (mv.get("multivariate_feature_option") or {}).get(
                            "value", ""
                        )
                    ),
                    float(mv.get("percentage_allocation", 0)),
                )
                for mv in feature_state.get("multivariate_feature_state_values")
                or ()
            )
        )
        signatures[name].add(allocation)
    return {name: frozenset(values) for name, values in signatures.items()}


def _state_keys_by_scope(
    document: Mapping[str, Any], feature_name: str
) -> dict[tuple[str, str | None], str]:
    keys: dict[tuple[str, str | None], str] = {}
    for feature_state in document.get("feature_states") or ():
        if _feature_name(feature_state) == feature_name:
            keys[("environment", None)] = _feature_state_key(feature_state)
    for segment in (document.get("project") or {}).get("segments") or ():
        for feature_state in segment.get("feature_states") or ():
            if _feature_name(feature_state) == feature_name:
                keys[("segment", str(segment.get("name")))] = _feature_state_key(
                    feature_state
                )
    for identity_override in document.get("identity_overrides") or ():
        for feature_state in identity_override.get("identity_features") or ():
            if _feature_name(feature_state) == feature_name:
                keys[("identity", str(identity_override.get("identifier")))] = (
                    _feature_state_key(feature_state)
                )
    return keys


def _scope_label(scope: tuple[str, str | None]) -> str:
    kind, name = scope
    if kind == "environment":
        return "environment default"
    return f"{kind} '{name}' override"


def _rebucket_cause(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    feature_name: str,
) -> str:
    old = _state_keys_by_scope(before, feature_name)
    new = _state_keys_by_scope(after, feature_name)
    changes: list[str] = []
    for scope in sorted(set(old) | set(new), key=str):
        old_key, new_key = old.get(scope), new.get(scope)
        if old_key == new_key:
            continue
        if old_key is None:
            changes.append(f"new {_scope_label(scope)} (key {new_key})")
        elif new_key is None:
            changes.append(f"removed {_scope_label(scope)} (key {old_key})")
        else:
            changes.append(f"{_scope_label(scope)} key {old_key} → {new_key}")
    return "; ".join(changes[:3]) or "the serving feature-state key changed"


def _f1_findings(
    doc_before: Mapping[str, Any],
    doc_after: Mapping[str, Any],
    population: list[harness.Unit],
    before: list[harness.Evaluation],
    after: list[harness.Evaluation],
    running_experiment_features: set[str],
) -> list[GateBFinding]:
    weights_before = _weight_signatures(doc_before)
    weights_after = _weight_signatures(doc_after)
    findings: list[GateBFinding] = []
    for feature in sorted(running_experiment_features):
        if weights_before.get(feature) != weights_after.get(feature):
            continue
        moved: list[str] = []
        for unit, b, a in zip(population, before, after):
            bf, af = b["flags"].get(feature), a["flags"].get(feature)
            if bf is not None and af is not None and bf.get("variant") != af.get("variant"):
                moved.append(str(unit["identifier"]))
        if not moved:
            continue
        cause = _rebucket_cause(doc_before, doc_after, feature)
        findings.append(
            _finding(
                "F1",
                "block",
                f"{len(moved)} identities were re-bucketed on running experiment "
                f"feature '{feature}' although its variant weights did not change "
                f"({cause}). Flagsmith's experiment analysis will quarantine them "
                f"as excluded identities, with nothing pointing to this override.",
                len(moved),
                moved[:5],
            )
        )
    return findings


def _f7_findings(document: Mapping[str, Any]) -> list[GateBFinding]:
    environment_defaults = {
        _feature_name(fs): fs
        for fs in document.get("feature_states") or ()
        if fs.get("feature_segment") is None and fs.get("identity") is None
    }
    findings: list[GateBFinding] = []
    for segment in (document.get("project") or {}).get("segments") or ():
        for feature_state in segment.get("feature_states") or ():
            name = _feature_name(feature_state)
            default = environment_defaults.get(name)
            if default is None:
                continue
            if not default.get("multivariate_feature_state_values"):
                continue
            if feature_state.get("multivariate_feature_state_values"):
                continue
            findings.append(
                _finding(
                    "F7",
                    "block",
                    f"Segment override '{segment.get('name')}' on multivariate "
                    f"feature '{name}' carries no variant weights. Matched "
                    f"identities stop being split and receive one fixed value.",
                    1,
                    [f"segment '{segment.get('name')}' / feature '{name}'"],
                )
            )
    return findings


def _f2_findings(
    document: Mapping[str, Any], population: list[harness.Unit]
) -> list[GateBFinding]:
    findings: list[GateBFinding] = []
    for segment, condition in _iter_conditions(document):
        if condition.get("operator") != "REGEX":
            continue
        pattern = str(condition.get("value") or "")
        prop = _condition_property(condition)
        mismatched: list[str] = []
        for unit in population:
            value = _resolve_property(unit, prop)
            if value is None:
                continue
            text = str(value)
            try:
                anchored = re.match(pattern, text) is not None
                unanchored = re.search(pattern, text) is not None
            except re.error:
                continue
            if anchored != unanchored:
                mismatched.append(str(unit["identifier"]))
        if mismatched:
            findings.append(
                _finding(
                    "F2",
                    "warn",
                    f"REGEX condition '{prop} {pattern}' in segment "
                    f"'{segment.get('name')}' matches {len(mismatched)} identities "
                    f"with unanchored search but not with Python's anchored "
                    f"re.match. Server-side and Node SDK regex semantics differ "
                    f"here.",
                    len(mismatched),
                    mismatched[:5],
                )
            )
    return findings


def _f10_findings(document: Mapping[str, Any]) -> list[GateBFinding]:
    references: list[str] = []
    for segment, condition in _iter_conditions(document):
        prop = _condition_property(condition)
        if prop.startswith("flagsmith_cohort_"):
            references.append(f"segment '{segment.get('name')}': {prop}")
    if not references:
        return []
    return [
        _finding(
            "F10",
            "warn",
            "Conditions reference Flagsmith cohort system traits. Cohort "
            "membership is stripped from the SDK environment document, so "
            "these conditions never match in local evaluation (they can match "
            "against the remote API).",
            len(references),
            references[:5],
        )
    ]


def _rule_depth(rule: Mapping[str, Any], depth: int = 1) -> int:
    return max(
        [depth]
        + [_rule_depth(sub_rule, depth + 1) for sub_rule in rule.get("rules") or ()]
    )


def _limit_findings(document: Mapping[str, Any]) -> list[GateBFinding]:
    findings: list[GateBFinding] = []
    segments = list((document.get("project") or {}).get("segments") or ())
    if len(segments) > 500:
        findings.append(
            _finding(
                "LIMIT", "block", "Project exceeds the 500-segment limit.", len(segments)
            )
        )

    override_count = sum(len(segment.get("feature_states") or ()) for segment in segments)
    if override_count > 2000:
        findings.append(
            _finding(
                "LIMIT",
                "block",
                "Environment exceeds the 2,000-segment-override limit.",
                override_count,
            )
        )

    for segment in segments:
        rules = list(segment.get("rules") or ())
        max_depth = max((_rule_depth(rule) for rule in rules), default=0)
        if max_depth > 2:
            findings.append(
                _finding(
                    "LIMIT",
                    "block",
                    f"Segment '{segment.get('name')}' nests rules {max_depth} levels "
                    f"deep; Flagsmith accepts at most 2.",
                    max_depth,
                    [str(segment.get("name"))],
                )
            )
        conditions = list(_iter_rule_conditions(rules))
        if len(conditions) > 100:
            findings.append(
                _finding(
                    "LIMIT",
                    "block",
                    f"Segment '{segment.get('name')}' has {len(conditions)} conditions; "
                    f"the limit is 100.",
                    len(conditions),
                    [str(segment.get("name"))],
                )
            )
        too_long = [
            _condition_property(condition)
            for condition in conditions
            if isinstance(condition.get("value"), str)
            and len(condition["value"]) > 1000
        ]
        if too_long:
            findings.append(
                _finding(
                    "LIMIT",
                    "block",
                    f"Segment '{segment.get('name')}' has condition values longer "
                    f"than 1,000 characters.",
                    len(too_long),
                    too_long[:5],
                )
            )
    return findings


def check_change(
    doc_before: dict[str, Any],
    doc_after: dict[str, Any],
    population: Iterable[harness.Unit],
    running_experiment_features: set[str] | None = None,
) -> GateBReport:
    """Compare the served flags before and after a proposed Flagsmith change."""
    units = list(population)
    running = running_experiment_features or set()

    before = harness.evaluate_population(doc_before, units)
    after = harness.evaluate_population(doc_after, units)

    flip_findings, flips = _flip_findings(units, before, after)
    findings = [
        *flip_findings,
        *_f1_findings(doc_before, doc_after, units, before, after, running),
        *_f7_findings(doc_after),
        *_f2_findings(doc_after, units),
        *_f10_findings(doc_after),
        *_limit_findings(doc_after),
    ]
    return GateBReport(
        blocking=any(finding["severity"] == "block" for finding in findings),
        findings=findings,
        flips=flips,
    )
```

```python
# tests/test_harness.py
import uuid

from condition.harness import evaluate


def _uuid(n: int) -> str:
    return str(uuid.UUID(int=n))


def _mv(pairs, seed):
    return [
        {
            "id": index,
            "multivariate_feature_option": {"id": index, "value": value},
            "percentage_allocation": weight,
            "mv_fs_value_uuid": _uuid(seed + index),
        }
        for index, (value, weight) in enumerate(pairs, start=1)
    ]


def _fs(name, enabled, value, key, mv=None, segment=None, identity=None):
    return {
        "django_id": key,
        "enabled": enabled,
        "feature": {
            "id": 1,
            "name": name,
            "type": "MULTIVARIATE" if mv else "STANDARD",
        },
        "feature_segment": segment,
        "feature_state_value": value,
        "featurestate_uuid": _uuid(key),
        "identity": identity,
        "multivariate_feature_state_values": mv or [],
    }


def _segment(name, condition, feature_state):
    return {
        "id": 1,
        "name": name,
        "rules": [
            {
                "type": "ALL",
                "conditions": [condition],
                "rules": [],
            }
        ],
        "feature_states": [feature_state],
    }


def _doc(feature_states, segments=(), identity_overrides=(), composite=True):
    return {
        "id": 1,
        "api_key": "env-key",
        "name": "Test",
        "allow_client_traits": True,
        "hide_disabled_flags": None,
        "hide_sensitive_data": False,
        "identity_overrides": list(identity_overrides),
        "feature_states": list(feature_states),
        "onboarding_pending": False,
        "project": {
            "id": 1,
            "name": "Project",
            "organisation": {
                "id": 1,
                "name": "Org",
                "feature_analytics": False,
                "stop_serving_flags": False,
                "persist_trait_data": True,
            },
            "hide_disabled_flags": False,
            "segments": list(segments),
            "enable_realtime_updates": False,
            "server_key_only_feature_ids": [],
        },
        "updated_at": "2024-01-01T00:00:00Z",
        "use_identity_composite_key_for_hashing": composite,
        "use_identity_overrides_in_local_eval": True,
    }


def test_evaluate_respects_identity_override():
    # Given
    default = _fs("checkout", True, "control", 1, mv=_mv([("a", 50), ("b", 50)], 10))
    override = _fs("checkout", False, "vip", 2, mv=_mv([("a", 50), ("b", 50)], 20))
    document = _doc(
        [default],
        identity_overrides=[{"identifier": "user-1", "identity_features": [override]}],
    )

    # When / Then
    assert evaluate(document, "user-1", {})["flags"]["checkout"]["enabled"] is False
    assert evaluate(document, "user-1", {})["flags"]["checkout"]["value"] == "vip"
    assert evaluate(document, "user-2", {})["flags"]["checkout"]["enabled"] is True


def test_evaluate_reports_matched_segment_names():
    # Given
    condition = {"property_": "plan", "operator": "EQUAL", "value": "pro"}
    override = _fs("checkout", False, "pro-value", 2, segment={"priority": 0})
    document = _doc(
        [_fs("checkout", True, "default", 1)],
        segments=[_segment("pro-users", condition, override)],
    )

    # When
    result = evaluate(document, "user-1", {"plan": "pro"})

    # Then
    assert "pro-users" in result["segments"]
    assert result["flags"]["checkout"]["value"] == "pro-value"


def test_evaluate_is_stable_for_an_identity():
    # Given
    document = _doc(
        [_fs("checkout", True, "control", 1, mv=_mv([("a", 50), ("b", 50)], 10))]
    )

    # When
    first = evaluate(document, "user-1", {"plan": "pro"})
    second = evaluate(document, "user-1", {"plan": "pro"})

    # Then
    assert first == second
```

```python
# tests/test_gate_b.py
import uuid

from condition.gate_b import check_change


def _uuid(n: int) -> str:
    return str(uuid.UUID(int=n))


def _mv(pairs, seed):
    return [
        {
            "id": index,
            "multivariate_feature_option": {"id": index, "value": value},
            "percentage_allocation": weight,
            "mv_fs_value_uuid": _uuid(seed + index),
        }
        for index, (value, weight) in enumerate(pairs, start=1)
    ]


def _fs(name, enabled=True, value=None, key=1, mv=None, segment=None):
    return {
        "django_id": key,
        "enabled": enabled,
        "feature": {
            "id": 1,
            "name": name,
            "type": "MULTIVARIATE" if mv else "STANDARD",
        },
        "feature_segment": segment,
        "feature_state_value": value,
        "featurestate_uuid": _uuid(key),
        "multivariate_feature_state_values": mv or [],
    }


def _doc(feature_states, segments=(), identity_overrides=(), composite=True):
    return {
        "id": 1,
        "api_key": "env-key",
        "name": "Test",
        "allow_client_traits": True,
        "hide_disabled_flags": None,
        "hide_sensitive_data": False,
        "identity_overrides": list(identity_overrides),
        "feature_states": list(feature_states),
        "onboarding_pending": False,
        "project": {
            "id": 1,
            "name": "Project",
            "organisation": {
                "id": 1,
                "name": "Org",
                "feature_analytics": False,
                "stop_serving_flags": False,
                "persist_trait_data": True,
            },
            "hide_disabled_flags": False,
            "segments": list(segments),
            "enable_realtime_updates": False,
            "server_key_only_feature_ids": [],
        },
        "updated_at": "2024-01-01T00:00:00Z",
        "use_identity_composite_key_for_hashing": composite,
        "use_identity_overrides_in_local_eval": True,
    }


def _segment(name, conditions, feature_states=()):
    return {
        "id": 1,
        "name": name,
        "rules": [{"type": "ALL", "conditions": list(conditions), "rules": []}],
        "feature_states": list(feature_states),
    }


def _codes(report):
    return [finding["code"] for finding in report["findings"]]


def test_f1_identical_50_50_override_rebuckets_about_half():
    # Given
    population = [
        {"identifier": f"user-{i}", "traits": {"plan": "pro"}} for i in range(400)
    ]
    default = _fs("checkout", True, "control", 1, mv=_mv([("a", 50), ("b", 50)], 10))
    override = _fs(
        "checkout", True, "control", 2, mv=_mv([("a", 50), ("b", 50)], 20), segment={"priority": 0}
    )
    condition = {"property_": "plan", "operator": "EQUAL", "value": "pro"}
    before = _doc([default])
    after = _doc([default], segments=[_segment("pro", [condition], [override])])

    # When
    report = check_change(before, after, population, {"checkout"})

    # Then
    f1 = [finding for finding in report["findings"] if finding["code"] == "F1"]
    assert f1 and f1[0]["severity"] == "block"
    assert 0.35 < f1[0]["count"] / len(population) < 0.65
    assert report["blocking"] is True


def test_f2_anchored_vs_unanchored_regex_is_warned():
    # Given
    condition = {"property_": "email", "operator": "REGEX", "value": r"@acme\.com$"}
    document = _doc([], segments=[_segment("acme", [condition])])
    population = [{"identifier": "user-1", "traits": {"email": "user@acme.com"}}]

    # When
    report = check_change(document, document, population)

    # Then
    f2 = [finding for finding in report["findings"] if finding["code"] == "F2"]
    assert f2 and f2[0]["severity"] == "warn"
    assert f2[0]["count"] == 1


def test_f10_cohort_trait_is_warned():
    # Given
    condition = {
        "property_": "flagsmith_cohort_abc",
        "operator": "IS_SET",
        "value": "",
    }
    document = _doc([], segments=[_segment("cohort", [condition])])

    # When
    report = check_change(document, document, [])

    # Then
    assert "F10" in _codes(report)


def test_f7_multivariate_segment_override_without_variants_blocks():
    # Given
    default = _fs("checkout", True, "control", 1, mv=_mv([("a", 50), ("b", 50)], 10))
    override = _fs("checkout", True, "fixed", 2, segment={"priority": 0})
    document = _doc([default], segments=[_segment("pro", [], [override])])

    # When
    report = check_change(document, document, [])

    # Then
    f7 = [finding for finding in report["findings"] if finding["code"] == "F7"]
    assert f7 and f7[0]["severity"] == "block"
    assert report["blocking"] is True


def test_limits_are_reported():
    # Given
    condition = {
        "property_": "email",
        "operator": "EQUAL",
        "value": "x" * 1001,
    }
    document = _doc([], segments=[_segment("long-value", [condition])])

    # When
    report = check_change(document, document, [])

    # Then
    assert "LIMIT" in _codes(report)


def test_flips_are_counted_per_feature():
    # Given
    before = _doc([_fs("checkout", True, "a", 1)])
    after = _doc([_fs("checkout", False, "b", 2)])
    population = [{"identifier": "user-1", "traits": {}}]

    # When
    report = check_change(before, after, population)

    # Then
    assert report["flips"] == 1
    flip = [finding for finding in report["findings"] if finding["code"] == "FLIP"]
    assert flip and flip[0]["count"] == 1
```

**Unsure about:** exact parameter names and accepted identity-data shape of the three `flagsmith.mappers` functions in 6.7.0; the harness introspects signatures to tolerate minor-version drift, but I could not execute against the real SDK here.