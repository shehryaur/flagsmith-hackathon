"""Static lint of Flagsmith segment rules: conditions that do not match what they read like.

Every rule below was executed against ``flag_engine`` 11.1.2 (tests/test_lint.py runs the
engine for each trap) and the limits read from Core 2.295.2:

- F3   numeric-looking string traits are coerced to int/float before matching
       (``flag_engine.context.mappers.map_any_value_to_context_value``): ``IN "0012345"``,
       ``REGEX "^00"``, ``CONTAINS``/``NOT_CONTAINS`` never match such a trait (EQUAL still does).
- F4   ``IN`` posted as a JSON list through the raw API is stored as ``str(list)``
       (``segments/serializers.py::ConditionSerializer.to_internal_value``) -> "['US', 'CA']",
       which ``_parse_in_values_str`` splits on commas: matches nobody.
- IN_WHITESPACE  ``IN "US, CA"``: values are split on "," and NOT stripped, so " CA" never matches.
- F5   ``IN`` only stringifies ``int`` context values: a bool or float trait never matches IN.
- BOOL_EQUAL  a bool trait casts the condition value with ``v not in ("False", "false")``,
       so ``EQUAL "FALSE"`` / ``"0"`` / ``"no"`` all mean True.
- F6   comparison with a version string but no ``:semver`` suffix is a string comparison
       ("3.10.0" < "3.2.0").
- MODULO  value must be ``"<divisor>|<remainder>"`` and the trait numeric (``_evaluate_modulo``).
- CONTAINS  ``CONTAINS``/``NOT_CONTAINS`` on an int/float/bool trait never match (both False).
- F2   unanchored REGEX: the Python engine anchors at the start (``re.match``), Node and most
       other SDKs search anywhere.
- F10  cohort system traits (``flagsmith_cohort_*``) never reach local evaluation.
- LIMIT  depth <= 2, <= 100 conditions (top rules + one nested level), values <= 1000 chars
       (``segments/serializers.py``, ``SEGMENT_CONDITION_VALUE_LIMIT``, ``SEGMENT_RULES_CONDITIONS_LIMIT``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, TypedDict

__all__ = ["MAX_CONDITIONS", "MAX_DEPTH", "MAX_VALUE_LENGTH", "LintFinding", "lint_document", "lint_rules"]

MAX_DEPTH = 2
MAX_CONDITIONS = 100
MAX_VALUE_LENGTH = 1000
COHORT_PREFIX = "flagsmith_cohort_"

COMPARISON = {"EQUAL", "NOT_EQUAL", "GREATER_THAN", "GREATER_THAN_INCLUSIVE", "LESS_THAN", "LESS_THAN_INCLUSIVE"}
_INT = re.compile(r"-?[0-9]+")  # flag_engine.context.mappers._int_pattern
_FLOAT = re.compile(r"-?[0-9]+\.[0-9]+")  # _float_pattern
_SEMVER = re.compile(r"v?\d+\.\d+\.\d+([-+][0-9A-Za-z.-]+)?")
_MODULO = re.compile(r"\s*-?\d+(\.\d+)?\|-?\d+(\.\d+)?\s*")
_TYPE_NAMES = {"str": "str", "string": "str", "unicode": "str", "int": "int", "integer": "int",
               "float": "float", "double": "float", "bool": "bool", "boolean": "bool"}


class LintFinding(TypedDict):
    code: str
    severity: str  # block | warn | info
    message: str
    count: int
    examples: list[Any]
    condition: dict[str, Any] | None
    fix: str


def _f(code: str, severity: str, message: str, condition: Mapping[str, Any] | None, fix: str) -> LintFinding:
    c = dict(condition) if condition is not None else None
    return LintFinding(code=code, severity=severity, message=message, count=1,
                       examples=[c] if c else [], condition=c, fix=fix)


def _nodes(rules: Any) -> list[Mapping[str, Any]]:
    if isinstance(rules, Mapping):
        return [rules]  # `flagsmith segment create --rules` takes a single rule object
    return [r for r in (rules or ()) if isinstance(r, Mapping)]


def _depth(node: Mapping[str, Any]) -> int:
    return 1 + max((_depth(r) for r in _nodes(node.get("rules"))), default=0)


def _conditions(nodes: Iterable[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    for n in nodes:
        for c in n.get("conditions") or ():
            if isinstance(c, Mapping):
                yield c
        yield from _conditions(_nodes(n.get("rules")))


def _type(trait_types: Mapping[str, Any] | None, prop: str) -> str | None:
    if not trait_types:
        return None
    raw = trait_types.get(prop, trait_types.get(prop.removeprefix("$.identity.traits.")))
    if raw is None:
        return None
    return _TYPE_NAMES.get(str(getattr(raw, "__name__", raw)).lower())


def _coerced(s: str) -> int | float | str:
    """What the engine turns a string trait value into (map_any_value_to_context_value)."""
    if _INT.fullmatch(s):
        return int(s)
    if _FLOAT.fullmatch(s):
        return float(s)
    return s


def _numeric_like(s: str) -> bool:
    return bool(_INT.fullmatch(s) or _FLOAT.fullmatch(s))


def lint_condition(c: Mapping[str, Any], trait_types: Mapping[str, Any] | None = None) -> list[LintFinding]:
    out: list[LintFinding] = []
    prop = str(c.get("property") or c.get("property_") or "")
    op = str(c.get("operator") or "")
    raw = c.get("value")
    text = "" if raw is None else (raw if isinstance(raw, str) else str(raw))
    t = _type(trait_types, prop)
    strish = t in (None, "str")

    if len(text) > MAX_VALUE_LENGTH:
        out.append(_f("LIMIT", "block", f"Condition value is {len(text)} chars; Flagsmith accepts at most {MAX_VALUE_LENGTH}.",
                      c, "Shorten it (split into several conditions or segments)."))

    if prop.removeprefix("$.identity.traits.").startswith(COHORT_PREFIX):
        out.append(_f("F10", "warn", f"'{prop}' is a cohort system trait: it is stripped from the SDK document, so this "
                      "condition never matches under local evaluation (it does remotely).", c,
                      "Use a regular trait the application sends, or evaluate remotely."))

    if op == "IN":
        if isinstance(raw, list):
            out.append(_f("F4", "warn", "IN value is a JSON list. The raw Admin API stores str(list) = \"['US', 'CA']\", "
                          "which the engine splits on commas and matches nobody (the CLI converts it for you).", c,
                          f'Send a comma-separated string: "{",".join(map(str, raw))}".'))
            items = [str(v) for v in raw]
        elif text.strip().startswith("[") and "'" in text:
            out.append(_f("F4", "block", f"IN value {text!r} is a Python list repr: split on commas it is "
                          "\"['US'\" and \" 'CA']\", so it matches nobody.", c,
                          'Use "US,CA" (or a JSON array string with double quotes: ["US","CA"]).'))
            items = []
        elif text.strip().startswith("["):
            items = []  # valid JSON array string: parsed as JSON by the engine
        else:
            items = text.split(",")
            if any(i != i.strip() for i in items):
                fixed = ",".join(i.strip() for i in items)
                out.append(_f("IN_WHITESPACE", "block", f"IN value {text!r} has spaces around commas. The engine splits on "
                              "',' without stripping, so ' CA' only matches a trait value with a leading space.", c,
                              f'Use "{fixed}".'))
        if t == "bool":
            out.append(_f("F5", "block", "IN on a boolean trait never matches: the engine stringifies only int values "
                          "before the membership test, so True is never in {'true', 'True'}.", c,
                          'Use EQUAL "true" (or "false").'))
        elif t == "float":
            out.append(_f("F5", "block", "IN on a float trait never matches: only int values are stringified "
                          "before the membership test.", c, "Use GREATER_THAN_INCLUSIVE/LESS_THAN_INCLUSIVE, or EQUAL."))
        if strish:
            bad = [i.strip() for i in items if _numeric_like(i.strip()) and str(_coerced(i.strip())) != i.strip()
                   or _FLOAT.fullmatch(i.strip())]
            if bad:
                out.append(_f("F3", "block" if t == "str" else "warn",
                              f"IN element {bad[0]!r} looks numeric. A string trait with that value is coerced to "
                              f"{_coerced(bad[0])!r} before matching, and the engine compares only str(int) with IN "
                              "(floats never), so it can never match.", c,
                              "Store the trait non-numerically (e.g. prefix 'z-'), or use EQUAL for a single value."))

    if op in ("CONTAINS", "NOT_CONTAINS"):
        if t in ("int", "float", "bool"):
            out.append(_f("CONTAINS", "block", f"{op} on a {t} trait never matches (CONTAINS raises TypeError -> False; "
                          "NOT_CONTAINS requires a string -> False, not True).", c,
                          "Use a numeric/EQUAL operator, or send the trait as a non-numeric string."))
        elif strish and _INT.fullmatch(text.strip()):
            out.append(_f("F3", "warn", f"{op} {text!r} on a string trait: if the trait's values are all digits "
                          "(zip codes, ids), the engine coerces them to int and both CONTAINS and NOT_CONTAINS return False.", c,
                          "Make the trait value non-numeric, or match with EQUAL / IN."))

    if op == "REGEX":
        if strish and text.startswith(("^0", "0")):
            out.append(_f("F3", "warn", f"REGEX {text!r} expects leading zeros, but a numeric-looking string trait "
                              "is coerced to a number and matched as str(number): '0012345' becomes '12345'.", c,
                              "Store the trait non-numerically, or match the numeric form."))
        if text and not text.startswith(("^", ".*")):
            out.append(_f("F2", "warn", f"REGEX {text!r} is unanchored. The server/Python engine anchors at the start "
                          "(re.match); Node and most SDKs search anywhere, so they disagree when the match is not at "
                          "position 0.", c, f"Write '^{text}' (start only) or '.*{text}' (anywhere) explicitly."))
        try:
            re.compile(text)
        except re.error as e:
            out.append(_f("F2", "block", f"REGEX {text!r} does not compile ({e}); the Python engine raises for every identity it reaches (evaluation error), other SDKs vary.", c, "Fix the pattern."))

    if op == "MODULO":
        if not _MODULO.fullmatch(text):
            out.append(_f("MODULO", "block", f"MODULO value {text!r} is not '<divisor>|<remainder>'; the engine returns False.",
                          c, "Write e.g. '2|0'."))
        if t == "str":
            out.append(_f("MODULO", "warn", "MODULO on a string trait only matches values that look numeric (coerced).",
                          c, "Send the trait as a number."))
        elif t == "bool":
            out.append(_f("MODULO", "warn", "MODULO on a boolean trait treats True/False as 1/0.", c, "Use EQUAL."))

    if op in COMPARISON:
        if t == "bool" and op in ("EQUAL", "NOT_EQUAL") and text not in ("true", "True", "false", "False"):
            out.append(_f("BOOL_EQUAL", "block", f"{op} {text!r} on a boolean trait: the engine casts any value other "
                          "than 'False'/'false' to True, so this compares against True.", c,
                          'Use exactly "true" or "false".'))
        if strish and _SEMVER.fullmatch(text) and not text.endswith(":semver"):
            out.append(_f("F6", "warn", f"{text!r} looks like a version but has no ':semver' suffix, so {op} compares "
                          "strings: '3.10.0' < '3.2.0'.", c, f"Use '{text}:semver'."))

    return out


def lint_rules(segment_rules_json: Any, trait_types: Mapping[str, Any] | None = None) -> list[LintFinding]:
    """Lint one segment's rule tree (CLI single-object or list form; ``property`` or ``property_``).

    ``trait_types``: {trait: "str"|"int"|"float"|"bool"} (Flagsmith names like "unicode" and
    Python types accepted). Unknown traits get only the type-independent checks.
    """
    nodes = _nodes(segment_rules_json)
    out: list[LintFinding] = []
    depth = max((_depth(n) for n in nodes), default=0)
    if depth > MAX_DEPTH:
        out.append(_f("LIMIT", "block", f"Rules nest {depth} levels deep; Flagsmith accepts at most {MAX_DEPTH}.",
                      None, "Flatten to ALL -> ANY -> conditions."))
    conds = list(_conditions(nodes))
    if len(conds) > MAX_CONDITIONS:
        out.append(_f("LIMIT", "block", f"{len(conds)} conditions; Flagsmith accepts at most {MAX_CONDITIONS}.",
                      None, "Split the segment or move logic into a trait."))
    for c in conds:
        out.extend(lint_condition(c, trait_types))
    return out


def lint_document(doc: Mapping[str, Any], trait_types: Mapping[str, Any] | None = None) -> dict[str, list[LintFinding]]:
    """Lint every segment in an environment document: {segment name: findings} (non-empty only)."""
    res = {}
    for s in (doc.get("project") or {}).get("segments") or ():
        if f := lint_rules(s.get("rules") or [], trait_types):
            res[s["name"]] = f
    return res
