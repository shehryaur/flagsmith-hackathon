"""Candidate generation: train only, Flagsmith-safe condition shapes, deterministic."""

from __future__ import annotations

import pytest

from condition import candidates as cand
from condition.data import load_csv
from condition.prereg import CONTEXTS


@pytest.fixture(scope="module")
def train():
    return load_csv()[::2]


@pytest.fixture(scope="module")
def global_pols(train):
    return cand.generate_candidates(train, CONTEXTS["global"])


def _conditions(pols):
    for p in pols:
        for r in p["rules"]:
            for clause in r["any_of"]:
                yield from clause


def test_baselines_cover_every_arm(global_pols):
    b = [p for p in global_pols if p["source"] == "baseline"]
    assert sorted(p["default"] for p in b) == ["control", "mens", "womens"]
    assert all(not p["rules"] for p in b)


def test_contexts_restrict_arms(train):
    pols = cand.generate_candidates(train, CONTEXTS["womens_campaign"])
    arms = {p["default"] for p in pols} | {r["variant"] for p in pols for r in p["rules"]}
    assert arms <= {"womens", "control"}


def test_condition_shapes_are_flagsmith_safe(global_pols, train):
    types = {k: type(v) for k, v in train[0]["traits"].items()}
    for c in _conditions(global_pols):
        assert isinstance(c["value"], str)
        assert c["operator"] != "IN"
        if types[c["property"]] is bool:
            assert c["operator"] == "EQUAL" and c["value"] in ("true", "false")
        if types[c["property"]] is int:
            int(c["value"])  # int traits get integral cut points (int("2.5") would never match)


def test_complete_policies_with_unique_names(global_pols):
    names = [p["name"] for p in global_pols]
    assert len(names) == len(set(names))
    for p in global_pols:
        assert p["default"] in ("mens", "womens", "control")


def test_overfit_control_present(global_pols):
    fine = [p for p in global_pols if p["name"].startswith("fine-cell")]
    assert len(fine) == 1 and len(fine[0]["rules"]) > 20


def test_deterministic_and_train_only(train):
    a = cand.generate_candidates(train, CONTEXTS["global"])
    b = cand.generate_candidates(list(train), CONTEXTS["global"])
    assert a == b


def test_greedy_rules_respect_shape(global_pols):
    for p in global_pols:
        if p["source"] == "search" and not p["name"].startswith("fine-cell"):
            assert 1 <= len(p["rules"]) <= 3
            assert all(len(cl) <= 2 for r in p["rules"] for cl in r["any_of"])
