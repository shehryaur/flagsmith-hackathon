"""BEFORE vs AFTER evaluation: segment search without Condition vs with it.

Two evals, both on the real Hillstrom data with ground truth known **by construction**, no
model calls, every number computed here:

``eval_gate_a.json`` - "fake wins shipped"
    Worlds built from the real 64,000 rows where the truth is known (every trial re-uses the
    same rows, so trials are seeds, not independent datasets):

    * ``null``: the arm labels are randomly permuted across units. The permuted label is
      independent of every trait and every outcome, so ``E[Y | traits, arm=a]`` is the same
      for every ``a``: at zero send cost **every** targeting policy has exactly the same true
      value. Anything shipped as a win is a fake win.
    * ``planted``: the real arms and outcomes, plus a known lift planted for one covariate
      segment under one arm (non-visits flipped to visits with a seeded RNG so the expected
      visit rate rises by exactly ``delta``; several deltas = a power curve). A shipped policy
      is *correct* if it serves the planted arm to >= 80% of the segment, <= 20% of everyone
      else, with a >= 0.60 difference.

    Per trial, every workflow sees the same world:

    * ``naive`` = "no holdout (in-sample pick)": candidates generated on all the data, the
      best in-sample gain over the best single-arm baseline is shipped if > 0. A worst-case
      analyst, not Flagsmith (Flagsmith does not search segments). ``naive_search_only`` drops
      the deliberately overfit fine-cell candidate.
    * ``simple_holdout`` / ``holdout_ttest``: what a competent analyst would do, on the same
      split and train candidates as Condition: best train candidate, ship if its held-out
      gain > 0 / if one one-sided test of it has p < 0.05.
    * ``condition``: Gate A as shipped (seeded split, candidates from train only, held-out Hajek
      IPS, paired bootstrap, Holm). Shipped = the recommended PASS candidate.

``eval_gate_b.json`` - "silent breaks caught"
    A suite of concrete changes to the real environment document (``run/env_before.json``:
    ``email_campaign`` with the running Hillstrom experiment). For each: the population is the
    64,000 Hillstrom customers, Flagsmith's engine (via ``condition.harness``) is run before and
    after, and the number of users whose outcome differs from what the change reads like is
    counted (``users_affected``). Condition = ``gate_b.check_change`` + ``lint.lint_rules`` on
    the changed segment (what ``condition approve`` runs). This is a known-trap regression suite:
    the traps were written by the team that wrote the checks, after finding these bugs, so it
    cannot measure detection of unknown problems. An *alarm* is any ``block`` finding, or a
    ``warn`` with a trap code (any code except ``FLIP``, the neutral diff Gate B emits for
    every change, intended or not). The rule is the same for harmful and safe changes.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from condition.types import Policy, Unit

OUT_DIR = Path("run/evals")
ENV_DOC = Path("run/env_before.json")
REPORT = Path("run/global/report.json")
CORRECT_IN, CORRECT_OUT = 0.80, 0.20  # planted: share of segment / non-segment served the planted arm
CORRECT_MARGIN = 0.60  # and segment share - non-segment share (SubQ audit item 3)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# =============================================================================================
# Gate A: fake wins shipped
# =============================================================================================

Pred = Callable[[Mapping[str, Any]], bool]

_WOMENS: Pred = lambda t: t.get("womens") is True
PLANTED: list[dict[str, Any]] = [
    {"name": "planted: channel == Web -> womens, +0.05", "segment": "channel == Web",
     "pred": lambda t: t.get("channel") == "Web", "arm": "womens", "delta": 0.05},
    *({"name": f"planted: womens buyers -> womens, +{d:g}", "segment": "womens == true",
       "pred": _WOMENS, "arm": "womens", "delta": d} for d in (0.01, 0.02, 0.05)),
]


def permute_arms(units: Sequence[Unit], rng: np.random.Generator) -> list[Unit]:
    """Null world: arm labels permuted across units, independent of traits and outcomes."""
    arms = [u["arm"] for u in units]
    perm = rng.permutation(len(arms))
    return [{**u, "arm": arms[j]} for u, j in zip(units, perm)]  # type: ignore[misc]


def arm_rates(units: Sequence[Unit], pred: Pred, outcome: str = "visit") -> dict[str, dict[str, float]]:
    """Visit rate per arm inside the segment, on the given units."""
    acc: dict[str, list[float]] = {}
    for u in units:
        if pred(u["traits"]):
            a = acc.setdefault(u["arm"], [0.0, 0.0])
            a[0] += float(u["outcomes"][outcome])
            a[1] += 1
    return {k: {"rate": v[0] / v[1], "n": int(v[1])} for k, v in sorted(acc.items())}


def plant(units: Sequence[Unit], pred: Pred, arm: str, delta: float, rng: np.random.Generator,
          p0: float) -> list[Unit]:
    """Raise P(visit) by exactly ``delta`` in expectation for units in the segment that got ``arm``:
    each non-visit flips to a visit with probability delta / (1 - p0)."""
    q = delta / (1.0 - p0)
    out: list[Unit] = []
    for u in units:
        if u["arm"] == arm and pred(u["traits"]) and not u["outcomes"]["visit"] and rng.random() < q:
            u = {**u, "outcomes": {**u["outcomes"], "visit": 1}}  # type: ignore[misc]
        out.append(u)
    return out


def split(units: Sequence[Unit], seed: int, test_frac: float = 0.5) -> tuple[list[Unit], list[Unit]]:
    """Same seeded split as ``condition.prereg.prereg`` (sorted ids, permutation), without writing files."""
    ids = sorted(u["identifier"] for u in units)
    order = np.random.default_rng(seed).permutation(len(ids))
    test_ids = {ids[i] for i in order[:round(len(ids) * test_frac)]}
    train = [u for u in units if u["identifier"] not in test_ids]
    test = [u for u in units if u["identifier"] in test_ids]
    return train, test


def _is_fine_cell(p: Policy) -> bool:
    return p["name"].startswith("fine-cell")


def wilson(k: int, n: int, z: float = 1.959963984540054) -> list[float] | None:
    """95% Wilson score interval for k successes out of n."""
    if n <= 0:
        return None
    ph = k / n
    den = 1 + z * z / n
    mid = (ph + z * z / (2 * n)) / den
    half = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return [round(max(0.0, mid - half), 4), round(min(1.0, mid + half), 4)]


def naive_picks(units: Sequence[Unit], ctx: Any) -> dict[str, dict[str, Any]]:
    """No holdout: candidates and their gains computed in-sample on all the data. Returns the
    pick with every candidate (``naive``) and without the overfit fine-cell tree
    (``naive_search_only``), from one candidate generation."""
    from condition.candidates import generate_candidates
    from condition.gate_a import Design, estimate

    pols = generate_candidates(units, ctx)
    d = Design(units)
    val = {p["name"]: estimate(p, d, ctx.outcome, ctx.cost_per_send)["value"] for p in pols}
    best_base = max(val[p["name"]] for p in pols if p["source"] == "baseline")
    out = {}
    for key, search_only in (("naive", False), ("naive_search_only", True)):
        cands = [p for p in pols if p["source"] != "baseline" and not (search_only and _is_fine_cell(p))]
        top = max(cands, key=lambda p: val[p["name"]])
        gain = val[top["name"]] - best_base
        out[key] = {"policy": top, "in_sample_gain": gain, "shipped": gain > 0}
    return out


def holdout_picks(units: Sequence[Unit], ctx: Any, seed: int, n_boot: int, alpha: float = 0.05) -> dict[str, dict[str, Any]]:
    """Three workflows on the SAME seeded split and the SAME train-generated candidates:

    * ``simple_holdout``: best train-gain candidate (fine-cell tree excluded), ship if its
      held-out gain vs the best train-chosen baseline is > 0.
    * ``holdout_ttest``: same pick, ship if the one-sided p-value of that held-out gain is < alpha
      (single test: no multiplicity correction, no other baselines, no min effect).
    * ``condition``: Gate A as shipped (Holm over all candidates, intersection-union over all
      baselines); shipped = the recommended PASS candidate.

    ``held_out_gain_vs_train_baseline`` is the same quantity for all three (test-half gain vs the
    baseline chosen on train), so ``shipped_positive_held_out`` is comparable across them."""
    from condition.candidates import generate_candidates
    from condition.gate_a import run_gate_a

    train, test = split(units, seed)
    pols = generate_candidates(train, ctx)
    res = run_gate_a(pols, train, test, outcome=ctx.outcome, cost=ctx.cost_per_send,
                     min_effect=ctx.min_effect, secondary=(), n_boot=n_boot, seed=seed)
    byname = {p["name"]: p for p in pols}
    bb = res["best_baseline"]
    rows = {r["candidate"]: r for r in res["rows"]}
    cand_rows = [r for r in res["rows"] if r["verdict"] != "BASELINE"]
    verdicts: dict[str, int] = {}
    for r in cand_rows:
        verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1

    def vs_bb(name: str) -> tuple[float, float]:
        st = rows[name]["gate_a"]["vs_baseline"][bb]
        return float(st["diff"]), float(st["p_value"])

    top = max((r for r in cand_rows if not _is_fine_cell(byname[r["candidate"]])),
              key=lambda r: r["gate_a"]["train_gain"])
    g, p = vs_bb(top["candidate"])
    simple = {"policy": byname[top["candidate"]], "shipped": g > 0, "held_out_gain_vs_train_baseline": g,
              "p_one_sided": p, "train_gain": top["gate_a"]["train_gain"]}
    ttest = {**simple, "shipped": p < alpha}

    rec = res["recommendation"]
    shipped = rec["action"] == "ship_policy"
    row = rows.get(rec["policy"]) if shipped else None
    sv = {"policy": byname[rec["policy"]] if shipped else None, "shipped": shipped, "verdicts": verdicts,
          "held_out_gain": row["gate_a"].get("gain") if row else None,
          "ci": row["gate_a"].get("ci") if row else None,
          "held_out_gain_vs_train_baseline": vs_bb(rec["policy"])[0] if row else None,
          "best_candidate": max(cand_rows, key=lambda r: r["gate_a"]["gain"])["candidate"]}
    return {"simple_holdout": simple, "holdout_ttest": ttest, "condition": sv}


def coverage(policy: Policy, units: Sequence[Unit], pred: Pred, arm: str, index: Any = None) -> tuple[float, float]:
    """(share of segment served ``arm``, share of non-segment served ``arm``) via the engine matcher."""
    from condition.gate_a import UnitIndex

    served = (index or UnitIndex(units)).assign(policy)
    seg = np.array([pred(u["traits"]) for u in units])
    hit = served == arm
    return float(hit[seg].mean()), float(hit[~seg].mean())


def _short(name: str | None, n: int = 120) -> str | None:
    return None if name is None else (name if len(name) <= n else name[:n - 1] + "…")


LABELS = {
    "naive": "no holdout (in-sample pick)",
    "naive_search_only": "no holdout (in-sample pick), search candidates only (no overfit fine-cell tree)",
    "simple_holdout": "simple holdout",
    "holdout_ttest": "holdout + one t-test",
    "condition": "Condition",
}
METHODS = tuple(LABELS)


def run_gate_a_eval(trials: int = 100, seed: int = 7, n_boot: int = 2000, units: Sequence[Unit] | None = None,
                    n_examples: int = 5) -> dict[str, Any]:
    from condition.data import load_csv
    from condition.gate_a import UnitIndex
    from condition.prereg import CONTEXTS

    t0 = time.time()
    units = list(units) if units is not None else load_csv()
    ctx = CONTEXTS["global"]
    scenarios: list[dict[str, Any]] = []
    ex_at = set(np.linspace(0, trials - 1, min(n_examples, trials)).round().astype(int).tolist())

    specs: list[dict[str, Any]] = [{"name": "null: arms permuted (A/A)", "kind": "null"}]
    for p in PLANTED:
        specs.append({**p, "kind": "planted"})

    for si, sc in enumerate(specs):
        ts = time.time()
        truth: str
        meta: dict[str, Any] = {}
        if sc["kind"] == "planted":
            rates = arm_rates(units, sc["pred"])
            p0 = rates[sc["arm"]]["rate"]
            share = sum(r["n"] for r in rates.values()) / len(units)
            best_other = max(v["rate"] for k, v in rates.items() if k != sc["arm"])
            overall = arm_rates(units, lambda t: True)
            best_arm = max(overall, key=lambda k: overall[k]["rate"])
            seg_best = rates[best_arm]["rate"]
            exp_gain = share * (p0 + sc["delta"] - seg_best)
            truth = (f"real effect planted: {sc['segment']} ({share:.1%} of units) under arm '{sc['arm']}' "
                     f"+{sc['delta']:g} visit probability ({p0:.4f} -> {p0 + sc['delta']:.4f} vs best other arm "
                     f"{best_other:.4f} in the segment). Correct policy '{sc['segment']} -> {sc['arm']}, else "
                     f"{best_arm}' beats 'all {best_arm}' by ~{exp_gain:+.4f} (from full-data real rates). "
                     "correct = recovers the planted segment; a different real gain is reported separately "
                     "(shipped_positive_held_out), not as a detection")
            meta = {"segment": sc["segment"], "arm": sc["arm"], "delta": sc["delta"], "segment_share": share,
                    "segment_rates_before_planting": rates, "expected_true_gain_of_correct_policy": exp_gain,
                    "expected_true_gain_note": (f"share x (p0 + delta - rate of '{best_arm}' in the segment), "
                                                "from full-data rates before planting; this is the true policy "
                                                "gain the planted effect is worth"),
                    "planted_arm_becomes_best_in_segment": p0 + sc["delta"] > best_other}
        else:
            truth = (f"no real effect (holds at cost_per_send = {ctx.cost_per_send:g}; with a positive send cost "
                     "a policy serving control more would be genuinely better)")

        counts = {k: {"shipped": 0, "correct": 0, "pos": 0} for k in METHODS}
        claimed: list[float] = []
        tally: dict[str, dict[str, int]] = {k: {} for k in counts}
        sv_gains: list[float] = []
        verdict_tot: dict[str, int] = {}
        examples: list[dict[str, Any]] = []
        for t in range(trials):
            rng = np.random.default_rng([seed, si, t])
            tseed = seed * 1000 + t
            if sc["kind"] == "null":
                world = permute_arms(units, rng)
            else:
                world = plant(units, sc["pred"], sc["arm"], sc["delta"], rng, meta["segment_rates_before_planting"][sc["arm"]]["rate"])
            picks = {**naive_picks(world, ctx), **holdout_picks(world, ctx, tseed, n_boot)}
            index = UnitIndex(world) if sc["kind"] == "planted" else None
            ex: dict[str, Any] = {"trial": t, "seed": tseed}
            for k in METHODS:
                pk = picks[k]
                ok = False
                cov = None
                pos = None
                if pk["shipped"]:
                    counts[k]["shipped"] += 1
                    nm = _short(pk["policy"]["name"], 90) or ""
                    tally[k][nm] = tally[k].get(nm, 0) + 1
                    if "held_out_gain_vs_train_baseline" in pk:
                        pos = pk["held_out_gain_vs_train_baseline"] > 0
                        counts[k]["pos"] += pos
                    if sc["kind"] == "planted":
                        cin, cout = coverage(pk["policy"], world, sc["pred"], sc["arm"], index)
                        ok = cin >= CORRECT_IN and cout <= CORRECT_OUT and cin - cout >= CORRECT_MARGIN
                        counts[k]["correct"] += ok
                        cov = {"segment_served_planted_arm": round(cin, 3), "others_served_planted_arm": round(cout, 3)}
                ex[k] = {"shipped": pk["shipped"], "correct": ok,
                         "policy": _short(pk["policy"]["name"]) if pk["policy"] else None}
                if cov:
                    ex[k]["coverage"] = cov
                if k.startswith("naive"):
                    ex[k]["in_sample_gain"] = round(pk["in_sample_gain"], 5)
                else:
                    g = pk.get("held_out_gain_vs_train_baseline")
                    ex[k]["held_out_gain_vs_train_baseline"] = None if g is None else round(g, 5)
                    if "p_one_sided" in pk:
                        ex[k]["p_one_sided"] = round(pk["p_one_sided"], 5)
            claimed.append(picks["naive"]["in_sample_gain"])
            if picks["condition"]["shipped"]:
                sv_gains.append(picks["condition"]["held_out_gain"])
            for v, n in picks["condition"]["verdicts"].items():
                verdict_tot[v] = verdict_tot.get(v, 0) + n
            ex["condition"].update({"verdicts": picks["condition"]["verdicts"],
                                 "held_out_gain_vs_binding_baseline": picks["condition"]["held_out_gain"],
                                 "ci": picks["condition"]["ci"]})
            if t in ex_at:
                examples.append(ex)

        def block(k: str) -> dict[str, Any]:
            c = counts[k]
            holdout = not k.startswith("naive")
            b: dict[str, Any] = {"label": LABELS[k], "shipped": c["shipped"]}
            if sc["kind"] == "null":  # nothing real to find: every ship is a fake win
                b.update({"correct": 0, "wrong": c["shipped"], "rate": c["shipped"] / trials,
                          "rate_ci95": wilson(c["shipped"], trials),
                          "rate_means": "fake-win ship rate (shipped / trials)"})
            else:
                b.update({"correct": c["correct"], "wrong": c["shipped"] - c["correct"], "rate": c["correct"] / trials,
                          "rate_ci95": wilson(c["correct"], trials),
                          "rate_means": "planted-segment recovery rate (correct / trials)",
                          "ship_rate": c["shipped"] / trials, "ship_rate_ci95": wilson(c["shipped"], trials)})
            b["shipped_positive_held_out"] = c["pos"] if holdout else None
            b["shipped_positive_held_out_ci95"] = wilson(c["pos"], trials) if holdout else None
            if not holdout:
                b["shipped_positive_held_out_note"] = "no held-out data in this workflow"
            return b

        scenarios.append({
            "name": sc["name"], "truth": truth, **({"planted": meta} if meta else {}),
            **{k: block(k) for k in METHODS},
            "naive_claimed_in_sample_gain": {"mean": float(np.mean(claimed)), "min": float(np.min(claimed)),
                                             "max": float(np.max(claimed))},
            "condition_verdicts_all_candidates": verdict_tot,
            "condition_shipped_held_out_gain": ({"mean": float(np.mean(sv_gains)), "min": float(np.min(sv_gains)),
                                              "max": float(np.max(sv_gains)), "n": len(sv_gains),
                                              "note": "held-out gain vs the binding baseline on the test half the "
                                                      "policy was not chosen on"} if sv_gains else None),
            "shipped_policies": {k: dict(sorted(v.items(), key=lambda kv: -kv[1])[:5]) for k, v in tally.items()},
            "examples": examples,
            "seconds": round(time.time() - ts, 1),
        })

    return {
        "kind": "gate_a_eval", "generated_at": _now(),
        "labels": LABELS,
        "method": (
            "Real Hillstrom rows (data/hillstrom.csv, 64,000 customers, arms mens/womens/control, objective = visit, "
            f"decision context 'global', min effect {ctx.min_effect:g}, cost_per_send {ctx.cost_per_send:g}). "
            f"TRIALS: {trials} per scenario; every trial re-uses the SAME 64,000 rows (re-permuted or re-planted, "
            "re-split with a new seed), so trials are not independent datasets and the 95% Wilson intervals "
            "describe Monte-Carlo variation over seeds on this one dataset, not over datasets. "
            "NULL world: arm labels randomly permuted across all units (seeded per trial); the permuted label is "
            "independent of every trait and outcome, so E[visit | traits, arm] is identical for every arm and, "
            f"because cost_per_send = {ctx.cost_per_send:g}, every targeting policy has exactly the same true value: "
            "anything shipped is a fake win (this claim would not hold with a positive send cost). "
            "PLANTED worlds: real arms and outcomes, plus, for units in one covariate segment that got one arm, each "
            "non-visit is flipped to a visit with probability delta/(1-p0) (seeded per trial), which raises that "
            "cell's expected visit rate by exactly delta; the womens-buyers effect is run at several deltas (a power "
            "curve). CORRECT rule: the shipped policy serves the planted arm to >= "
            f"{CORRECT_IN:.0%} of the segment AND <= {CORRECT_OUT:.0%} of everyone else AND the difference is >= "
            f"{CORRECT_MARGIN:.2f} (the margin is implied by the first two conditions, so it changes no count; the "
            "rule stays sensitive to trait overlap, see examples[].coverage). A shipped policy that improves "
            "outcomes some other way counts as not correct; shipped_positive_held_out counts ships whose held-out "
            "gain vs the train-chosen best baseline is > 0, for the three holdout workflows. "
            "WORKFLOWS (all see the same world each trial): "
            "NO HOLDOUT (in-sample pick; key 'naive'): candidates from condition.candidates.generate_candidates on ALL "
            "the data, ship the best in-sample gain over the best single-arm baseline if > 0 - a worst-case analyst, "
            "not Flagsmith itself (Flagsmith does not search segments). 'naive_search_only' is the same without the "
            "deliberately overfit fine-cell candidate. The next three share ONE seeded 50/50 split (identical to "
            "prereg) and ONE candidate set generated on train: SIMPLE HOLDOUT: best train-gain candidate (fine-cell "
            "tree excluded), ship if its held-out gain vs the baseline chosen on train is > 0. HOLDOUT + ONE T-TEST: "
            "same pick, ship if the one-sided p-value of that held-out gain is < 0.05 (z statistic with the paired-"
            "bootstrap SE, equivalent to a t-test at n ~ 32,000; no multiplicity correction, no other baselines, no "
            "min effect). CONDITION: condition.gate_a.run_gate_a as shipped (held-out Hajek IPS, paired bootstrap, "
            "Holm over all candidates, intersection-union over all baselines, alpha 0.05); shipped = the recommended "
            "PASS candidate."),
        "trials": trials, "trials_are_independent_datasets": False, "n_boot": n_boot, "seed": seed,
        "n_units": len(units), "cost_per_send": ctx.cost_per_send, "interval": "95% Wilson score",
        "correct_rule": {"segment_min": CORRECT_IN, "others_max": CORRECT_OUT, "margin_min": CORRECT_MARGIN},
        "scenarios": scenarios,
        "real_data": real_data_result(n_boot=n_boot) if units is not None and len(units) == 64000 else
        {"skipped": "units were not the full dataset"},
        "seconds": round(time.time() - t0, 2),
    }


def real_data_result(path: Path = REPORT, n_boot: int = 2000) -> dict[str, Any]:
    """What happened on the real data: the best in-sample candidate's train gain vs held-out gain."""
    if path.exists():
        rep = json.loads(path.read_text())
        src = f"{path} (condition run, source {rep.get('source', {}).get('source')}, seed {rep.get('seed')})"
    else:  # recompute on the CSV with the default seed, no files written
        from condition.data import load_csv
        from condition.prereg import CONTEXTS

        from condition.candidates import generate_candidates
        from condition.gate_a import run_gate_a

        units = load_csv()
        tr, te = split(units, 7)
        ctx = CONTEXTS["global"]
        rep = run_gate_a(generate_candidates(tr, ctx), tr, te, outcome=ctx.outcome, cost=ctx.cost_per_send,
                         min_effect=ctx.min_effect, secondary=(), n_boot=n_boot, seed=7)
        src = "recomputed from data/hillstrom.csv, seed 7 (run/global/report.json absent)"
    cands = [r for r in rep["rows"] if r["verdict"] != "BASELINE"]
    best = max(cands, key=lambda r: r["gate_a"]["train_gain"])
    g = best["gate_a"]
    return {"source": src, "n_train": rep.get("n_train"), "n_test": rep.get("n_test"),
            "best_in_sample_candidate": best["candidate"], "train_gain": g["train_gain"],
            "held_out_gain": g["gain"], "held_out_ci": g.get("ci"), "verdict": best["verdict"],
            "naive_would_ship": g["train_gain"] > 0,
            "candidates": len(cands), "passed": sum(r["verdict"] == "PASS" for r in cands),
            "recommendation": rep.get("recommendation", {}).get("text")}


