```python
# src/condition/data.py
"""The demo experiment as Units (docs/INTERFACES.md).

Hillstrom's MineThatData e-mail dataset is the demo's real, randomised
experiment: 64,000 customers, three e-mail arms, a third each. Everything
downstream - the search, the gates, the report - speaks in Units, so this is
the only module that knows the CSV's shape.

The types below are the canonical ones from docs/INTERFACES.md, kept here
because every other module imports this one and none of them should have to
agree on a second definition.
"""

from __future__ import annotations

import csv
import typing
from pathlib import Path
from typing import TypeAlias, TypedDict

TraitValue: TypeAlias = str | int | float | bool
TraitRecord: TypeAlias = dict[str, TraitValue]

ARMS: tuple[str, str, str] = ("mens", "womens", "none")
"""The arm keys, in the order the dataset lists its segments."""

ARM_BY_SEGMENT: dict[str, str] = {
    "Mens E-Mail": "mens",
    "Womens E-Mail": "womens",
    "No E-Mail": "none",
}

PROPENSITY: float = 1 / 3
"""Customers were randomised a third per arm, so the logged arm's propensity
is a third for everyone: there is no confounder to correct for, only variance."""

DEFAULT_PATH: Path = Path("data/hillstrom.csv")


class Outcomes(TypedDict):
    visit: int
    conversion: int
    spend: float


class Unit(TypedDict):
    """One experiment row: who they are, what they were served, what happened."""

    identifier: str
    traits: TraitRecord
    arm: str
    propensity: float
    outcomes: Outcomes


def map_traits(row: dict[str, str]) -> TraitRecord:
    """Type a CSV row's traits the way Flagsmith's engine will see them.

    Booleans are real booleans - the engine casts an ``EQUAL "true"`` to a bool
    when the trait is one - and the numbers are numbers. ``history_segment``
    stays a string on purpose: the engine turns numeric-looking strings into
    numbers, and ``"2) $100 - $200"`` does not look numeric, whereas a bare
    ``"2"`` would and would then never equal the stored text.
    """
    return {
        "recency": int(row["recency"]),
        "history_segment": row["history_segment"],
        "history": float(row["history"]),
        "mens": row["mens"] == "1",
        "womens": row["womens"] == "1",
        "zip_code": row["zip_code"],
        "newbie": row["newbie"] == "1",
        "channel": row["channel"],
    }


def map_row(row: dict[str, str], identifier: str) -> Unit:
    try:
        arm = ARM_BY_SEGMENT[row["segment"]]
    except KeyError:
        raise ValueError(f"unknown segment {row['segment']!r}") from None
    return Unit(
        identifier=identifier,
        traits=map_traits(row),
        arm=arm,
        propensity=PROPENSITY,
        outcomes=Outcomes(
            visit=int(row["visit"]),
            conversion=int(row["conversion"]),
            spend=float(row["spend"]),
        ),
    )


def load_hillstrom(path: Path | str = DEFAULT_PATH) -> list[Unit]:
    """Load the dataset. Identifiers are positional: the CSV carries none."""
    with open(path, newline="", encoding="utf-8") as csv_file:
        return [
            map_row(row, f"hillstrom-{index}")
            for index, row in enumerate(csv.DictReader(csv_file))
        ]


def outcome_value(unit: Unit, outcome: str) -> float:
    """One unit's outcome as a float (the TypedDict's keys are per-outcome)."""
    return float(typing.cast(dict[str, float], unit["outcomes"])[outcome])
```

```python
# src/condition/prereg.py
"""Freeze the split and the question before any search (PLAN.md §3.2).

Pre-registration is what makes a test set a test set: the held-out ids are
drawn and written before a single candidate exists, so neither the search nor
an LLM can have seen them, and the multiplicity correction is valid. Re-splitting
is therefore refused by default - the honest way to use the test set twice is to
say so out loud, with ``force``.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from condition.data import Unit

DEFAULT_PATH = Path("run/prereg.json")


class PreregExistsError(RuntimeError):
    """Raised instead of re-splitting: the held-out set may already be used."""


@dataclass(frozen=True)
class PreReg:
    """The frozen question: which units are held out, and what is being asked."""

    seed: int
    test_frac: float
    context: str
    objective: str
    min_effect: float
    n_units: int
    train_ids: list[str]
    test_ids: list[str]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    def save(self, path: Path | str = DEFAULT_PATH) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Written beside the target and renamed, so an interrupted write never
        # leaves a half-frozen split behind.
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path | str = DEFAULT_PATH) -> "PreReg":
        raw = json.loads(Path(path).read_text())
        try:
            return cls(**raw)
        except TypeError as exc:
            raise ValueError(f"{path} is not a pre-registration file: {exc}") from exc


def prereg(
    units: list[Unit],
    *,
    context: str = "global",
    objective: str = "visit",
    min_effect: float = 0.01,
    seed: int = 0,
    test_frac: float = 0.5,
    force: bool = False,
    path: Path | str = DEFAULT_PATH,
) -> PreReg:
    """Draw and freeze a seeded train/test split, with the question being asked.

    Raises ``PreregExistsError`` if a pre-registration is already on disk, so a
    second run cannot quietly re-use the test set on a new candidate set.
    """
    path = Path(path)
    if path.exists() and not force:
        existing = PreReg.load(path)
        raise PreregExistsError(
            f"{path} already exists (seed {existing.seed}, "
            f"{len(existing.test_ids)} units held out). The test set is used "
            "once; pass force=True to re-split and re-use it."
        )
    if not 0 < test_frac < 1:
        raise ValueError(f"test_frac must be between 0 and 1, got {test_frac}")

    identifiers = [unit["identifier"] for unit in units]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("unit identifiers must be unique to be frozen by id")

    rng = np.random.default_rng(seed)
    order = rng.permutation(len(identifiers))
    n_test = int(round(len(identifiers) * test_frac))
    test_ids = sorted(identifiers[int(index)] for index in order[:n_test])
    train_ids = sorted(identifiers[int(index)] for index in order[n_test:])

    frozen = PreReg(
        seed=seed,
        test_frac=test_frac,
        context=context,
        objective=objective,
        min_effect=min_effect,
        n_units=len(identifiers),
        train_ids=train_ids,
        test_ids=test_ids,
    )
    frozen.save(path)
    return frozen


def split_units(units: list[Unit], frozen: PreReg) -> tuple[list[Unit], list[Unit]]:
    """The frozen split, looked up by identifier (input order preserved)."""
    held_out = set(frozen.test_ids)
    train_units = [unit for unit in units if unit["identifier"] not in held_out]
    test_units = [unit for unit in units if unit["identifier"] in held_out]
    return train_units, test_units
```

