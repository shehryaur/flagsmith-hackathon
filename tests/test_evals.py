"""condition.evals: fast checks on small inputs (the full run is `uv run python -m condition.evals`)."""

from __future__ import annotations

import json
from collections import Counter

import numpy as np
import pytest

from condition import evals
from condition.data import load_csv
from condition.harness import load_document


needs_doc = pytest.mark.skipif(not evals.ENV_DOC.exists(),
                               reason="run/env_before.json (real environment document, gitignored) not present")


@pytest.fixture(scope="module")
def units():
    return load_csv()


def test_permute_arms__keeps_arm_counts_and_breaks_link(units):
    world = evals.permute_arms(units, np.random.default_rng(1))
    assert Counter(u["arm"] for u in world) == Counter(u["arm"] for u in units)
    assert [u["outcomes"] for u in world] == [u["outcomes"] for u in units]
    # the real mens-vs-control gap (~0.077) is gone: no arm has a true effect any more
    rates = evals.arm_rates(world, lambda t: True)
    assert abs(rates["mens"]["rate"] - rates["control"]["rate"]) < 0.01


def test_plant__raises_segment_rate_by_about_delta_and_nothing_else(units):
    pred = lambda t: t["channel"] == "Web"  # noqa: E731
    before = evals.arm_rates(units, pred)
    world = evals.plant(units, pred, "womens", 0.05, np.random.default_rng(3), before["womens"]["rate"])
    after = evals.arm_rates(world, pred)
    assert abs(after["womens"]["rate"] - before["womens"]["rate"] - 0.05) < 0.01
    assert after["mens"] == before["mens"] and after["control"] == before["control"]
    outside = lambda t: not pred(t)  # noqa: E731
    assert evals.arm_rates(world, outside) == evals.arm_rates(units, outside)


def test_split__matches_prereg(units, tmp_path):
    from condition.prereg import prereg

    pr = prereg(units, "global", seed=11, path=tmp_path / "p.json")
    _, test = evals.split(units, 11)
    assert sorted(u["identifier"] for u in test) == pr.test_ids


def test_wilson__known_values():
    assert evals.wilson(0, 100) == [0.0, 0.037]
    lo, hi = evals.wilson(50, 100)
    assert lo < 0.5 < hi and abs((0.5 - lo) - (hi - 0.5)) < 1e-3
    assert evals.wilson(0, 0) is None


def test_gate_a_eval__schema_and_null_has_no_correct(units, tmp_path):
    res = evals.run_gate_a_eval(trials=1, seed=3, n_boot=200, units=units[:12000])
    json.dumps(res)
    assert res["kind"] == "gate_a_eval" and res["trials"] == 1 and isinstance(res["method"], str)
    assert res["trials_are_independent_datasets"] is False and res["cost_per_send"] == 0.0
    assert res["labels"]["naive"] == "no holdout (in-sample pick)"
    assert "Flagsmith alone" not in res["method"]
    null = res["scenarios"][0]
    assert null["truth"].startswith("no real effect") and null["condition"]["correct"] == 0 and null["naive"]["correct"] == 0
    for s in res["scenarios"]:
        for k in evals.METHODS:
            b = s[k]
            assert set(b) >= {"label", "shipped", "correct", "rate", "rate_ci95", "shipped_positive_held_out"}
            assert 0 <= b["rate"] <= 1 and b["rate_ci95"][0] <= b["rate"] <= b["rate_ci95"][1]
            holdout = not k.startswith("naive")
            assert (b["shipped_positive_held_out"] is not None) == holdout
            if holdout:
                assert b["shipped_positive_held_out"] <= b["shipped"]
        # the t-test only ever ships what the simple holdout would also ship (same pick, p < .05 => gain > 0)
        assert s["holdout_ttest"]["shipped"] <= s["simple_holdout"]["shipped"]
        assert s["examples"]
    planted = res["scenarios"][1:]
    assert [s["truth"].startswith("real effect planted") for s in planted] == [True] * len(evals.PLANTED)
    assert sorted(s["planted"]["delta"] for s in planted if s["planted"]["segment"] == "womens == true") == [0.01, 0.02, 0.05]
    assert all(isinstance(s["planted"]["expected_true_gain_of_correct_policy"], float) for s in planted)