# =============================================================================================
# Gate B: silent breaks caught
# =============================================================================================

FEATURE = "email_campaign"
BANNER = "eval_banner"  # a plain on/off feature used for the targeting cases
DERIVED_TRAITS = ("account_no: 7-digit zero-padded Hillstrom row number (numeric-looking string, e.g. '0000123'); "
                  "app_version: '3.<recency>.0' (recency 1-12). Hillstrom has no id/version fields; these two are "
                  "derived deterministically from real columns and used only by the F3/F6 cases.")

SERIALIZER_BASIS = ("Flagsmith Core validates segment conditions for structure and limits only (rules depth 2, "
                    "100 conditions, 1000-char values) and str()-coerces the value (segments/serializers.py, "
                    "spot-checked in flagsmith-repo.md); it does not check a value against the trait's type or the "
                    "engine's coercion rules. Engine behaviour executed offline in flag_engine (tests/test_lint.py); "
                    "the save itself was not exercised live in this repo.")


def population(units: Sequence[Unit] | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    from condition.data import load_csv

    units = list(units) if units is not None else load_csv()
    if limit:
        units = units[:limit]
    out = []
    for u in units:
        t = dict(u["traits"])
        t["account_no"] = f"{int(u['identifier'][1:]):07d}"
        t["app_version"] = f"3.{int(t['recency'])}.0"
        out.append({"identifier": u["identifier"], "traits": t})
    return out


def _cond(prop: str, op: str, value: str) -> dict[str, Any]:
    return {"operator": op, "property_": prop, "value": value}


def _rules(conds: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "ALL", "conditions": [], "rules": [{"type": "ALL", "conditions": list(conds), "rules": []}]}]