```python
# src/condition/gate_a.py
"""Gate A: is the held-out gain real?

A candidate is a *complete* policy - every unit is served some arm - and its
value is estimated on units the search never saw, with inverse propensity
scoring over the arms Flagsmith actually logged. A subgroup effect alone is
never evidence: the comparison is always a whole policy against a whole
baseline.

This module owns the policy model and its matcher as well as the estimator,
because both the estimator and the candidate search need them and this is the
lower of the two: matching a condition is done by Flagsmith's own engine
matcher, never by a copy of it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Iterable, Literal, Sequence

import numpy as np
from flag_engine.segments.evaluator import MATCHERS_BY_OPERATOR
from typing_extensions import TypedDict

from condition.data import ARMS, TraitRecord, TraitValue, Unit, outcome_value

ARM_IDS: dict[str, int] = {arm: index for index, arm in enumerate(ARMS)}
NO_ARM = ARM_IDS["none"]


class Condition(TypedDict):
    """Exactly Flagsmith's segment condition shape."""

    property: str
    operator: str
    value: str


class Rule(TypedDict):
    """One policy branch: DNF - matches if ANY inner list has ALL conditions true."""

    name: str
    any_of: list[list[Condition]]
    variant: str


class Policy(TypedDict):
    """A complete policy: first matching rule wins, else ``default``."""

    name: str
    source: str
    rules: list[Rule]
    default: str


Verdict = Literal["PASS", "REFUSED", "NOT_ENOUGH_DATA", "BASELINE"]
"""``BASELINE`` is not a judgement: it marks the reference policies every
candidate is measured against, which are never PASS or REFUSED themselves."""


def condition_matches(condition: Condition, traits: TraitRecord) -> bool:
    """One condition against one unit's traits, compared by Flagsmith's engine.

    The comparison is the engine's own matcher table, not a re-implementation,
    so a condition means here exactly what it means when Flagsmith serves it.
    Operators the engine handles outside that table (``IN``, ``IS_SET``, ...)
    are not generated as candidates and read as no match; neither does a
    missing trait ever match.
    """
    matcher = MATCHERS_BY_OPERATOR.get(condition["operator"])  # type: ignore[arg-type]
    if matcher is None:
        return False
    value = traits.get(condition["property"])
    if value is None:
        return False
    return bool(matcher(condition["value"], value))


def rule_matches(rule: Rule, traits: TraitRecord) -> bool:
    return any(
        all(condition_matches(condition, traits) for condition in clause)
        for clause in rule["any_of"]
    )


class UnitGroups:
    """A unit set collapsed to its distinct trait combinations.

    Matching is per combination, not per unit, so a rule is evaluated once per
    combination and its mask fanned back out. Condition masks are cached: the
    search evaluates hundreds of overlapping rules over the same handful of
    conditions.
    """

    def __init__(self, units: Sequence[Unit]) -> None:
        self.units = units
        self.n = len(units)
        groups: dict[tuple[tuple[str, TraitValue], ...], list[int]] = {}
        for index, unit in enumerate(units):
            groups.setdefault(tuple(sorted(unit["traits"].items())), []).append(index)
        self._group_traits = [dict(key) for key in groups]
        self._group_members = [
            np.asarray(members, dtype=np.intp) for members in groups.values()
        ]
        self._group_of_unit = np.empty(self.n, dtype=np.intp)
        for group, members in enumerate(self._group_members):
            self._group_of_unit[members] = group
        self._condition_masks: dict[tuple[str, str, str], np.ndarray] = {}

    def condition_mask(self, condition: Condition) -> np.ndarray:
        """Which units satisfy one condition, under Flagsmith's comparison."""
        key = (condition["property"], condition["operator"], condition["value"])
        if key not in self._condition_masks:
            group_mask = np.fromiter(
                (condition_matches(condition, traits) for traits in self._group_traits),
                dtype=bool,
                count=len(self._group_traits),
            )
            self._condition_masks[key] = group_mask[self._group_of_unit]
        return self._condition_masks[key]

    def rule_mask(self, rule: Rule) -> np.ndarray:
        mask = np.zeros(self.n, dtype=bool)
        for clause in rule["any_of"]:
            clause_mask = np.ones(self.n, dtype=bool)
            for condition in clause:
                clause_mask &= self.condition_mask(condition)
            mask |= clause_mask
        return mask

    def policy_arms(self, policy: Policy) -> np.ndarray:
        """The arm id the policy serves each unit."""
        assigned = np.full(self.n, -1, dtype=np.intp)
        for rule in policy["rules"]:
            unassigned = assigned < 0
            if not unassigned.any():
                break
            assigned[self.rule_mask(rule) & unassigned] = ARM_IDS[rule["variant"]]
        assigned[assigned < 0] = ARM_IDS[policy["default"]]
        return assigned


def policy_arm_ids(policy: Policy, units: Sequence[Unit]) -> np.ndarray:
    return UnitGroups(units).policy_arms(policy)


def arm_ids(units: Sequence[Unit]) -> np.ndarray:
    return np.fromiter(
        (ARM_IDS[unit["arm"]] for unit in units), dtype=np.intp, count=len(units)
    )


def propensities(units: Sequence[Unit]) -> np.ndarray:
    return np.fromiter(
        (unit["propensity"] for unit in units), dtype=float, count=len(units)
    )


def outcome_values(units: Sequence[Unit], outcome: str) -> np.ndarray:
    return np.fromiter(
        (outcome_value(unit, outcome) for unit in units), dtype=float, count=len(units)
    )


@dataclass(frozen=True)
class Objective:
    outcome: str
    cost: float = 0.0

    def __str__(self) -> str:
        return self.outcome if not self.cost else f"{self.outcome} - {self.cost:g}*sent"


_OBJECTIVE_PATTERN = re.compile(
    r"^\s*(?P<outcome>visit|conversion|spend)\s*"
    r"(?:-\s*(?P<cost>[0-9.]+)\s*\*\s*sent\s*)?$"
)


def parse_objective(spec: str) -> Objective:
    match = _OBJECTIVE_PATTERN.match(spec)
    if not match:
        raise ValueError(
            f"unsupported objective {spec!r} "
            "(want visit, conversion, spend, or e.g. 'visit - 0.02*sent')"
        )
    return Objective(outcome=match["outcome"], cost=float(match["cost"] or 0.0))


def _objective(objective: str | Objective) -> Objective:
    return parse_objective(objective) if isinstance(objective, str) else objective


@dataclass(frozen=True)
class Estimate:
    """A policy's value on a unit set. ``score.mean()`` is ``value``."""

    value: float
    snips: float
    n_matched: int
    sent_rate: float
    score: np.ndarray


def estimate_policy(
    policy: Policy,
    units: Sequence[Unit],
    objective: str | Objective = "visit",
    *,
    groups: UnitGroups | None = None,
) -> Estimate:
    """IPS value of serving ``policy``'s arms, estimated on ``units``.

    The outcome term goes through IPS (each matched unit counts 1/e times).
    The send cost is a known function of the policy, so it is subtracted
    exactly, over all units and unweighted, rather than estimated through IPS -
    which is both unbiased and lower variance than weighting it.

    ``snips`` is the self-normalised ratio estimator: biased, but it keeps its
    scale when the matched sample is small or the propensities are uneven.
    """
    parsed = _objective(objective)
    groups = groups or UnitGroups(units)
    served = groups.policy_arms(policy)
    logged = arm_ids(units)
    propensity = propensities(units)
    outcome = outcome_values(units, parsed.outcome)

    matched = served == logged
    weights = np.where(matched, 1.0 / propensity, 0.0)
    sent = (served != NO_ARM).astype(float)
    score = weights * outcome - parsed.cost * sent

    weighted_outcome = float((weights * outcome).sum())
    total_weight = float(weights.sum())
    return Estimate(
        value=float(score.mean()),
        snips=(
            weighted_outcome / total_weight - parsed.cost * float(sent.mean())
            if total_weight
            else 0.0
        ),
        n_matched=int(matched.sum()),
        sent_rate=float(sent.mean()),
        score=score,
    )


def arm_values(
    units: Sequence[Unit],
    mask: np.ndarray,
    objective: str | Objective = "visit",
) -> dict[str, float]:
    """IPS value of serving each arm to just the units in ``mask``.

    This is what picks a rule's arm: the best arm *within* the population the
    rule matches, never the best arm overall.
    """
    parsed = _objective(objective)
    logged = arm_ids(units)
    propensity = propensities(units)
    outcome = outcome_values(units, parsed.outcome)
    size = int(mask.sum())
    values: dict[str, float] = {}
    for arm, arm_id in ARM_IDS.items():
        matched = mask & (logged == arm_id)
        estimated = (
            float((outcome[matched] / propensity[matched]).sum() / size)
            if size
            else 0.0
        )
        values[arm] = estimated - (0.0 if arm == "none" else parsed.cost)
    return values


@dataclass(frozen=True)
class Power:
    sufficient: bool
    n_matched: int
    n_required: int
    min_effect: float


Z_ALPHA = 1.959963984540054  # two-sided 5%
Z_POWER = 0.8416212335729143  # 80%


def required_units_per_arm(variance: float, min_effect: float) -> int:
    """The two-arm normal approximation, used only as a floor.

    ``n = (z_a + z_b)^2 * 2 * var / delta^2``; for a binary outcome ``var`` is
    ``p(1-p)``, giving the familiar ``16 p(1-p) / delta^2``. The real design has
    more arms and IPS variance, so this under-estimates - which is the safe
    direction for calling something NOT_ENOUGH_DATA.
    """
    if min_effect <= 0:
        return 0
    return math.ceil((Z_ALPHA + Z_POWER) ** 2 * 2 * variance / min_effect**2)


def check_power(
    units: Sequence[Unit],
    served: np.ndarray,
    objective: str | Objective,
    min_effect: float,
) -> Power:
    """Can this sample resolve an effect of ``min_effect``?

    Counts the units that actually contribute to each arm the policy serves -
    the matched ones - and takes the weakest, since a policy is only as good as
    its thinnest arm.
    """
    parsed = _objective(objective)
    logged = arm_ids(units)
    matched = served == logged
    if not min_effect:
        return Power(sufficient=True, n_matched=int(matched.sum()), n_required=0, min_effect=0.0)
    per_arm = [
        int(((served == arm) & (logged == arm)).sum()) for arm in np.unique(served)
    ]
    n_matched = min(per_arm) if per_arm else 0
    outcome = outcome_values(units, parsed.outcome)
    variance = (
        float(outcome[matched].var(ddof=1))
        if int(matched.sum()) > 1
        else float(outcome.var())
    )
    n_required = required_units_per_arm(variance, min_effect)
    return Power(
        sufficient=n_matched >= n_required,
        n_matched=n_matched,
        n_required=n_required,
        min_effect=min_effect,
    )


class PairedBootstrap:
    """Paired bootstrap over units, drawn as a multinomial over the distinct
    values of the per-unit difference.

    Resampling units with replacement depends on each unit only through its
    difference value, so drawing multinomial counts over those distinct values
    is the *same* distribution as resampling indices - and it is exact, cheap
    and memory-light however many units there are.
    """

    def __init__(self, *, n_boot: int = 1000, seed: int = 0) -> None:
        self.n_boot = n_boot
        self.seed = seed

    def means(self, per_unit: np.ndarray) -> np.ndarray:
        values, counts = np.unique(per_unit, return_counts=True)
        rng = np.random.default_rng(self.seed)
        draws = rng.multinomial(
            int(counts.sum()), counts.astype(float) / counts.sum(), size=self.n_boot
        )
        return np.asarray(draws, dtype=float) @ values.astype(float) / counts.sum()


@dataclass(frozen=True)
class Comparison:
    baseline: str
    baseline_value: float
    diff: float
    ci_low: float
    ci_high: float
    p_value: float


def compare(
    candidate: Estimate,
    baseline: Estimate,
    *,
    baseline_name: str,
    bootstrap: PairedBootstrap,
) -> Comparison:
    """Paired bootstrap of (candidate - baseline), one-sided p-value for > 0."""
    means = bootstrap.means(candidate.score - baseline.score)
    return Comparison(
        baseline=baseline_name,
        baseline_value=baseline.value,
        diff=candidate.value - baseline.value,
        ci_low=float(np.percentile(means, 2.5)),
        ci_high=float(np.percentile(means, 97.5)),
        p_value=(1 + int((means <= 0).sum())) / (means.size + 1),
    )


@dataclass(frozen=True)
class HolmResult:
    threshold: float
    rejected: bool


def holm(p_values: dict[str, float], alpha: float = 0.05) -> dict[str, HolmResult]:
    """Holm's step-down correction: the family-wise error rate stays at alpha
    however many candidates the search produced - which is what makes a
    searched-for winner admissible at all.
    """
    ordered = sorted(p_values.items(), key=lambda item: (item[1], item[0]))
    results: dict[str, HolmResult] = {}
    rejecting = True
    total = len(ordered)
    for rank, (name, p_value) in enumerate(ordered):
        threshold = alpha / (total - rank)
        rejected = rejecting and p_value <= threshold
        rejecting = rejected  # step down stops at the first failure
        results[name] = HolmResult(threshold=threshold, rejected=rejected)
    return results


def _power_dict(power: Power) -> dict[str, object]:
    return {
        "sufficient": power.sufficient,
        "n_matched": power.n_matched,
        "n_required": power.n_required,
        "min_effect": power.min_effect,
    }


def evaluate_policy(
    policy: Policy,
    test_units: Sequence[Unit],
    baseline_policies: Sequence[Policy] = (),
    objective: str | Objective = "visit",
    *,
    min_effect: float = 0.0,
    n_boot: int = 1000,
    seed: int = 0,
) -> dict[str, object]:
    """One policy's held-out value, its CI against each baseline, and its power.

    ``ci`` is the interval of the difference against the strongest baseline -
    the one with the highest estimated value, not the most convenient one.
    """
    parsed = _objective(objective)
    groups = UnitGroups(test_units)
    estimate = estimate_policy(policy, test_units, parsed, groups=groups)
    bootstrap = PairedBootstrap(n_boot=n_boot, seed=seed)

    comparisons: dict[str, Comparison] = {}
    for baseline in baseline_policies:
        baseline_estimate = estimate_policy(baseline, test_units, parsed, groups=groups)
        comparisons[baseline["name"]] = compare(
            estimate, baseline_estimate, baseline_name=baseline["name"], bootstrap=bootstrap
        )
    strongest = max(comparisons.values(), key=lambda c: c.baseline_value, default=None)
    power = check_power(test_units, groups.policy_arms(policy), parsed, min_effect)

    return {
        "value": estimate.value,
        "snips": estimate.snips,
        "n_matched": estimate.n_matched,
        "ci": (
            {"low": strongest.ci_low, "high": strongest.ci_high} if strongest else None
        ),
        "vs_baseline": {
            name: {
                "diff": c.diff,
                "ci_low": c.ci_low,
                "ci_high": c.ci_high,
                "p_value": c.p_value,
            }
            for name, c in comparisons.items()
        },
        "power": _power_dict(power),
    }


def run_gate_a(
    policies: Sequence[Policy],
    *,
    train_units: Sequence[Unit],
    test_units: Sequence[Unit],
    objective: str | Objective = "visit",
    min_effect: float = 0.0,
    alpha: float = 0.05,
    n_boot: int = 1000,
    seed: int = 0,
) -> dict[str, object]:
    """The report card's Gate A: one row per policy, Holm across candidates.

    Each candidate is compared against the *strongest* baseline on the test set
    (one hypothesis per candidate, so Holm's family is the candidate set), and
    an in-sample value is carried along purely for contrast.
    """
    parsed = _objective(objective)
    test_groups = UnitGroups(test_units)
    train_groups = UnitGroups(train_units)
    estimates = {
        policy["name"]: estimate_policy(policy, test_units, parsed, groups=test_groups)
        for policy in policies
    }
    in_sample = {
        policy["name"]: estimate_policy(
            policy, train_units, parsed, groups=train_groups
        ).value
        for policy in policies
    }

    baseline_names = [p["name"] for p in policies if p["source"] == "baseline"]
    if not baseline_names:
        raise ValueError("at least one baseline policy is required")
    best_baseline = max(baseline_names, key=lambda name: estimates[name].value)

    bootstrap = PairedBootstrap(n_boot=n_boot, seed=seed)
    comparisons = {
        policy["name"]: compare(
            estimates[policy["name"]],
            estimates[best_baseline],
            baseline_name=best_baseline,
            bootstrap=bootstrap,
        )
        for policy in policies
        if policy["source"] != "baseline"
    }
    corrections = holm({name: c.p_value for name, c in comparisons.items()}, alpha)

    rows: list[dict[str, object]] = []
    for policy in policies:
        name = policy["name"]
        estimate = estimates[name]
        power = check_power(
            test_units, test_groups.policy_arms(policy), parsed, min_effect
        )
        row: dict[str, object] = {
            "candidate": name,
            "source": policy["source"],
            "gate_a": {
                "value": estimate.value,
                "snips": estimate.snips,
                "in_sample_value": in_sample[name],
                "n_matched": estimate.n_matched,
                "sent_rate": estimate.sent_rate,
                "power": _power_dict(power),
            },
            "gate_b": None,
        }
        if policy["source"] == "baseline":
            row["verdict"] = "BASELINE"
            row["reason"] = "reference policy"
        else:
            comparison = comparisons[name]
            correction = corrections[name]
            row["gate_a"].update(  # type: ignore[union-attr]
                {
                    "vs_baseline": {
                        "name": comparison.baseline,
                        "value": comparison.baseline_value,
                        "diff": comparison.diff,
                        "ci_low": comparison.ci_low,
                        "ci_high": comparison.ci_high,
                        "p_value": comparison.p_value,
                        "holm_threshold": correction.threshold,
                        "holm_rejected": correction.rejected,
                    }
                }
            )
            numbers = (
                f"{comparison.diff:+.4f} vs {comparison.baseline} "
                f"(95% CI {comparison.ci_low:+.4f}..{comparison.ci_high:+.4f}), "
                f"p={comparison.p_value:.4f}"
            )
            if not power.sufficient:
                row["verdict"] = "NOT_ENOUGH_DATA"
                row["reason"] = (
                    f"needs {power.n_required} matched units per arm to resolve "
                    f"a {min_effect:g} effect; the weakest arm has {power.n_matched}"
                )
            elif correction.rejected and comparison.ci_low > 0:
                row["verdict"] = "PASS"
                row["reason"] = f"{numbers} <= Holm {correction.threshold:.4f}"
            else:
                row["verdict"] = "REFUSED"
                row["reason"] = f"{numbers} > Holm {correction.threshold:.4f}"
        rows.append(row)

    return {
        "objective": str(parsed),
        "alpha": alpha,
        "n_boot": n_boot,
        "baseline": best_baseline,
        "rows": rows,
    }
```