def test_holdout_picks__share_split_and_pick(units):
    from condition.prereg import CONTEXTS

    p = evals.holdout_picks(units[:12000], CONTEXTS["global"], 5, 200)
    sh, tt = p["simple_holdout"], p["holdout_ttest"]
    assert sh["policy"]["name"] == tt["policy"]["name"] and not evals._is_fine_cell(sh["policy"])
    assert sh["shipped"] == (sh["held_out_gain_vs_train_baseline"] > 0)
    assert tt["shipped"] == (tt["p_one_sided"] < 0.05)


def test_real_data_result__reads_report_shape(tmp_path):
    rep = {"seed": 7, "source": {"source": "csv"}, "n_train": 10, "n_test": 10, "recommendation": {"text": "x"},
           "rows": [{"candidate": "all mens", "verdict": "BASELINE", "gate_a": {}},
                    {"candidate": "a", "verdict": "REFUSED", "gate_a": {"train_gain": 0.02, "gain": -0.01, "ci": [-0.02, 0.0]}},
                    {"candidate": "b", "verdict": "REFUSED", "gate_a": {"train_gain": 0.01, "gain": 0.0, "ci": [-0.01, 0.01]}}]}
    p = tmp_path / "report.json"
    p.write_text(json.dumps(rep))
    r = evals.real_data_result(p)
    assert r["best_in_sample_candidate"] == "a" and r["naive_would_ship"] and r["held_out_gain"] == -0.01


@needs_doc
def test_gate_b_eval__small_population(units):
    res = evals.run_gate_b_eval(units=units, limit=3000)
    json.dumps(res)
    cases = {c["id"]: c for c in res["cases"]}
    assert res["kind"] == "gate_b_eval" and res["population"] == 3000
    harm = [c for c in res["cases"] if c["truth"] == "harmful"]
    safe = [c for c in res["cases"] if c["truth"] == "safe"]
    assert len(harm) >= 10 and len(safe) >= 3
    # by construction a safe change does exactly what it reads like
    assert all(c["users_affected"] == 0 for c in safe)
    # every harmful case really hurts someone in this population
    assert all(c["users_affected"] > 0 for c in harm), [c["id"] for c in harm if not c["users_affected"]]
    for c in res["cases"]:
        fa = c["flagsmith_alone"]
        assert fa["basis"] and fa["observed_live"] == (c["id"] in {"F1", "F12", "F7"})
        assert fa["accepted"] is (True if fa["observed_live"] else None)
        assert set(c["condition"]) >= {"caught", "severity", "code", "message", "any_warning"}
    s = res["summary"]
    assert res["suite"] == "known-trap regression suite" and "cannot measure detection of unknown" in res["method"]
    assert s["harmful"] == len(harm) and s["safe"] == len(safe)
    assert s["caught"] == sum(c["condition"]["caught"] for c in harm)
    assert s["safe_with_any_warning"] == sum(c["condition"]["any_warning"] for c in safe) >= s["false_alarms"]
    # distinct users: at least the largest case, at most the population, at most the per-case sum
    per = [c["users_affected"] for c in harm]
    assert max(per) <= s["distinct_users_at_risk"] <= min(res["population"], sum(per))
    assert s["distinct_users_hit_by_blocked_traps"] <= s["distinct_users_hit_by_caught_traps"] <= s["distinct_users_at_risk"]
    assert sorted(s["flagsmith_alone_observed_live"]) == ["F1", "F12", "F7"]
    assert "synthetic" in cases["F3"]["change"] and "synthetic" in cases["F6"]["change"]
    assert {"F1", "F12", "F7", "F3", "F4", "F5", "F6", "F2", "IN_WHITESPACE", "BOOL_EQUAL"} <= set(cases)


@needs_doc
def test_pre_experiment__undoes_create():
    doc = load_document(evals.ENV_DOC)
    pre = evals.pre_experiment(doc)
    assert not any(s["name"].startswith("experiment-") for s in pre["project"]["segments"])
    env = evals._env_fs(pre, evals.FEATURE)
    assert [m["percentage_allocation"] for m in env["multivariate_feature_state_values"]] == [33.33, 33.33]
    assert "metadata" not in env and doc["project"]["segments"]  # the original is untouched


def test_main__writes_only_selected(tmp_path, monkeypatch):
    monkeypatch.setattr(evals, "run_gate_b_eval", lambda: {"kind": "gate_b_eval", "summary": {}, "cases": [],
                                                            "population": 0, "seconds": 0})
    assert evals.main(["--only", "gate_b", "--out-dir", str(tmp_path), "--json"]) == 0
    assert (tmp_path / "eval_gate_b.json").exists() and not (tmp_path / "eval_gate_a.json").exists()