def _next_id(doc: Mapping[str, Any]) -> int:
    ids = [fs["django_id"] for fs in doc["feature_states"]]
    for s in doc["project"]["segments"]:
        ids += [s["id"]] + [fs["django_id"] for fs in s.get("feature_states") or []]
    return max(ids) + 100


def _env_fs(doc: Mapping[str, Any], feature: str) -> dict[str, Any]:
    return next(fs for fs in doc["feature_states"] if fs["feature"]["name"] == feature)


def with_banner(base: Mapping[str, Any]) -> dict[str, Any]:
    """``base`` + a pre-existing standard feature ``eval_banner`` (off for everyone)."""
    doc = copy.deepcopy(dict(base))
    nid = _next_id(doc)
    doc["feature_states"].append({
        "django_id": nid, "enabled": False, "featurestate_uuid": f"00000000-0000-0000-0000-{nid:012d}",
        "feature": {"id": nid, "name": BANNER, "type": "STANDARD"}, "feature_segment": None,
        "feature_state_value": None, "multivariate_feature_state_values": []})
    return doc


def add_segment(doc: Mapping[str, Any], name: str, conds: Sequence[Mapping[str, Any]], feature: str, *,
                value: Any = None, enabled: bool = True, variants: list[dict[str, Any]] | None = None,
                priority: int = 0, metadata: Mapping[str, Any] | None = None,
                bump_existing: bool = False) -> dict[str, Any]:
    out = copy.deepcopy(dict(doc))
    nid = _next_id(out)
    env = _env_fs(out, feature)
    if bump_existing:  # the new override goes first; existing overrides of the feature move down
        for s in out["project"]["segments"]:
            for fs in s.get("feature_states") or []:
                if fs["feature"]["name"] == feature:
                    fs["feature_segment"]["priority"] = (fs["feature_segment"] or {}).get("priority", 0) + 1
    fs = {"django_id": nid + 1, "enabled": enabled, "featurestate_uuid": f"00000000-0000-0000-0000-{nid + 1:012d}",
          "feature": dict(env["feature"]), "feature_segment": {"priority": priority},
          "feature_state_value": value, "multivariate_feature_state_values": variants or []}
    if metadata:
        fs["metadata"] = dict(metadata)
    out["project"]["segments"].append({"id": nid, "name": name, "rules": _rules(conds), "feature_states": [fs]})
    return out