```python
# src/condition/candidates.py
"""Candidate policies, generated from train units only.

Two sources, one gate. A greedy search over the rule shapes Flagsmith itself
can express - a decision list of AND-ed conditions, each rule handing its
population the arm that pays best *there* - plus one deliberately overfit
policy, kept so the report can put its in-sample win next to its held-out loss.

Nothing here sees the test units, and nothing here decides anything a human
reads as a verdict: gate A does that.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np

from condition.data import ARMS, TraitValue, Unit
from condition.gate_a import (
    ARM_IDS,
    Condition,
    Objective,
    Policy,
    Rule,
    UnitGroups,
    arm_ids,
    arm_values,
    outcome_values,
    parse_objective,
    propensities,
)

CONTEXT_ARMS: dict[str, tuple[str, ...]] = {
    "global": ARMS,
    # "Given we're running the Women's campaign anyway, who should get it?"
    # is a different decision, not a different estimator.
    "womens_campaign": ("womens", "none"),
}

_OPERATOR_LABELS = {
    "EQUAL": "==",
    "GREATER_THAN_INCLUSIVE": ">=",
    "LESS_THAN_INCLUSIVE": "<=",
}


@dataclass(frozen=True)
class SearchConfig:
    list_lengths: tuple[int, ...] = (1, 2, 3)
    max_conditions_per_rule: int = 2
    min_rule_units: int = 250
    numeric_cuts: int = 3
    max_categorical_values: int = 8
    fine_cell_traits: tuple[str, ...] = (
        "mens",
        "womens",
        "history_segment",
        "zip_code",
        "channel",
        "newbie",
    )
    fine_cell_min_units: int = 100


DEFAULT_CONFIG = SearchConfig()


def arms_for(context: str) -> tuple[str, ...]:
    try:
        return CONTEXT_ARMS[context]
    except KeyError:
        raise ValueError(
            f"unknown context {context!r} (known: {', '.join(CONTEXT_ARMS)})"
        ) from None


def generate_candidates(
    train_units: Sequence[Unit],
    *,
    context: str = "global",
    objective: str | Objective = "visit",
    config: SearchConfig = DEFAULT_CONFIG,
) -> list[Policy]:
    """Every candidate policy for one question, from train units alone."""
    arms = arms_for(context)
    groups = UnitGroups(train_units)
    policies = _baseline_policies(arms)
    policies.extend(_greedy_policies(groups, arms, objective=objective, config=config))
    policies.append(_fine_cell_policy(groups, arms, objective=objective, config=config))
    return policies


def _baseline_policies(arms: Sequence[str]) -> list[Policy]:
    return [
        Policy(name=f"{arm} for everyone", source="baseline", rules=[], default=arm)
        for arm in arms
    ]


def _trait_columns(units: Sequence[Unit]) -> dict[str, list[TraitValue | None]]:
    names = sorted({name for unit in units for name in unit["traits"]})
    return {name: [unit["traits"].get(name) for unit in units] for name in names}


def _conditions_for_trait(
    name: str,
    column: list[TraitValue | None],
    config: SearchConfig,
) -> Iterable[Condition]:
    present = [value for value in column if value is not None]
    if not present:
        return
    if all(isinstance(value, bool) for value in present):
        # Booleans compare through EQUAL only: the engine casts "true"/"false"
        # to a bool, and IN never casts at all, so a bool in an IN is a trap.
        yield Condition(property=name, operator="EQUAL", value="true")
        yield Condition(property=name, operator="EQUAL", value="false")
        return
    if all(isinstance(value, (int, float)) for value in present):
        integral = all(isinstance(value, int) for value in present)
        numeric = np.asarray(present, dtype=float)
        cuts = np.quantile(numeric, np.linspace(0, 1, config.numeric_cuts + 2)[1:-1])
        seen: set[str] = set()
        for cut in cuts:
            # An int trait casts the condition value with int(), which raises on
            # "2.5" and silently matches nobody - so round for integral traits.
            value = str(int(round(cut))) if integral else f"{float(cut):g}"
            if value in seen:
                continue
            seen.add(value)
            yield Condition(property=name, operator="GREATER_THAN_INCLUSIVE", value=value)
        return
    distinct = sorted({str(value) for value in present})
    if len(distinct) <= config.max_categorical_values:
        for value in distinct:
            yield Condition(property=name, operator="EQUAL", value=value)


def _atomic_conditions(
    groups: UnitGroups, config: SearchConfig
) -> list[Condition]:
    columns = _trait_columns(groups.units)
    conditions: dict[tuple[str, str, str], Condition] = {}
    for name in sorted(columns):
        for condition in _conditions_for_trait(name, columns[name], config):
            key = (condition["property"], condition["operator"], condition["value"])
            conditions[key] = condition
    return list(conditions.values())


def _canonical(conditions: Sequence[Condition]) -> list[Condition]:
    return sorted(conditions, key=lambda c: (c["property"], c["operator"], c["value"]))


def _rule_shapes(
    conditions: Sequence[Condition], max_conditions: int
) -> list[list[Condition]]:
    shapes: list[list[Condition]] = [[condition] for condition in conditions]
    if max_conditions >= 2:
        for index, first in enumerate(conditions):
            for second in conditions[index + 1 :]:
                if first["property"] == second["property"]:
                    continue
                shapes.append(_canonical([first, second]))
    return shapes


def _clause_mask(groups: UnitGroups, conditions: Sequence[Condition]) -> np.ndarray:
    mask = np.ones(groups.n, dtype=bool)
    for condition in conditions:
        mask &= groups.condition_mask(condition)
    return mask


def _rule_label(arm: str, conditions: Sequence[Condition]) -> str:
    rendered = " AND ".join(
        f"{c['property']} {_OPERATOR_LABELS.get(c['operator'], c['operator'])} {c['value']}"
        for c in conditions
    )
    return f"{rendered} -> {arm}"


def _greedy_policies(
    groups: UnitGroups,
    arms: Sequence[str],
    *,
    objective: str | Objective,
    config: SearchConfig,
) -> list[Policy]:
    """Nested greedy decision lists: each step adds the rule that lifts the whole
    policy's train IPS the most, and the prefixes are emitted as candidates."""
    parsed = parse_objective(objective) if isinstance(objective, str) else objective
    units = groups.units
    logged = arm_ids(units)
    propensity = propensities(units)
    outcome = outcome_values(units, parsed.outcome)
    weighted = np.stack(
        [
            np.where(logged == ARM_IDS[arm], outcome / propensity, 0.0)
            for arm in arms
        ]
    )
    cost = np.array([0.0 if arm == "none" else parsed.cost for arm in arms])

    shapes = _rule_shapes(_atomic_conditions(groups, config), config.max_conditions_per_rule)
    masks = [_clause_mask(groups, shape) for shape in shapes]

    default = int(np.argmax(weighted.sum(axis=1) / groups.n - cost))
    policies: list[Policy] = []
    rules: list[Rule] = []
    covered = np.zeros(groups.n, dtype=bool)
    prefix = 0.0
    for step in range(max(config.list_lengths)):
        current = prefix + float(weighted[default, ~covered].sum())
        best: tuple[float, int, list[Condition], np.ndarray] | None = None
        for shape, mask in zip(shapes, masks):
            available = mask & ~covered
            size = int(available.sum())
            if size < config.min_rule_units:
                continue
            values = weighted[:, available].sum(axis=1) / size - cost
            arm = int(np.argmax(values))
            remaining = ~covered & ~available
            total = (
                prefix
                + float(weighted[arm, available].sum())
                + float(weighted[default, remaining].sum())
            )
            if best is None or total > best[0]:
                best = (total, arm, shape, available)
        if best is None or best[0] <= current:
            break
        total, arm, shape, available = best
        rules.append(
            Rule(
                name=_rule_label(arms[arm], shape),
                any_of=[shape],
                variant=arms[arm],
            )
        )
        covered |= available
        prefix += float(weighted[arm, available].sum())
        if step + 1 in config.list_lengths:
            policies.append(
                Policy(
                    name=f"greedy-{len(rules)}: " + "; ".join(r["name"] for r in rules),
                    source="search",
                    rules=list(rules),
                    default=arms[default],
                )
            )
        if covered.all():
            break
    return policies


def _cell_condition(name: str, value: TraitValue) -> Condition:
    if isinstance(value, bool):
        return Condition(property=name, operator="EQUAL", value="true" if value else "false")
    return Condition(property=name, operator="EQUAL", value=str(value))


def _fine_cell_policy(
    groups: UnitGroups,
    arms: Sequence[str],
    *,
    objective: str | Objective,
    config: SearchConfig,
) -> Policy:
    """The overfit control: one rule per fine cell, each served its best train arm.

    Every cell is its own rule, so this is the policy a naive "let the data
    decide every combination" search produces - and the one the held-out set
    is there to refuse.
    """
    units = groups.units
    everyone = np.ones(groups.n, dtype=bool)
    overall = arm_values(units, everyone, objective)
    default = max(arms, key=lambda arm: overall[arm])

    cells: dict[tuple[TraitValue | None, ...], list[int]] = {}
    for index, unit in enumerate(units):
        key = tuple(unit["traits"].get(name) for name in config.fine_cell_traits)
        cells.setdefault(key, []).append(index)

    sized: list[tuple[int, Rule]] = []
    for key, members in cells.items():
        if len(members) < config.fine_cell_min_units:
            continue
        mask = np.zeros(groups.n, dtype=bool)
        mask[members] = True
        values = arm_values(units, mask, objective)
        best = max(arms, key=lambda arm: values[arm])
        if best == default:
            continue
        conditions = [
            _cell_condition(name, value)
            for name, value in zip(config.fine_cell_traits, key)
            if value is not None
        ]
        if conditions:
            sized.append(
                (
                    len(members),
                    Rule(name=f"cell of {len(members)} units", any_of=[conditions], variant=best),
                )
            )
    sized.sort(key=lambda pair: -pair[0])
    return Policy(
        name=f"fine-cell: {len(sized)} of {len(cells)} cells (overfit)",
        source="search",
        rules=[rule for _, rule in sized],
        default=default,
    )
```

