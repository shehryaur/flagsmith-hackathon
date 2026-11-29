"""Candidate policies for one declared context, generated from TRAIN units only.

Sources (all go through the same Gate A, none has a privileged path):

* ``baseline`` - each arm of the context served to everyone (the references every candidate
  must beat).
* ``search`` - greedy decision lists in Flagsmith's own shape (ordered overrides, first match
  wins, each rule an AND of <= 2 conditions): each step adds the rule that raises the whole
  policy's train objective most; prefixes of length 1..3 are emitted. Plus one deliberately
  **overfit fine-cell policy** (one rule per trait cell, each served its best train arm) so the
  report shows a big in-sample win next to its held-out result.
* ``human`` - the hypotheses written in PLAN §2.1 before this run. They were formed on the
  full dataset (not blind to this test split); labelled so in ``rationale``.

Conditions use only operators/values that mean the same thing everywhere: booleans via
``EQUAL "true"/"false"`` (never ``IN``: the engine does not cast bools for IN), numbers via
``>=`` with integral cut points for int traits, strings via ``EQUAL``.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from condition.data import CONTROL
from condition.gate_a import UnitIndex
from condition.prereg import Context
from condition.types import Condition, Policy, Rule, Unit

_OPS = {"EQUAL": "==", "GREATER_THAN_INCLUSIVE": ">=", "LESS_THAN": "<"}


@dataclass(frozen=True)
class SearchConfig:
    max_rules: int = 3
    max_conditions: int = 2
    min_rule_units: int = 500  # train units a rule must newly cover
    numeric_cuts: int = 4
    max_categories: int = 12
    fine_cell_traits: tuple[str, ...] = ("history_segment", "zip_code", "channel", "mens", "womens", "newbie")
    fine_cell_min_units: int = 30


DEFAULT = SearchConfig()


def cond(prop: str, op: str, value: str) -> Condition:
    return Condition(property=prop, operator=op, value=value)


def label(conds: Sequence[Condition]) -> str:
    return " AND ".join(f"{c['property']} {_OPS.get(c['operator'], c['operator'])} {c['value']}" for c in conds)


def baselines(ctx: Context) -> list[Policy]:
    return [Policy(name=f"all {a}", source="baseline", rules=[], default=a) for a in ctx.arms]


def human_hypotheses(ctx: Context) -> list[Policy]:
    w = [cond("womens", "EQUAL", "true")]
    m = [cond("mens", "EQUAL", "true")]
    note = "PLAN §2.1 hypothesis, formed on the full dataset before this run (not blind to the test split)"
    if set(ctx.arms) >= {"mens", "womens"}:
        return [
            Policy(name="womens buyers -> womens, else mens", source="human", default="mens",
                   rules=[Rule(name="womens == true", any_of=[w], variant="womens")], rationale=note),
            Policy(name="mens buyers -> mens, else womens", source="human", default="womens",
                   rules=[Rule(name="mens == true", any_of=[m], variant="mens")], rationale=note),
        ]
    if set(ctx.arms) == {"womens", CONTROL}:
        return [Policy(name="womens buyers -> womens, else control", source="human", default=CONTROL,
                       rules=[Rule(name="womens == true", any_of=[w], variant="womens")], rationale=note)]
    return []


def atomic_conditions(index: UnitIndex, config: SearchConfig = DEFAULT) -> list[Condition]:
    props = sorted({k for u in index.units for k in u["traits"]})
    out: list[Condition] = []
    for p in props:
        vals, _ = index.column(p)
        present = [v for v in vals if v is not None]
        if not present:
            continue
        if all(isinstance(v, bool) for v in present):
            out += [cond(p, "EQUAL", "true"), cond(p, "EQUAL", "false")]
        elif all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in present):
            col = np.array([u["traits"][p] for u in index.units if u["traits"].get(p) is not None], float)
            integral = all(isinstance(v, int) for v in present)
            cuts = np.quantile(col, np.linspace(0, 1, config.numeric_cuts + 2)[1:-1])
            seen: set[str] = set()
            for c in cuts:
                v = str(int(np.rint(c))) if integral else f"{round(float(c), 2):g}"
                if v not in seen:
                    seen.add(v)
                    out += [cond(p, "GREATER_THAN_INCLUSIVE", v), cond(p, "LESS_THAN", v)]
        else:
            distinct = sorted({str(v) for v in present})
            if len(distinct) <= config.max_categories:
                out += [cond(p, "EQUAL", v) for v in distinct]
    return out


def _arm_scores(index: UnitIndex, arms: Sequence[str], outcome: str, cost: float) -> np.ndarray:
    """(arms, n): per-unit IPS contribution of serving arm a, minus the known send cost."""
    units = index.units
    y = np.array([float(u["outcomes"][outcome]) for u in units])
    w = np.array([1.0 / u["propensity"] for u in units])
    logged = np.array([u["arm"] for u in units], dtype=object)
    return np.stack([np.where(logged == a, w * y, 0.0) - (0.0 if a == CONTROL else cost) for a in arms])


def greedy_policies(index: UnitIndex, ctx: Context, config: SearchConfig = DEFAULT) -> list[Policy]:
    arms = list(ctx.arms)
    score = _arm_scores(index, arms, ctx.outcome, ctx.cost_per_send)
    atoms = atomic_conditions(index, config)
    shapes: list[list[Condition]] = [[a] for a in atoms]
    if config.max_conditions >= 2:
        for i, a in enumerate(atoms):
            for b in atoms[i + 1:]:
                if a["property"] != b["property"]:
                    shapes.append([a, b])
    masks = [index.clause_mask(s) for s in shapes]
    default = int(np.argmax(score.sum(axis=1)))
    covered = np.zeros(index.n, dtype=bool)
    rules: list[Rule] = []
    out: list[Policy] = []
    for _step in range(config.max_rules):
        best = None
        for shape, m in zip(shapes, masks):
            avail = m & ~covered
            size = int(avail.sum())
            if size < config.min_rule_units:
                continue
            gains = score[:, avail].sum(axis=1) - score[default, avail].sum()
            a = int(np.argmax(gains))
            if gains[a] > 0 and (best is None or gains[a] > best[0]):
                best = (float(gains[a]), a, shape, avail)
        if best is None:
            break
        _, a, shape, avail = best
        rules.append(Rule(name=label(shape), any_of=[list(shape)], variant=arms[a]))
        covered |= avail
        name = "; ".join(f"{r['name']} -> {r['variant']}" for r in rules) + f"; else {arms[default]}"
        out.append(Policy(name=f"search: {name}", source="search", rules=list(rules), default=arms[default]))
    return out


def fine_cell_policy(index: UnitIndex, ctx: Context, config: SearchConfig = DEFAULT) -> Policy:
    """The overfit control: one rule per fine trait cell, served its best TRAIN arm."""
    arms = list(ctx.arms)
    score = _arm_scores(index, arms, ctx.outcome, ctx.cost_per_send)
    default = int(np.argmax(score.sum(axis=1)))
    cells: dict[tuple, list[int]] = {}
    for i, u in enumerate(index.units):
        cells.setdefault(tuple(u["traits"].get(t) for t in config.fine_cell_traits), []).append(i)
    rules: list[tuple[int, Rule]] = []
    for key, members in cells.items():
        if len(members) < config.fine_cell_min_units:
            continue
        s = score[:, members].sum(axis=1)
        a = int(np.argmax(s))
        if a == default or s[a] <= s[default]:
            continue
        conds = [cond(t, "EQUAL", ("true" if v else "false") if isinstance(v, bool) else str(v))
                 for t, v in zip(config.fine_cell_traits, key) if v is not None]
        rules.append((len(members), Rule(name=label(conds), any_of=[conds], variant=arms[a])))
    rules.sort(key=lambda x: (-x[0], x[1]["name"]))
    return Policy(name=f"fine-cell tree: {len(rules)} cells re-targeted of {len(cells)} (overfit control)",
                  source="search", rules=[r for _, r in rules], default=arms[default],
                  rationale="every trait cell gets its best in-sample arm; exists to show overfitting")


def generate_candidates(train_units: Sequence[Unit], ctx: Context, config: SearchConfig = DEFAULT) -> list[Policy]:
    """Baselines + human hypotheses + search, from train units only. Deterministic."""
    index = UnitIndex(train_units)
    pols = baselines(ctx) + human_hypotheses(ctx) + greedy_policies(index, ctx, config)
    pols.append(fine_cell_policy(index, ctx, config))
    # drop exact duplicates (same rules + default), keep first
    seen: set[str] = set()
    out: list[Policy] = []
    for p in pols:
        key = json.dumps([p["rules"], p["default"]], sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out
