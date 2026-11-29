"""Gate B: is a Flagsmith change safe to deploy?

``check_change(doc_before, doc_after, population, running_experiment_features)`` runs the
official engine (via ``condition.harness``) over the population against both environment
documents and reports what changes for whom, and why.

Codes (PLAN §2.2):

- FLIP  any change in enabled/value/variant, per feature. ``block`` when a variant changes
        on a running-experiment feature (Flagsmith quarantines identities that were exposed
        to more than one value: ``experimentation/results_query.py::exposures_cte``).
- F1    the silent subset of those flips: the identity's variant changed although the split
        it is drawn from has identical (variant, weight) lists before and after. The only
        thing that changed is the hash seed, i.e. the serving feature state
        (``django_id`` in the document = Core ``mv_hashing_seed``; the engine hashes
        ``[feature-context key, identity key]``). ``block`` on running experiments.
- F12   same mechanism, caused by Flagsmith itself: creating an experiment adds a system
        rollout segment override (``experiment-<id>-rollout``) with its own seed, so the
        identities it serves are re-bucketed before the experiment even starts.
- F8    experiment rollout reset the environment default weights to 0: identities outside
        the rollout now get control (``experimentation/services.py``
        ``_reset_default_allocations_to_control``).
- F7    a segment override on a multivariate feature carries no variants: the split stops
        and matched identities get one fixed value.
- F2    REGEX condition whose anchored (Python engine, ``re.match``) and unanchored (Node and
        most other SDKs) results differ for population members.
- F10   condition on a cohort system trait (``flagsmith_cohort_*``): system traits are never
        put in the SDK document, so local evaluation never matches.
- LIMIT segment/override/condition limits.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, TypedDict

from flag_engine.segments.evaluator import get_context_value

from condition import harness

__all__ = ["GateBFinding", "GateBReport", "check_change", "experiment_features"]

# api/segments/constants.py, api/app/settings/common.py (verified, PLAN §2.2)
MAX_SEGMENT_RULES_DEPTH = 2
MAX_CONDITIONS = 100
MAX_CONDITION_VALUE_LEN = 1000
MAX_SEGMENTS_PER_PROJECT = 500
MAX_SEGMENT_OVERRIDES_PER_ENV = 2000
COHORT_PREFIX = "flagsmith_cohort_"  # cohorts/constants.py::COHORT_SYSTEM_TRAIT_KEY_PREFIX
_ROLLOUT_SEGMENT = re.compile(r"^experiment-\d+-rollout$")
N_EXAMPLES = 5


class GateBFinding(TypedDict):
    code: str
    severity: str  # block | warn | info
    message: str
    count: int
    examples: list[Any]


class GateBReport(TypedDict, total=False):
    blocking: bool
    findings: list[GateBFinding]
    flips: int
    running_experiment_features: list[str]
    per_feature: dict[str, dict[str, int]]


def _f(code: str, severity: str, message: str, count: int = 0, examples: list[Any] | None = None) -> GateBFinding:
    return GateBFinding(code=code, severity=severity, message=message, count=count,
                        examples=(examples or [])[:N_EXAMPLES])


# ---- document walking ------------------------------------------------------------------------

def _segments(doc: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return list((doc.get("project") or {}).get("segments") or ())


def _iter_conditions(rules: Iterable[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    for r in rules or ():
        yield from r.get("conditions") or ()
        yield from _iter_conditions(r.get("rules") or ())


def _depth(rule: Mapping[str, Any]) -> int:
    return 1 + max((_depth(r) for r in rule.get("rules") or ()), default=0)


def _prop(c: Mapping[str, Any]) -> str:
    return str(c.get("property_") or c.get("property") or "")


def experiment_features(doc: Mapping[str, Any]) -> set[str]:
    """Features whose feature states carry experiment metadata in the document
    (``metadata.experiment``, set by Core while an experiment exists on the feature)."""
    out: set[str] = set()
    states = list(doc.get("feature_states") or ())
    for s in _segments(doc):
        states += list(s.get("feature_states") or ())
    for fs in states:
        if (fs.get("metadata") or {}).get("experiment"):
            out.add(fs["feature"]["name"])
    return out


def _segment_fs(doc: Mapping[str, Any]) -> dict[tuple[str, str], Mapping[str, Any]]:
    """{(segment name, feature name): feature state}."""
    return {(s["name"], fs["feature"]["name"]): fs for s in _segments(doc) for fs in s.get("feature_states") or ()}


# ---- checks ----------------------------------------------------------------------------------

def _label(sb: Mapping[str, Any]) -> str:
    src = sb["source"]
    where = "environment default" if src == "environment" else src.replace("segment:", "segment '") + ("'" if src.startswith("segment:") else "")
    return f"{where} (seed {sb['key']})"


def _arm(f: Mapping[str, Any]) -> tuple[Any, Any]:
    """The bucket an identity landed in. Variant keys are optional (``null`` when created via
    the CLI, so the engine reports ``variant=None`` for every option); the value disambiguates."""
    return (f.get("variant"), f["value"])


def _flag_tuple(f: Mapping[str, Any] | None) -> tuple[Any, ...] | None:
    return None if f is None else (f["enabled"], f["value"], f.get("variant"))


def _diff_population(
    doc_before: Mapping[str, Any], doc_after: Mapping[str, Any], units: list[Mapping[str, Any]],
    before: list[harness.Evaluation], after: list[harness.Evaluation], running: set[str],
) -> tuple[list[GateBFinding], int, dict[str, dict[str, int]]]:
    findings: list[GateBFinding] = []
    per_feature: dict[str, dict[str, int]] = {}
    total = 0
    new_segments = {s["name"] for s in _segments(doc_after)} - {s["name"] for s in _segments(doc_before)}
    after_seg_fs = _segment_fs(doc_after)
    features = sorted({n for e in (*before, *after) for n in e["flags"]})

    for feat in features:
        flipped: list[str] = []
        variant_moves: list[str] = []
        rebucket: dict[tuple[str, str], list[str]] = defaultdict(list)  # (from, to) -> ids
        f12: dict[tuple[str, str], list[str]] = defaultdict(list)
        f8: list[str] = []
        transitions: Counter[tuple[Any, Any]] = Counter()
        label_only: list[str] = []  # same enabled+value, only the variant label changed
        for u, b, a in zip(units, before, after):
            fb, fa = b["flags"].get(feat), a["flags"].get(feat)
            if _flag_tuple(fb) == _flag_tuple(fa):
                continue
            ident = str(u["identifier"])
            flipped.append(ident)
            if fb is None or fa is None:
                transitions[("(no flag)" if fb is None else (fb.get("variant") or fb["value"]),
                             "(no flag)" if fa is None else (fa.get("variant") or fa["value"]))] += 1
                continue
            if (fb["enabled"], fb["value"]) == (fa["enabled"], fa["value"]):
                label_only.append(ident)
            transitions[(fb.get("variant") or fb["value"], fa.get("variant") or fa["value"])] += 1
            if _arm(fb) == _arm(fa):
                continue
            variant_moves.append(ident)
            sb, sa = b["served_by"][feat], a["served_by"][feat]
            if sb["variants"] and sb["variants"] == sa["variants"] and sb["key"] != sa["key"]:
                seg_name = sa["source"].removeprefix("segment:")
                fs = after_seg_fs.get((seg_name, feat)) or {}
                # Core stamps metadata.experiment on EVERY override of an experiment's feature;
                # only the system rollout override has in_experiment=true.
                is_rollout = sa["source"].startswith("segment:") and seg_name in new_segments and bool(
                    _ROLLOUT_SEGMENT.match(seg_name)
                    or ((fs.get("metadata") or {}).get("experiment") or {}).get("in_experiment"))
                (f12 if is_rollout else rebucket)[(_label(sb), _label(sa))].append(ident)
            elif (sa["source"] == "environment" and sa["variants"] and not any(w for _, w in sa["variants"])
                  and fa.get("variant") == "control"
                  and any(w for _, w in (doc_variants(doc_before, feat) or ()))):
                f8.append(ident)

        n_rb = sum(len(v) for v in rebucket.values())
        n_f12 = sum(len(v) for v in f12.values())
        per_feature[feat] = {"flips": len(flipped), "value_changes": len(flipped) - len(label_only),
                             "variant_label_only": len(label_only), "variant_changes": len(variant_moves),
                             "rebucketed": n_rb, "rebucketed_by_experiment_rollout": n_f12, "f8_to_control": len(f8)}
        if not flipped:
            continue
        total += len(flipped)
        is_running = feat in running
        moves = ", ".join(f"{x}→{y}: {n}" for (x, y), n in transitions.most_common(6))
        sev = "block" if (is_running and variant_moves) else "warn"
        findings.append(_f(
            "FLIP", sev,
            f"'{feat}': {len(flipped)}/{len(units)} identities get a different flag ({moves})."
            + (f" Of these, {len(flipped) - len(label_only)} see a different value and {len(label_only)} keep the "
               "same value but lose/change their variant label (exposures report a different variant)."
               if label_only else "")
            + (f" {len(variant_moves)} change variant inside a RUNNING experiment; Flagsmith will count them as "
               "excluded identities (exposed to more than one value)." if is_running and variant_moves else ""),
            len(flipped), flipped))
        if rebucket:
            cause = "; ".join(f"{len(ids)} moved from {x} to {y}" for (x, y), ids in
                              sorted(rebucket.items(), key=lambda kv: -len(kv[1]))[:3])
            ids = [i for v in rebucket.values() for i in v]
            findings.append(_f(
                "F1", "block" if is_running else "warn",
                f"'{feat}': {n_rb} identities are RE-BUCKETED although their variant weights are identical "
                f"before and after. Cause: the serving feature state changed, and each feature state hashes "
                f"variants with its own seed ([seed, identity key]). {cause}."
                + (" The feature has a running experiment: these identities become 'excluded identities' with "
                   "nothing in Flagsmith pointing to this change. Deploy after the experiment completes, as a "
                   "fixed-value override, or on a separate gate flag." if is_running else ""),
                n_rb, ids))
        if f12:
            cause = "; ".join(f"{len(ids)} moved from {x} to {y}" for (x, y), ids in f12.items())
            ids = [i for v in f12.values() for i in v]
            findings.append(_f(
                "F12", "warn",
                f"'{feat}': creating the experiment re-buckets {n_f12}/{len(units)} identities before it starts: "
                f"the system rollout override has its own hashing seed. {cause}. Anyone who already saw a "
                f"variant may now see another.", n_f12, ids))
        if f8:
            findings.append(_f(
                "F8", "info",
                f"'{feat}': {len(f8)} identities outside the experiment rollout now get control (the environment "
                f"default weights were reset to 0), not 'the flag's normal behaviour'.", len(f8), f8))
    return findings, total, per_feature


def doc_variants(doc: Mapping[str, Any], feature: str) -> tuple[tuple[str | None, float], ...] | None:
    for fs in doc.get("feature_states") or ():
        if fs["feature"]["name"] == feature:
            return tuple((m["multivariate_feature_option"].get("key"), float(m["percentage_allocation"]))
                         for m in fs.get("multivariate_feature_state_values") or ())
    return None


def _f7(doc_before: Mapping[str, Any], doc_after: Mapping[str, Any],
        after: list[harness.Evaluation]) -> list[GateBFinding]:
    defaults = {fs["feature"]["name"]: fs for fs in doc_after.get("feature_states") or ()}
    before_fs = _segment_fs(doc_before)
    out = []
    for (seg, feat), fs in _segment_fs(doc_after).items():
        d = defaults.get(feat)
        if not d or not d.get("multivariate_feature_state_values") or fs.get("multivariate_feature_state_values"):
            continue
        served = [e["identifier"] for e in after if e["served_by"].get(feat, {}).get("source") == f"segment:{seg}"]
        old = before_fs.get((seg, feat))
        is_new = old is None or bool(old.get("multivariate_feature_state_values"))
        out.append(_f(
            "F7", "block" if is_new else "warn",
            f"Segment override '{seg}' on multivariate feature '{feat}' has no variants: the A/B split stops for "
            f"its {len(served)} matched identities, who all get '{fs.get('feature_state_value')}'. Send explicit "
            f"variants with the override (and accept the F1 re-bucketing), or use a fixed-value override on "
            f"purpose." + ("" if is_new else " (pre-existing)"),
            len(served), served))
    return out


def _f2(doc_after: Mapping[str, Any], units: list[Mapping[str, Any]]) -> list[GateBFinding]:
    out = []
    for seg in _segments(doc_after):
        for c in _iter_conditions(seg.get("rules") or ()):
            if c.get("operator") != "REGEX":
                continue
            pattern, prop = str(c.get("value") or ""), _prop(c)
            try:
                rx = re.compile(pattern)
            except re.error as e:
                out.append(_f("F2", "warn", f"Segment '{seg['name']}': REGEX {pattern!r} does not compile ({e}); "
                              f"it never matches.", 0))
                continue
            only_unanchored, only_anchored = [], []
            for u in units:
                ident = str(u["identifier"])
                ctx = {"environment": {"key": doc_after["api_key"], "name": doc_after.get("name", "")},
                       "identity": {"identifier": ident, "key": harness.identity_key(doc_after, ident, u.get("key")),
                                    "traits": dict(u.get("traits") or {})}}
                v = get_context_value(ctx, prop)  # the engine's own lookup + coercion
                if v is None:
                    continue
                anchored = rx.match(str(v)) is not None
                unanchored = rx.search(str(v)) is not None
                if unanchored and not anchored:
                    only_unanchored.append(ident)
                elif anchored and not unanchored:
                    only_anchored.append(ident)
            n = len(only_unanchored) + len(only_anchored)
            if n:
                fix = pattern if pattern.startswith("^") else "^" + pattern
                out.append(_f(
                    "F2", "warn",
                    f"Segment '{seg['name']}': REGEX {prop} {pattern!r} disagrees across SDKs for {n} identities: the "
                    f"server/Python engine anchors at the start (re.match) and says NO, while Node and other "
                    f"unanchored SDKs say YES. Anchor it explicitly (e.g. '{fix}' or '.*{pattern}') so every SDK agrees.",
                    n, only_unanchored + only_anchored))
    return out


def _f10(doc_after: Mapping[str, Any]) -> list[GateBFinding]:
    refs = [f"{s['name']}: {_prop(c)}" for s in _segments(doc_after) for c in _iter_conditions(s.get("rules") or ())
            if _prop(c).removeprefix("$.identity.traits.").startswith(COHORT_PREFIX)]
    if not refs:
        return []
    return [_f("F10", "warn",
               "Conditions on cohort membership (system traits) never match under local evaluation: system traits "
               "are stripped from the SDK document, though remote evaluation matches them. Server-side SDKs in "
               "local-eval mode and remote clients will disagree.", len(refs), refs)]


def _limits(doc: Mapping[str, Any]) -> list[GateBFinding]:
    out = []
    segs = _segments(doc)
    if len(segs) > MAX_SEGMENTS_PER_PROJECT:
        out.append(_f("LIMIT", "block", f"{len(segs)} segments > {MAX_SEGMENTS_PER_PROJECT} per project.", len(segs)))
    n_ov = sum(len(s.get("feature_states") or ()) for s in segs)
    if n_ov > MAX_SEGMENT_OVERRIDES_PER_ENV:
        out.append(_f("LIMIT", "block", f"{n_ov} segment overrides > {MAX_SEGMENT_OVERRIDES_PER_ENV} per environment.", n_ov))
    for s in segs:
        rules = list(s.get("rules") or ())
        depth = max((_depth(r) for r in rules), default=0)
        conds = list(_iter_conditions(rules))
        if depth > MAX_SEGMENT_RULES_DEPTH:
            out.append(_f("LIMIT", "block", f"Segment '{s['name']}' nests rules {depth} deep (max {MAX_SEGMENT_RULES_DEPTH}).", depth, [s["name"]]))
        if len(conds) > MAX_CONDITIONS:
            out.append(_f("LIMIT", "block", f"Segment '{s['name']}' has {len(conds)} conditions (max {MAX_CONDITIONS}).", len(conds), [s["name"]]))
        long_ = [_prop(c) for c in conds if len(str(c.get("value") or "")) > MAX_CONDITION_VALUE_LEN]
        if long_:
            out.append(_f("LIMIT", "block", f"Segment '{s['name']}' has condition values over {MAX_CONDITION_VALUE_LEN} chars.", len(long_), long_))
    return out


def check_change(
    doc_before: Mapping[str, Any],
    doc_after: Mapping[str, Any],
    population: Iterable[Mapping[str, Any]],
    running_experiment_features: set[str] | None = None,
    *,
    detect_experiments: bool = True,
) -> GateBReport:
    """Compare what every identity is served before vs after a change.

    ``running_experiment_features`` are always treated as running; with ``detect_experiments``
    the features carrying experiment metadata in either document are added (the document does not
    say whether the experiment is ``created``, ``running`` or ``completed``, so this errs on the safe side).
    """
    units = list(population)
    running = set(running_experiment_features or ())
    if detect_experiments:
        # metadata.experiment appears once the experiment is started, so look at both documents
        running |= experiment_features(doc_before) | experiment_features(doc_after)
    before = harness.evaluate_population(doc_before, units)
    after = harness.evaluate_population(doc_after, units)
    diff, flips, per_feature = _diff_population(doc_before, doc_after, units, before, after, running)
    findings = [*diff, *_f7(doc_before, doc_after, after), *_f2(doc_after, units), *_f10(doc_after), *_limits(doc_after)]
    return GateBReport(
        blocking=any(f["severity"] == "block" for f in findings),
        findings=findings,
        flips=flips,
        running_experiment_features=sorted(running),
        per_feature=per_feature,
    )
