"""Gate A against the real Hillstrom experiment (PLAN §2.1 numbers, §3.2 honesty rules)."""

from __future__ import annotations

import pytest

from condition import candidates as cand
from condition import gate_a, prereg
from condition.data import load_csv, load_units
from condition.types import Policy

TOL, CI_TOL = 0.0005, 0.001


@pytest.fixture(scope="module")
def units():
    return load_csv()


def pol(name, default, prop=None, variant=None, source="human") -> Policy:
    rules = [] if prop is None else [{"name": f"{prop} == true", "variant": variant,
                                      "any_of": [[{"property": prop, "operator": "EQUAL", "value": "true"}]]}]
    return Policy(name=name, source="baseline" if prop is None else source, rules=rules, default=default)


ALL_MENS, ALL_WOMENS = pol("all mens", "mens"), pol("all womens", "womens")
W_ELSE_M = pol("womens->W else M", "mens", "womens", "womens")
M_ELSE_W = pol("mens->M else W", "womens", "mens", "mens")


def test_known_full_data_values(units):
    d = gate_a.Design(units)
    assert len(units) == 64000
    assert gate_a.estimate(ALL_MENS, d)["value"] == pytest.approx(0.1828, abs=TOL)
    assert gate_a.estimate(ALL_WOMENS, d)["value"] == pytest.approx(0.1514, abs=TOL)
    assert gate_a.estimate(W_ELSE_M, d)["value"] == pytest.approx(0.1776, abs=TOL)
    assert gate_a.estimate(M_ELSE_W, d)["value"] == pytest.approx(0.1842, abs=TOL)


def test_targeted_vs_all_mens_full_data_ci(units):
    r = gate_a.evaluate_policy(W_ELSE_M, units, [ALL_MENS], "visit", seed=7)
    vs = r["vs_baseline"]["all mens"]
    assert vs["diff"] == pytest.approx(-0.0052, abs=TOL)
    assert vs["ci_low"] == pytest.approx(-0.0107, abs=CI_TOL)
    assert vs["ci_high"] == pytest.approx(0.0003, abs=CI_TOL)
    assert r["verdict"] == "REFUSED"


def test_flagsmith_source_matches_csv(units):
    try:
        fs, _ = load_units("flagsmith")
    except Exception as e:  # noqa: BLE001 - live stack not running
        pytest.skip(f"Flagsmith not reachable: {e}")
    d = gate_a.Design(fs)
    assert sorted(u["identifier"] for u in fs) == sorted(u["identifier"] for u in units)
    assert {u["arm"] for u in fs} == {"mens", "womens", "control"}
    assert gate_a.estimate(ALL_MENS, d)["value"] == pytest.approx(0.1828, abs=TOL)
    assert gate_a.estimate(W_ELSE_M, d)["value"] == pytest.approx(0.1776, abs=TOL)
    assert gate_a.estimate(M_ELSE_W, d)["value"] == pytest.approx(0.1842, abs=TOL)


@pytest.fixture(scope="module")
def global_run(tmp_path_factory):
    return gate_a.run("csv", "global", seed=7, out_dir=tmp_path_factory.mktemp("g"), certify=False)


@pytest.fixture(scope="module")
def womens_run(tmp_path_factory):
    return gate_a.run("csv", "womens_campaign", seed=7, out_dir=tmp_path_factory.mktemp("w"), certify=False)


def _row(res, prefix):
    return next(r for r in res["rows"] if r["candidate"].startswith(prefix))


def test_global_context_says_dont_segment(global_run):
    assert global_run["best_baseline"] == "all mens"
    assert not [r for r in global_run["rows"] if r["verdict"] == "PASS"]
    assert global_run["recommendation"]["action"] == "dont_segment"
    assert global_run["recommendation"]["policy"] == "all mens"
    assert {r["verdict"] for r in global_run["rows"] if r["source"] != "baseline"} <= {"REFUSED", "NOT_ENOUGH_DATA"}


def test_global_overfit_fine_cell_is_refused(global_run):
    fine = _row(global_run, "fine-cell")
    g = fine["gate_a"]
    assert g["train_gain"] > 0.01  # big in-sample win ...
    assert g["gain"] < 0.002  # ... gone held out (seed 7: -0.0084)
    assert fine["verdict"] == "REFUSED"
    assert f"{g['gain']:+.4f}" in fine["reason"]  # the number that killed it