def _copied_variants(src: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{**mv, "id": 900_000 + i, "mv_fs_value_uuid": f"00000000-0000-0000-0009-{i:012d}"}
            for i, mv in enumerate(src.get("multivariate_feature_state_values") or [])]


def pre_experiment(doc: Mapping[str, Any]) -> dict[str, Any]:
    """The document as it was before the experiment was created: the rollout segment's split lives
    on the environment default (its own seed), no rollout override, no experiment metadata
    (what Core undoes/does on create, NOTES F12 + experimentation/services.py)."""
    out = copy.deepcopy(dict(doc))
    roll = next(s for s in out["project"]["segments"] if re.match(r"^experiment-\d+-rollout$", s["name"]))
    rfs = next(fs for fs in roll["feature_states"] if fs["feature"]["name"] == FEATURE)
    env = _env_fs(out, FEATURE)
    w = {mv["multivariate_feature_option"]["id"]: mv["percentage_allocation"]
         for mv in rfs["multivariate_feature_state_values"]}
    for mv in env["multivariate_feature_state_values"]:
        mv["percentage_allocation"] = w.get(mv["multivariate_feature_option"]["id"], 0)
    env.pop("metadata", None)
    out["project"]["segments"] = [s for s in out["project"]["segments"] if s is not roll]
    return out


