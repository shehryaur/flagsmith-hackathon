"""Shared data types (docs/INTERFACES.md). Plain TypedDicts: everything is JSON-serialisable."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

type TraitValue = str | int | float | bool
type TraitRecord = dict[str, TraitValue]

PolicySource = Literal["search", "llm", "baseline", "human"]
VerdictName = Literal["PASS", "REFUSED", "BLOCKED", "NOT_ENOUGH_DATA", "BASELINE"]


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


class Condition(TypedDict):
    """Exactly Flagsmith's segment condition shape (value is always a string)."""

    property: str
    operator: str
    value: str


class Rule(TypedDict):
    """One policy branch, DNF: matches if ANY inner list has ALL conditions true."""

    name: str
    any_of: list[list[Condition]]
    variant: str


class Policy(TypedDict):
    """A complete policy: first matching rule wins (rule order = priority), else ``default``."""

    name: str
    source: PolicySource
    rules: list[Rule]
    default: str
    rationale: NotRequired[str]


class VerdictRow(TypedDict):
    candidate: str
    source: str
    gate_a: dict[str, Any]
    gate_b: dict[str, Any] | None
    verdict: VerdictName
    reason: str