def test_womens_campaign_targeting(womens_run):
    """Pre-registered: arms womens/control, objective visit - 0.02*sent.

    Measured (seed 7, 50% held out): womens buyers -> womens else control beats all-control
    decisively and all-womens by +0.0039 (CI -0.0017..+0.0092): real direction, consistent
    in and out of sample, but not resolvable at this n -> NOT_ENOUGH_DATA, not PASS."""
    row = _row(womens_run, "womens buyers -> womens, else control")
    g = row["gate_a"]
    vs = g["vs_baseline"]
    assert vs["all control"]["ci_low"] > 0.02
    assert vs["all womens"]["diff"] == pytest.approx(0.0039, abs=TOL)
    assert g["train_gain"] > 0 and g["gain"] > 0
    assert g["sent_rate"] == pytest.approx(0.55, abs=0.02)
    assert row["verdict"] == "NOT_ENOUGH_DATA"
    assert g["power"]["n_required"] > g["power"]["n_test"]
    assert f"{g['power']['n_required']:,}" in row["reason"]


def test_not_enough_data_on_small_sample(units, tmp_path):
    small = units[:3000]
    ctx = prereg.CONTEXTS["womens_campaign"]
    pols = cand.baselines(ctx) + cand.human_hypotheses(ctx)
    res = gate_a.run_gate_a(pols, small, small, outcome="visit", cost=0.02, min_effect=0.005, seed=7)
    row = _row(res, "womens buyers")
    assert row["verdict"] == "NOT_ENOUGH_DATA"
    assert row["gate_a"]["power"]["mde"] > 0.005


def test_holm():
    h = gate_a.holm({"a": 0.001, "b": 0.02, "c": 0.04})
    assert h["a"]["rejected"] and h["a"]["threshold"] == pytest.approx(0.05 / 3)
    assert h["b"]["rejected"] and h["c"]["rejected"]  # 0.02 <= 0.05/2, 0.04 <= 0.05/1


def test_holm_step_down():
    h = gate_a.holm({"a": 0.001, "b": 0.02, "c": 0.06})
    assert h["a"]["rejected"] and h["b"]["rejected"] and not h["c"]["rejected"]


def test_bootstrap_is_seeded(units):
    small = units[:5000]
    a = gate_a.evaluate_policy(W_ELSE_M, small, [ALL_MENS], seed=3)
    b = gate_a.evaluate_policy(W_ELSE_M, small, [ALL_MENS], seed=3)
    assert a["ci"] == b["ci"]


# ---- pre-registration / freeze protocol ----------------------------------------------------

def test_prereg_freeze_protocol(units, tmp_path):
    path = tmp_path / "prereg.json"
    pr = prereg.prereg(units, "global", seed=7, path=path)
    assert len(pr.test_ids) == 32000 and not set(pr.test_ids) & set(pr.train_ids)
    train = pr.split(units)
    assert len(train) == 32000
    pols = cand.baselines(pr.ctx)
    with pytest.raises(prereg.PreregError):
        pr.test_units(units, pols)  # not frozen yet
    pr.freeze_candidates(pols)
    with pytest.raises(prereg.PreregError):
        pr.test_units(units, pols[:1])  # not the frozen set
    test = pr.test_units(units, pols)
    assert {u["identifier"] for u in test} == set(pr.test_ids)
    # the test set has been opened: a different candidate set is refused ...
    with pytest.raises(prereg.PreregError):
        pr.freeze_candidates(pols + cand.human_hypotheses(pr.ctx))
    # ... and the refusal survives a reload
    again = prereg.prereg(units, "global", seed=7, path=path)
    assert again.candidates_sha256 == pr.candidates_sha256
    with pytest.raises(prereg.PreregError):
        again.freeze_candidates(pols[:2])
    # same seed + context re-uses; a different seed refuses
    with pytest.raises(prereg.PreregError):
        prereg.prereg(units, "global", seed=8, path=path)


def test_split_depends_only_on_ids_and_seed(units, tmp_path):
    a = prereg.prereg(units, "global", seed=7, path=tmp_path / "a.json")
    b = prereg.prereg(list(reversed(units)), "global", seed=7, path=tmp_path / "b.json")
    assert a.test_ids == b.test_ids


def test_prereg_file_declares_context(global_run):
    import json
    from pathlib import Path

    p = json.loads(Path(global_run["prereg"]["path"]).read_text())
    assert p["context"]["arms"] == ["mens", "womens", "control"]
    assert p["context"]["objective"] == "visit"
    assert p["candidates_sha256"] and p["test_set_opened_at"]
    assert p["candidates_frozen_at"] <= p["test_set_opened_at"]