```python
# tests/test_gate_a.py
"""Gate A against the real Hillstrom experiment.

Needs ``data/hillstrom.csv`` (see the README); without it the checks skip
rather than fail, so a fresh checkout still runs the rest of the suite green.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from condition import candidates, data, gate_a

HILLSTROM = Path("data/hillstrom.csv")

pytestmark = pytest.mark.skipif(
    not HILLSTROM.exists(), reason=f"{HILLSTROM} is not present"
)


@pytest.fixture(scope="module")
def units() -> list[data.Unit]:
    return data.load_hillstrom(HILLSTROM)


@pytest.fixture(scope="module")
def split(units: list[data.Unit], tmp_path_factory: pytest.TempPathFactory):
    path = tmp_path_factory.mktemp("run") / "prereg.json"
    from condition.prereg import prereg, split_units

    frozen = prereg(
        units,
        seed=7,
        test_frac=0.5,
        context="global",
        objective="visit",
        min_effect=0.03,
        path=path,
    )
    return split_units(units, frozen)


def _targeted(
    *,
    variant: str,
    default: str,
    name: str = "",
    property: str = "womens",
    value: str = "true",
) -> gate_a.Policy:
    return gate_a.Policy(
        name=name or f"{property} == {value} -> {variant}, else {default}",
        source="search",
        rules=[
            gate_a.Rule(
                name=f"{property} == {value}",
                any_of=[
                    [
                        gate_a.Condition(
                            property=property, operator="EQUAL", value=value
                        )
                    ]
                ],
                variant=variant,
            )
        ],
        default=default,
    )


def _row(report: dict, name: str) -> dict:
    return next(row for row in report["rows"] if row["candidate"] == name)


def test_full_data_values(units: list[data.Unit]) -> None:
    """PLAN.md §2.1's measured visit rates, reproduced through IPS at 1/3."""
    everyone = {
        arm: gate_a.Policy(name=arm, source="baseline", rules=[], default=arm)
        for arm in data.ARMS
    }

    assert gate_a.estimate_policy(everyone["mens"], units).value == pytest.approx(
        0.1828, abs=0.0005
    )
    assert gate_a.estimate_policy(everyone["womens"], units).value == pytest.approx(
        0.1514, abs=0.0005
    )

    targeted = _targeted(variant="womens", default="mens")
    assert gate_a.estimate_policy(targeted, units).value == pytest.approx(
        0.1776, abs=0.0005
    )


def test_fine_cell_policy_overfits(split) -> None:
    """The fine-cell policy's in-sample win is mostly not there held out."""
    train, test = split
    policies = candidates.generate_candidates(train, context="global")
    fine = next(p for p in policies if p["name"].startswith("fine-cell"))
    baseline = next(p for p in policies if p["name"] == "mens for everyone")

    train_gain = (
        gate_a.estimate_policy(fine, train).value
        - gate_a.estimate_policy(baseline, train).value
    )
    test_gain = (
        gate_a.estimate_policy(fine, test).value
        - gate_a.estimate_policy(baseline, test).value
    )

    assert train_gain > 0.01, f"the overfit policy barely won in sample ({train_gain:+.4f})"
    assert test_gain < train_gain / 2, (
        f"held-out gain {test_gain:+.4f} should be far below the in-sample "
        f"{train_gain:+.4f}"
    )


@pytest.mark.parametrize("cost", [0.02, 0.05])
def test_womens_campaign_targeting(split, cost: float) -> None:
    """Within the Women's campaign, target the Women's email at past women's
    buyers and send nothing otherwise.

    At 0.02 a send the saved sends and the CI are the same size, so a refusal
    would be honest - what must hold at any cost is that the targeted policy
    estimates above the best baseline, and that a refusal is a CI crossing
    zero rather than a power failure. At 0.05 the saving dominates and PASS
    must hold.
    """
    train, test = split
    objective = f"visit - {cost}*sent"
    targeted = _targeted(
        variant="womens",
        default="none",
        name="women buyers get the Women's email, everyone else nothing",
    )
    policies = [
        *candidates.generate_candidates(
            train, context="womens_campaign", objective=objective
        ),
        targeted,
    ]

    report = gate_a.run_gate_a(
        policies,
        train_units=train,
        test_units=test,
        objective=objective,
        min_effect=0.03,
        seed=7,
    )

    row = _row(report, targeted["name"])
    best_baseline = max(
        r["gate_a"]["value"] for r in report["rows"] if r["verdict"] == "BASELINE"
    )
    assert row["gate_a"]["value"] > best_baseline

    if cost == 0.05:
        assert row["verdict"] == "PASS", row["reason"]
        assert row["gate_a"]["vs_baseline"]["ci_low"] > 0
        return

    assert row["verdict"] != "NOT_ENOUGH_DATA", row["reason"]
    if row["verdict"] == "REFUSED":
        comparison = row["gate_a"]["vs_baseline"]
        assert comparison["ci_low"] <= 0 < comparison["ci_high"], row["reason"]


def test_small_effect_is_not_enough_data(split) -> None:
    """A 0.1% effect needs ~20x this sample: the honest verdict is not a refusal
    dressed up as a judgement."""
    train, test = split
    policy = _targeted(variant="womens", default="none")

    report = gate_a.run_gate_a(
        [policy, *_baselines_for("womens_campaign")],
        train_units=train,
        test_units=test,
        objective="visit",
        min_effect=0.001,
        seed=7,
    )

    row = _row(report, policy["name"])
    assert row["verdict"] == "NOT_ENOUGH_DATA"
    assert str(row["gate_a"]["power"]["n_required"]) in row["reason"]


def _baselines_for(context: str) -> list[gate_a.Policy]:
    return [
        gate_a.Policy(name=f"{arm} for everyone", source="baseline", rules=[], default=arm)
        for arm in candidates.arms_for(context)
    ]
```