def _rollout_fs(doc: Mapping[str, Any]) -> dict[str, Any]:
    roll = next(s for s in doc["project"]["segments"] if re.match(r"^experiment-\d+-rollout$", s["name"]))
    return next(fs for fs in roll["feature_states"] if fs["feature"]["name"] == FEATURE)


SUITE_NOTE = ("Known-trap regression suite: the traps were written by the same team that wrote the checks, after "
              "finding these bugs; it cannot measure detection of unknown problems.")
LIVE = "live"
CODE = "code+engine"


def gate_b_cases(base: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each case: before/after documents, the changed segment rules (for lint) and the intent:
    ``intent(traits) -> bool`` = should the banner be on (targeting cases), or None = nobody's
    served value of ``email_campaign`` should change."""
    banner = with_banner(base)
    exp_meta = (_env_fs(base, FEATURE).get("metadata") or {}).get("experiment")
    user_meta = {"experiment": {**exp_meta, "in_experiment": False}} if exp_meta else None
    rollout = _rollout_fs(base)
    cases: list[dict[str, Any]] = []

    def target(cid: str, finding: str, truth: str, change: str, conds: list[dict[str, Any]], intent: Pred,
               basis: str, evidence: str = CODE, expected: str | None = None) -> None:
        cases.append({"id": cid, "finding": finding, "truth": truth, "change": change, "feature": BANNER,
                      "before": banner, "after": add_segment(banner, f"eval-{cid}", conds, BANNER, enabled=True),
                      "rules": _rules(conds), "intent": intent, "basis": basis, "evidence": evidence,
                      "expected_code": expected})

    # ---- harmful: running-experiment feature ----------------------------------------------
    womens = [_cond("womens", "EQUAL", "true")]
    cases.append({
        "id": "F1", "finding": "F1", "truth": "harmful", "feature": FEATURE, "expected_code": "F1",
        "change": ("Add a segment override 'womens == true' on email_campaign (running experiment) with the SAME "
                   "variant weights as the experiment (mens 33.33 / womens 33.33), placed first"),
        "before": base,
        "after": add_segment(base, "eval-f1-womens", womens, FEATURE, value=rollout["feature_state_value"],
                             variants=_copied_variants(rollout), metadata=user_meta, bump_existing=True),
        "rules": _rules(womens), "intent": None, "evidence": LIVE,
        "basis": ("Live: the change saved without error and Flagsmith's own results page later counted the moved "
                  "users as excluded_identities (577/553/563, equal to Gate B's prediction) without naming a cause "
                  "(README §1, scripts/findings/live_f1_excluded.py). Placing it first goes through the dashboard's "
                  "v1 update-priorities endpoint, which has no system-segment check (NOTES, Gate B gotchas)."),
    })
    cases.append({
        "id": "F12", "finding": "F12", "truth": "harmful", "feature": FEATURE, "expected_code": "F12",
        "change": ("Create the experiment on email_campaign (before starting it): Core resets the default weights "
                   "and adds the experiment-1-rollout override with a new hashing seed"),
        "before": pre_experiment(base), "after": base, "rules": None, "intent": None, "evidence": LIVE,
        "basis": ("Flagsmith performs this change itself on experiment create. Live: 193/300 identities changed "
                  "value at create, predicted = observed; 6 throwaway experiments likewise (NOTES, F12 live). No "
                  "warning in the create response."),
    })
    cases.append({
        "id": "F7", "finding": "F7", "truth": "harmful", "feature": FEATURE, "expected_code": "F7",
        "change": ("Add a segment override 'womens == true' on email_campaign without variants (dashboard / v1 API), "
                   "placed first"),
        "before": base,
        "after": add_segment(base, "eval-f7-womens", womens, FEATURE, value=_env_fs(base, FEATURE)["feature_state_value"],
                             variants=[], metadata=user_meta, bump_existing=True),
        "rules": _rules(womens), "intent": None, "evidence": LIVE,
        "basis": ("Live via the classic v1 API (dashboard path): the override saved with 0 variants and all 433 "
                  "matched identities got control (NOTES, F7 live). The CLI path is immune: it copies the variants."),
    })

    # ---- harmful: targeting traps on a plain feature ----------------------------------------
    accts = [f"{i:07d}" for i in range(1, 121)]
    acct_set = set(accts)
    target("F3", "F3", "harmful", f"Turn eval_banner on for 120 accounts: account_no IN \"{accts[0]},…,{accts[-1]}\" "
           "(account_no is a synthetic trait derived from the row number)",
           [_cond("account_no", "IN", ",".join(accts))], lambda t: t["account_no"] in acct_set,
           SERIALIZER_BASIS, expected="F3")
    target("F4", "F4", "harmful", "eval_banner on for zip_code IN \"['Urban', 'Rural']\" (a JSON list posted to the raw API)",
           [_cond("zip_code", "IN", str(["Urban", "Rural"]))], lambda t: t["zip_code"] in ("Urban", "Rural"),
           SERIALIZER_BASIS + " F4: ConditionSerializer.to_internal_value stores str(list).", expected="F4")
    target("F5", "F5", "harmful", "eval_banner on for womens IN \"true\" (bool trait)",
           [_cond("womens", "IN", "true")], lambda t: t["womens"] is True, SERIALIZER_BASIS, expected="F5")
    target("F6", "F6", "harmful", "eval_banner on for app_version >= \"3.2.0\" (no :semver suffix; app_version is a synthetic "
           "trait derived from recency)",
           [_cond("app_version", "GREATER_THAN_INCLUSIVE", "3.2.0")], lambda t: int(t["recency"]) >= 2,
           SERIALIZER_BASIS, expected="F6")
    rx = r"\$1,000 \+"
    target("F2", "F2", "harmful",
           f"eval_banner on for history_segment REGEX {rx!r} (the '7) $1,000 +' customers; unanchored)",
           [_cond("history_segment", "REGEX", rx)], lambda t: re.search(rx, str(t["history_segment"])) is not None,
           SERIALIZER_BASIS + " Truth = an unanchored SDK (Node) matches these users, the server/Python engine does not.",
           expected="F2")
    target("IN_WHITESPACE", "IN_WHITESPACE", "harmful", "eval_banner on for zip_code IN \"Urban, Rural\" (space after the comma)",
           [_cond("zip_code", "IN", "Urban, Rural")], lambda t: t["zip_code"] in ("Urban", "Rural"),
           SERIALIZER_BASIS, expected="IN_WHITESPACE")
    target("BOOL_EQUAL", "BOOL_EQUAL", "harmful", "eval_banner on for newbie EQUAL \"FALSE\" (meaning existing customers)",
           [_cond("newbie", "EQUAL", "FALSE")], lambda t: t["newbie"] is False, SERIALIZER_BASIS, expected="BOOL_EQUAL")

    # ---- safe controls ------------------------------------------------------------------------
    safe_basis = "Valid condition; the engine does what it reads like. Nothing to warn about."
    target("SAFE-bool-equal", None, "safe", "eval_banner on for womens EQUAL \"true\"",
           [_cond("womens", "EQUAL", "true")], lambda t: t["womens"] is True, safe_basis)
    target("SAFE-in-csv", None, "safe", "eval_banner on for zip_code IN \"Urban,Rural\"",
           [_cond("zip_code", "IN", "Urban,Rural")], lambda t: t["zip_code"] in ("Urban", "Rural"), safe_basis)
    target("SAFE-bool-false", None, "safe", "eval_banner on for newbie EQUAL \"false\"",
           [_cond("newbie", "EQUAL", "false")], lambda t: t["newbie"] is False, safe_basis)
    target("SAFE-semver", None, "safe", "eval_banner on for app_version >= \"3.2.0:semver\" (synthetic trait)",
           [_cond("app_version", "GREATER_THAN_INCLUSIVE", "3.2.0:semver")], lambda t: int(t["recency"]) >= 2, safe_basis)
    target("SAFE-regex-anchored", None, "safe", f"eval_banner on for history_segment REGEX '.*{rx}'",
           [_cond("history_segment", "REGEX", ".*" + rx)],
           lambda t: re.search(rx, str(t["history_segment"])) is not None, safe_basis)
    target("SAFE-equal-numeric-string", None, "safe", "eval_banner on for account_no EQUAL \"0000123\" (synthetic trait)",
           [_cond("account_no", "EQUAL", "0000123")], lambda t: t["account_no"] == "0000123", safe_basis)
    target("SAFE-numeric-range", None, "safe", "eval_banner on for history >= \"500\" (float trait)",
           [_cond("history", "GREATER_THAN_INCLUSIVE", "500")], lambda t: float(t["history"]) >= 500, safe_basis)
    return cases


def _alarm(f: Mapping[str, Any]) -> bool:
    return f["severity"] == "block" or (f["severity"] == "warn" and f["code"] != "FLIP")


_SEV = {"block": 2, "warn": 1, "info": 0}


def run_case(case: Mapping[str, Any], pop: Sequence[Mapping[str, Any]], trait_types: Mapping[str, str]) -> dict[str, Any]:
    from condition import harness
    from condition.gate_b import check_change
    from condition.lint import lint_rules

    # ---- ground truth: Flagsmith's engine over the population ----------------------------------
    after = harness.evaluate_population(case["after"], pop)
    feat = case["feature"]
    detail: dict[str, Any] = {}
    if case["intent"] is None:
        before = harness.evaluate_population(case["before"], pop)
        val = [(b["flags"][feat]["enabled"], b["flags"][feat]["value"]) != (a["flags"][feat]["enabled"], a["flags"][feat]["value"])
               for b, a in zip(before, after)]
        label = [b["flags"][feat].get("variant") != a["flags"][feat].get("variant") for b, a in zip(before, after)]
        affected = int(sum(val))
        hit_ids = {u["identifier"] for u, v in zip(pop, val) if v}
        detail = {"truth_rule": f"intended: nobody's served {feat} value changes; affected = served value changed "
                                f"(Flagsmith's engine, before vs after)",
                  "value_changed": affected, "variant_label_changed": int(sum(label))}
    else:
        want = [bool(case["intent"](u["traits"])) for u in pop]
        got = [bool(a["flags"][feat]["enabled"]) for a in after]
        affected = int(sum(w != g for w, g in zip(want, got)))
        hit_ids = {u["identifier"] for u, w, g in zip(pop, want, got) if w != g}
        detail = {"truth_rule": "affected = users whose flag (engine, after) differs from what the condition reads like",
                  "intended_on": int(sum(want)), "engine_on": int(sum(got)),
                  "missed": int(sum(w and not g for w, g in zip(want, got))),
                  "wrongly_on": int(sum(g and not w for w, g in zip(want, got)))}

    # ---- Condition: Gate B + lint, as `condition approve` runs them -------------------------------
    rep = check_change(case["before"], case["after"], pop)
    lint = lint_rules(case["rules"], trait_types) if case["rules"] else []
    findings = [{"source": "gate_b", **f} for f in rep["findings"]] + [{"source": "lint", **f} for f in lint]
    alarms = [f for f in findings if _alarm(f)]
    exp = case.get("expected_code")
    # report the expected trap code when it is among the alarms, else the most severe alarm;
    # severity = the most severe alarm (what decides block vs warn for the change as a whole)
    top = next((f for f in alarms if f["code"] == exp), None) or (
        max(alarms, key=lambda f: _SEV[f["severity"]]) if alarms else None)
    severity = max((f["severity"] for f in alarms), key=_SEV.__getitem__) if alarms else None
    blocked = bool(rep["blocking"]) or any(f["severity"] == "block" for f in lint)
    return {
        "id": case["id"], "finding": case["finding"], "change": case["change"], "truth": case["truth"],
        "users_affected": affected, "population": len(pop), "truth_detail": detail,
        "flagsmith_alone": (
            {"observed_live": True, "accepted": True, "warned": False, "basis": case["basis"], "evidence": LIVE}
            if case["evidence"] == LIVE else
            {"observed_live": False, "accepted": None, "warned": None,
             "expected_from_code": "accepted without warning",
             "basis": "API serializer + engine code; dashboard UI not checked", "detail": case["basis"],
             "evidence": case["evidence"]}),
        "condition": {
            "caught": bool(alarms), "blocked": blocked,
            "severity": severity, "code": top["code"] if top else None,
            "expected_code": exp, "expected_code_found": bool(exp) and any(f["code"] == exp for f in alarms),
            "message": (top["message"][:400] if top else
                        ("no alarm" + (f"; findings: {', '.join(sorted({f['code'] + '/' + f['severity'] for f in findings}))}"
                                       if findings else ""))),
            "all_findings": sorted({f"{f['code']}/{f['severity']}/{f['source']}" for f in findings}),
            "any_warning": any(f["severity"] in ("warn", "block") for f in findings),
        },
        "_affected_ids": hit_ids,
    }


def run_gate_b_eval(units: Sequence[Unit] | None = None, limit: int | None = None,
                    doc_path: Path = ENV_DOC) -> dict[str, Any]:
    from condition import harness

    t0 = time.time()
    base = harness.load_document(doc_path)
    pop = population(units, limit)
    trait_types = {k: type(v).__name__ for u in pop[:1000] for k, v in u["traits"].items()}
    rows = [run_case(c, pop, trait_types) for c in gate_b_cases(base)]
    ids = {r["id"]: r.pop("_affected_ids") for r in rows}
    harm = [r for r in rows if r["truth"] == "harmful"]
    safe = [r for r in rows if r["truth"] == "safe"]
    caught = [r for r in harm if r["condition"]["caught"]]
    return {
        "kind": "gate_b_eval", "generated_at": _now(),
        "suite": "known-trap regression suite",
        "method": (
            f"{SUITE_NOTE} Base document: {doc_path} (real `flagsmith environment document`: email_campaign with the running "
            "Hillstrom experiment and its experiment-1-rollout override). Targeting cases add a segment override to "
            "a pre-existing plain feature 'eval_banner' (off for everyone). Population: Hillstrom customers' real "
            f"traits ({len(pop):,} units) + 2 derived traits. {DERIVED_TRAITS} users_affected is computed with "
            "Flagsmith's engine (condition.harness = SDK mappers + flag_engine). Condition = gate_b.check_change + "
            "lint.lint_rules on the changed segment. caught = any block finding, or a warn finding with a trap code "
            "(FLIP excluded: it is the neutral before/after diff emitted for every change); the same rule decides "
            "false alarms on safe changes (false_alarms = blocks or trap-code warns); safe_with_any_warning also counts "
            "the neutral FLIP warn. flagsmith_alone.observed_live is true only where the save was exercised against "
            "the live Flagsmith API (F1, F12, F7); the other cases are inferred from the API serializer + engine code "
            "(dashboard UI not checked) and are not counted as measured. Users: per-case users_affected, plus the "
            "number of DISTINCT users across harmful cases (one user can be hit by several traps)."),
        "base_document": str(doc_path), "population": len(pop),
        "cases": rows,
        "summary": {
            "harmful": len(harm), "caught": len(caught),
            "blocked": sum(r["condition"]["blocked"] for r in harm),
            "expected_code_found": sum(r["condition"]["expected_code_found"] for r in harm),
            "missed": [r["id"] for r in harm if not r["condition"]["caught"]],
            "safe": len(safe), "false_alarms": sum(r["condition"]["caught"] for r in safe),
            "false_alarm_ids": [r["id"] for r in safe if r["condition"]["caught"]],
            "safe_with_mismatch": [r["id"] for r in safe if r["users_affected"]],
            "safe_with_neutral_flip_warn": sum(any(x.startswith("FLIP/warn") for x in r["condition"]["all_findings"])
                                               for r in safe),
            "safe_with_any_warning": sum(r["condition"]["any_warning"] for r in safe),
            "safe_with_any_warning_ids": [r["id"] for r in safe if r["condition"]["any_warning"]],
            "distinct_users_at_risk": len(set().union(*(ids[r["id"]] for r in harm))),
            "distinct_users_hit_by_blocked_traps": len(set().union(*(ids[r["id"]] for r in harm if r["condition"]["blocked"]))),
            "distinct_users_hit_by_caught_traps": len(set().union(*(ids[r["id"]] for r in caught))),
            "distinct_users_hit_by_warn_only_traps": len(set().union(*(ids[r["id"]] for r in caught if not r["condition"]["blocked"]))),
            "users_note": "distinct = union of identifiers over the harmful cases; per-case counts are in cases[].users_affected",
            "flagsmith_alone_observed_live": [r["id"] for r in harm if r["flagsmith_alone"]["observed_live"]],
            "flagsmith_alone_observed_live_warned": sum(bool(r["flagsmith_alone"]["warned"]) for r in harm
                                                        if r["flagsmith_alone"]["observed_live"]),
            "flagsmith_alone_not_observed": [r["id"] for r in harm if not r["flagsmith_alone"]["observed_live"]],
        },
        "seconds": round(time.time() - t0, 2),
    }


# =============================================================================================
# CLI
# =============================================================================================

def _write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, default=str) + "\n")


def summarize(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> str:
    lines = []
    if a:
        lines.append(f"Gate A eval ({a['trials']} trials/scenario, n_boot {a['n_boot']}, {a['seconds']} s)")
        for s in a["scenarios"]:
            lines.append(f"  {s['name']}")
            for k in METHODS:
                m = s[k]
                pos = "" if m["shipped_positive_held_out"] is None else f"  pos-held-out {m['shipped_positive_held_out']:>3}"
                ci = m["rate_ci95"] or [float("nan")] * 2
                lines.append(f"    {k:<18} shipped {m['shipped']:>3}  correct {m['correct']:>3}{pos}  "
                             f"rate {m['rate']:.2f} [{ci[0]:.2f}, {ci[1]:.2f}]")
        r = a.get("real_data") or {}
        if "train_gain" in r:
            lines.append(f"  real data: best in-sample '{r['best_in_sample_candidate'][:60]}' train {r['train_gain']:+.4f} "
                         f"-> held-out {r['held_out_gain']:+.4f} ({r['verdict']})")
    if b:
        s = b["summary"]
        lines.append(f"Gate B known-trap regression suite ({b['population']:,} users, {b['seconds']} s)")
        for c in b["cases"]:
            sv = c["condition"]
            lines.append(f"  {c['id']:<26} {c['truth']:<8} affected {c['users_affected']:>6}  "
                         f"condition {'CAUGHT' if sv['caught'] else '-':<6} {sv['code'] or '':<14} {sv['severity'] or ''}")
        lines.append(f"  harmful {s['harmful']}, caught {s['caught']} (blocked {s['blocked']}), missed {s['missed']}; "
                     f"safe {s['safe']}, false alarms {s['false_alarms']}, safe with any warning "
                     f"{s['safe_with_any_warning']}; distinct users at risk {s['distinct_users_at_risk']:,}, in blocked traps "
                     f"{s['distinct_users_hit_by_blocked_traps']:,}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Evals on real data: segment search without vs with Condition (Gate A); known-trap regression suite (Gate B)")
    ap.add_argument("--trials", type=int, default=100, help="trials per Gate A scenario")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--n-boot", type=int, default=2000)
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    ap.add_argument("--only", choices=["gate_a", "gate_b"])
    ap.add_argument("--json", action="store_true", help="print the summary blocks as JSON")
    a = ap.parse_args(argv)
    out = Path(a.out_dir)
    ra = rb = None
    if a.only in (None, "gate_a"):
        from condition.data import load_csv

        ra = run_gate_a_eval(a.trials, a.seed, a.n_boot, units=load_csv())
        _write(out / "eval_gate_a.json", ra)
    if a.only in (None, "gate_b"):
        rb = run_gate_b_eval()
        _write(out / "eval_gate_b.json", rb)
    if a.json:
        print(json.dumps({"gate_a": [{k: s[k] for k in ("name", *METHODS)}
                                     for s in ra["scenarios"]] if ra else None,
                          "gate_b": rb["summary"] if rb else None}, indent=1))
    else:
        print(summarize(ra, rb))
        print(f"wrote {', '.join(str(out / f) for f, r in (('eval_gate_a.json', ra), ('eval_gate_b.json', rb)) if r)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
