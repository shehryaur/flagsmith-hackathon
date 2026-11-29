"""Gate A: is the held-out gain real? (PLAN §3.2 stage 4)

* Candidates are **complete policies** (every unit gets an arm) compared with stated baselines
  (every single arm of the declared context, served to everyone). A subgroup effect alone
  never passes.
* Value = inverse-propensity estimate on the frozen test set, self-normalised (Hajek):
  ``sum_i w_i y_i / sum_i w_i`` over units whose logged arm equals the policy's arm,
  ``w_i = 1 / propensity_i``. With Hillstrom's constant 1/3 this is "mean outcome among units
  whose arm == the policy's arm". The send cost is a known function of the policy, so it is
  subtracted exactly: ``value = hajek(outcome) - c * share_sent``.
* Paired bootstrap over test units (seeded, the same resamples for every policy) gives the
  CI of candidate - baseline. A candidate must beat **every** baseline (intersection-union
  test: its p-value is the largest over baselines; the binding baseline is reported).
* Holm across the non-baseline candidates (the frozen family), one-sided, alpha 0.05.
* Power: the bootstrap SE of the paired difference is the actual design's standard error (k
  arms, IPS weights, the units where the two policies differ). Minimum detectable effect at
  80% power = (z_{1-alpha_holm} + z_{0.8}) * SE. If a candidate neither passes nor is ruled out
  (CI upper bound < min_effect) and its MDE > min_effect: NOT_ENOUGH_DATA with n required.
* Primary outcome binary; spend reported as a secondary gain with its own bootstrap CI.
* In-sample (train) gain shown next to held-out gain, for contrast only.

Conditions are evaluated by Flagsmith's own engine (``flag_engine`` ``context_matches_condition``,
traits mapped by ``flagsmith.mappers``) once per distinct trait value; only the AND/OR of the
DNF is composed here. ``condition.compile`` + ``tests/test_compile.py`` certify end-to-end that
the compiled segments assign the same variant through the full engine.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
from flag_engine.segments.evaluator import context_matches_condition
from flagsmith.mappers import resolve_trait_values

from condition.data import CONTROL
from condition.types import Condition, Policy, Rule, Unit

ALPHA = 0.05
POWER = 0.80
N_BOOT = 2000
_Z = NormalDist()


# ---- policy -> arms, through the engine ----------------------------------------------------

class UnitIndex:
    """Units with cached, engine-evaluated condition masks."""

    def __init__(self, units: Sequence[Unit]):
        self.units = units
        self.n = len(units)
        self._cols: dict[str, tuple[list[Any], np.ndarray]] = {}
        self._masks: dict[tuple[str, str, str], np.ndarray] = {}

    def column(self, prop: str) -> tuple[list[Any], np.ndarray]:
        """(distinct values, index of each unit's value); missing trait -> None."""
        if prop not in self._cols:
            pos: dict[Any, int] = {}
            vals: list[Any] = []
            idx = np.empty(self.n, dtype=np.intp)
            for i, u in enumerate(self.units):
                v = u["traits"].get(prop)
                k = (type(v).__name__, v)
                j = pos.get(k)
                if j is None:
                    j = pos[k] = len(vals)
                    vals.append(v)
                idx[i] = j
            self._cols[prop] = (vals, idx)
        return self._cols[prop]

    def condition_mask(self, c: Condition) -> np.ndarray:
        key = (c["property"], c["operator"], c["value"])
        if key not in self._masks:
            vals, idx = self.column(c["property"])
            hits = np.fromiter((engine_condition(c, v, c["property"]) for v in vals), bool, len(vals))
            self._masks[key] = hits[idx]
        return self._masks[key]

    def clause_mask(self, clause: Sequence[Condition]) -> np.ndarray:
        m = np.ones(self.n, dtype=bool)
        for c in clause:
            m &= self.condition_mask(c)
        return m

    def rule_mask(self, rule: Rule) -> np.ndarray:
        m = np.zeros(self.n, dtype=bool)
        for clause in rule["any_of"]:
            m |= self.clause_mask(clause)
        return m

    def assign(self, policy: Policy) -> np.ndarray:
        """Arm (string) served to each unit: first matching rule wins, else default."""
        out = np.full(self.n, None, dtype=object)
        free = np.ones(self.n, dtype=bool)
        for rule in policy["rules"]:
            hit = self.rule_mask(rule) & free
            out[hit] = rule["variant"]
            free &= ~hit
            if not free.any():
                break
        out[free] = policy["default"]
        return out


def engine_condition(c: Condition, value: Any, prop: str) -> bool:
    """One condition against one trait value, by Flagsmith's engine (SDK trait mapping)."""
    traits = resolve_trait_values({prop: value}) if value is not None else {}
    ctx = {"environment": {"key": "condition", "name": "condition"},
           "identity": {"identifier": "u", "key": "condition_u", "traits": traits or {}}}
    return bool(context_matches_condition(ctx, c, "condition"))  # type: ignore[arg-type]


# ---- estimator -----------------------------------------------------------------------------

class Design:
    """Logged arms, propensities and outcomes of a unit set, as arrays."""

    def __init__(self, units: Sequence[Unit]):
        self.index = UnitIndex(units)
        self.n = len(units)
        self.arm = np.array([u["arm"] for u in units], dtype=object)
        self.w = np.array([1.0 / u["propensity"] for u in units])
        self._y: dict[str, np.ndarray] = {}

    def y(self, outcome: str) -> np.ndarray:
        if outcome not in self._y:
            self._y[outcome] = np.array([float(u["outcomes"][outcome]) for u in self.index.units])
        return self._y[outcome]

    def components(self, policy: Policy, outcome: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Per-unit (w*y*match, w*match, sent) - the estimator is a ratio of their means."""
        served = self.index.assign(policy)
        match = (served == self.arm).astype(float)
        wm = self.w * match
        return wm * self.y(outcome), wm, (served != CONTROL).astype(float)


def value_of(a: np.ndarray, b: np.ndarray, s: np.ndarray, cost: float) -> float:
    return float(a.sum() / b.sum() - cost * s.mean()) if b.sum() else float("nan")


def estimate(policy: Policy, units: Sequence[Unit] | Design, outcome: str = "visit",
             cost: float = 0.0) -> dict[str, float]:
    d = units if isinstance(units, Design) else Design(units)
    a, b, s = d.components(policy, outcome)
    return {"value": value_of(a, b, s, cost), "n_matched": int((b > 0).sum()), "sent_rate": float(s.mean())}


class Bootstrap:
    """Paired nonparametric bootstrap: one set of seeded unit resamples shared by all policies."""

    def __init__(self, n: int, n_boot: int = N_BOOT, seed: int = 7, chunk: int = 250):
        self.n, self.n_boot, self.seed, self.chunk = n, n_boot, seed, chunk

    def draws(self, comps: list[tuple[np.ndarray, np.ndarray, np.ndarray]], cost: float) -> np.ndarray:
        """(n_boot, n_policies) bootstrap values."""
        cols = np.column_stack([c for comp in comps for c in comp])  # n x 3k
        rng = np.random.default_rng(self.seed)
        out = np.empty((self.n_boot, len(comps)))
        done = 0
        while done < self.n_boot:
            m = min(self.chunk, self.n_boot - done)
            counts = np.zeros((m, self.n))
            for r in range(m):
                counts[r] = np.bincount(rng.integers(0, self.n, self.n), minlength=self.n)
            sums = counts @ cols  # m x 3k
            a, b, s = sums[:, 0::3], sums[:, 1::3], sums[:, 2::3]
            with np.errstate(divide="ignore", invalid="ignore"):
                v = a / b - cost * s / self.n
            # a resample in which a policy matches no unit has no defined value: mark it NaN and
            # let the nan-aware statistics skip it (SubQ review #1), never let it poison the SE.
            out[done:done + m] = np.where(b > 0, v, np.nan)
            done += m
        return out


def holm(pvals: dict[str, float], alpha: float = ALPHA) -> dict[str, dict[str, float | bool]]:
    order = sorted(pvals, key=lambda k: (pvals[k], k))
    k = len(order)
    out: dict[str, dict[str, float | bool]] = {}
    still = True
    adj_prev = 0.0
    for rank, name in enumerate(order):
        thr = alpha / (k - rank)
        rej = still and pvals[name] <= thr
        still = rej
        adj_prev = max(adj_prev, min(1.0, (k - rank) * pvals[name]))
        out[name] = {"threshold": thr, "rejected": rej, "p_adjusted": adj_prev}
    return out


# ---- Gate A --------------------------------------------------------------------------------

def _diff_stats(diff_point: float, boot_diff: np.ndarray) -> dict[str, float]:
    boot_diff = boot_diff[np.isfinite(boot_diff)]
    if boot_diff.size < 2:
        return {"diff": diff_point, "ci_low": float("nan"), "ci_high": float("nan"), "upper95": float("nan"),
                "se": float("nan"), "p_value": 1.0, "p_boot": 1.0}
    se = float(np.std(boot_diff, ddof=1))
    lo, hi = (float(x) for x in np.percentile(boot_diff, [2.5, 97.5]))  # displayed, two-sided 95%
    upper95 = float(np.percentile(boot_diff, 95))  # one-sided bound used for the "rule out" decision
    # one-sided H0: diff <= 0. Normal approximation with the bootstrap SE (smooth, so Holm's small
    # thresholds are resolvable). A zero-variance difference never passes (SubQ review, minor).
    p = 1.0 - _Z.cdf(diff_point / se) if se > 0 else 1.0
    p_boot = (1 + float((boot_diff <= 0).sum())) / (boot_diff.size + 1)  # reported alongside
    return {"diff": diff_point, "ci_low": lo, "ci_high": hi, "upper95": upper95, "se": se,
            "p_value": p, "p_boot": p_boot}


def run_gate_a(policies: Sequence[Policy], train_units: Sequence[Unit], test_units: Sequence[Unit], *,
               outcome: str = "visit", cost: float = 0.0, min_effect: float = 0.01,
               secondary: Sequence[str] = ("spend",), alpha: float = ALPHA, n_boot: int = N_BOOT,
               seed: int = 7) -> dict[str, Any]:
    """One report-card row per policy (baselines included, marked BASELINE)."""
    t0 = time.time()
    names = [p["name"] for p in policies]
    if len(set(names)) != len(names):
        raise ValueError("policy names must be unique")
    base = [p for p in policies if p["source"] == "baseline"]
    cands = [p for p in policies if p["source"] != "baseline"]
    if not base:
        raise ValueError("at least one baseline policy is required")

    test, train = Design(test_units), Design(train_units)
    bs = Bootstrap(test.n, n_boot, seed)

    comps = {p["name"]: test.components(p, outcome) for p in policies}
    val = {k: value_of(*c, cost) for k, c in comps.items()}
    draws = bs.draws([comps[k] for k in names], cost)
    col = {k: i for i, k in enumerate(names)}
    tr_val = {p["name"]: value_of(*train.components(p, outcome), cost) for p in policies}
    best_tr_base = max(tr_val[b["name"]] for b in base)
    # the recommended baseline is chosen on TRAIN, never on the held-out set (SubQ review #3)
    best_base = max(base, key=lambda b: tr_val[b["name"]])["name"]

    sec: dict[str, dict[str, Any]] = {}
    for so in secondary:
        sc = {k: test.components(p, so) for k, p in zip(names, policies)}
        sv = {k: value_of(*c, 0.0) for k, c in sc.items()}
        sd = bs.draws([sc[k] for k in names], 0.0)
        sec[so] = {"value": sv, "draws": sd}

    zcrit_power = _Z.inv_cdf(POWER)
    per: dict[str, dict[str, Any]] = {}
    for p in cands:
        k = p["name"]
        vs = {}
        for b in base:
            bk = b["name"]
            vs[bk] = _diff_stats(val[k] - val[bk], draws[:, col[k]] - draws[:, col[bk]])
        binding = max(vs, key=lambda bk: (vs[bk]["p_value"], -vs[bk]["diff"]))
        per[k] = {"vs": vs, "binding": binding, "p": vs[binding]["p_value"]}
    corr = holm({k: v["p"] for k, v in per.items()}, alpha)

    rows: list[dict[str, Any]] = []
    for p in policies:
        k = p["name"]
        tv = estimate(p, test, outcome, cost)
        g: dict[str, Any] = {
            "objective": outcome if not cost else f"{outcome} - {cost:g}*sent",
            "value": val[k], "train_value": tr_val[k],
            "n_matched": tv["n_matched"], "sent_rate": tv["sent_rate"],
        }
        if p["source"] == "baseline":
            g["gain"] = val[k] - val[best_base]
            g["train_gain"] = tr_val[k] - best_tr_base
            rows.append({"candidate": k, "source": "baseline", "gate_a": g, "gate_b": None,
                         "verdict": "BASELINE",
                         "reason": "best baseline (chosen on train)" if k == best_base else "reference policy"})
            continue
        info = per[k]
        bk = info["binding"]
        st = info["vs"][bk]
        h = corr[k]
        # design threshold fixed in advance (Bonferroni over the frozen candidate set), not the
        # observed Holm rank: otherwise the MDE is post-hoc power (SubQ review #5).
        z_alpha = _Z.inv_cdf(1 - alpha / max(1, len(cands)))
        mde = (z_alpha + zcrit_power) * st["se"]
        n_req = math.ceil(test.n * (mde / min_effect) ** 2) if min_effect > 0 else 0
        enough = mde <= min_effect
        g.update({
            "baseline": bk, "baseline_value": val[bk],
            "gain": st["diff"], "ci": [st["ci_low"], st["ci_high"]], "se": st["se"],
            "p_value": st["p_value"], "p_boot": st["p_boot"], "holm_threshold": h["threshold"], "holm_p_adjusted": h["p_adjusted"],
            "holm_rejected": h["rejected"],
            "train_gain": tr_val[k] - best_tr_base,
            "vs_baseline": info["vs"],
            "power": {"enough": enough, "mde": mde, "min_effect": min_effect,
                      "n_test": test.n, "n_required": max(n_req, test.n) if not enough else n_req,
                      "more_data_factor": (mde / min_effect) ** 2 if min_effect > 0 else 0.0},
        })
        for so, s in sec.items():
            sd = s["draws"][:, col[k]] - s["draws"][:, col[bk]]
            sd = sd[np.isfinite(sd)]
            lo, hi = np.percentile(sd, [2.5, 97.5])
            g.setdefault("secondary", {})[so] = {"gain": s["value"][k] - s["value"][bk],
                                                 "ci": [float(lo), float(hi)], "baseline": bk}
        num = (f"{st['diff']:+.4f} vs {bk} (95% CI {st['ci_low']:+.4f} to {st['ci_high']:+.4f}, "
               f"p={st['p_value']:.2g}, Holm threshold {h['threshold']:.2g})")
        if st["se"] == 0 and st["diff"] == 0:
            verdict, reason = "REFUSED", f"identical to {bk} on every test unit"
        elif h["rejected"]:
            verdict, reason = "PASS", f"beats every baseline: {num}"
        elif st["upper95"] < min_effect:
            verdict, reason = "REFUSED", (f"no held-out gain worth shipping: {num}; one-sided 95% upper "
                                          f"bound {st['upper95']:+.4f} < min effect {min_effect:g}")
        elif not enough:
            verdict, reason = "NOT_ENOUGH_DATA", (
                f"inconclusive at this n: {num}; the CI includes both 0 and the min effect {min_effect:g}. "
                f"Detectable effect at 80% power ~{mde:.4f}; at least ~{n_req:,} test units "
                f"(~{(mde / min_effect) ** 2:.1f}x, a lower bound: assumes the same policy and SE ~ 1/sqrt(n))")
        else:
            verdict, reason = "REFUSED", f"not significant after Holm: {num}"
        rows.append({"candidate": k, "source": p["source"], "gate_a": g, "gate_b": None,
                     "verdict": verdict, "reason": reason})

    passed = [r for r in rows if r["verdict"] == "PASS"]
    if passed:
        top = max(passed, key=lambda r: r["gate_a"]["value"])
        rec = {"action": "ship_policy", "policy": top["candidate"],
               "text": f"ship '{top['candidate']}' (held-out {top['gate_a']['gain']:+.4f} vs {top['gate_a']['baseline']})"}
    else:
        rec = {"action": "dont_segment", "policy": best_base,
               "text": f"don't segment: ship '{best_base}' (no candidate beat it on held-out data)"}
    return {"objective": rows[0]["gate_a"]["objective"], "alpha": alpha, "n_boot": n_boot, "seed": seed,
            "n_train": train.n, "n_test": test.n, "best_baseline": best_base, "min_effect": min_effect,
            "multiplicity": f"Holm over {len(cands)} candidates, one-sided, intersection-union over "
                            f"{len(base)} baselines",
            "estimator": "Hajek IPS (self-normalised), known send cost subtracted exactly; paired bootstrap",
            "rows": rows, "recommendation": rec, "seconds": round(time.time() - t0, 2)}


def evaluate_policy(policy: Policy, test_units: Sequence[Unit], baseline_policies: Sequence[Policy],
                    objective: str = "visit", *, min_effect: float = 0.01, n_boot: int = N_BOOT,
                    seed: int = 7) -> dict[str, Any]:
    """INTERFACES.md single-policy view: {value, ci, vs_baseline, n_matched, power}."""
    from condition.prereg import parse_objective

    outcome, cost = parse_objective(objective)
    pol = dict(policy)
    if pol.get("source") == "baseline":
        pol["source"] = "human"
    r = run_gate_a([pol, *baseline_policies], test_units, test_units, outcome=outcome, cost=cost,  # type: ignore[list-item]
                   min_effect=min_effect, secondary=(), n_boot=n_boot, seed=seed)
    g = r["rows"][0]["gate_a"]
    return {"value": g["value"], "ci": g["ci"], "vs_baseline": g["vs_baseline"], "n_matched": g["n_matched"],
            "power": g["power"], "verdict": r["rows"][0]["verdict"], "reason": r["rows"][0]["reason"]}


# ---- pipeline entry ------------------------------------------------------------------------

def run(source: str = "csv", context: str = "global", seed: int = 7, test_frac: float = 0.5,
        out_dir: Path | str | None = None, force: bool = False, certify: bool = True,
        n_boot: int = N_BOOT) -> dict[str, Any]:
    """prereg -> candidates (train only) -> freeze -> Gate A on test -> report files."""
    from condition import candidates as cand
    from condition import report
    from condition.data import arm_counts, load_units
    from condition.prereg import prereg

    t0 = time.time()
    units, prov = load_units(source)
    out = Path(out_dir) if out_dir else Path("run") / context
    pr = prereg(units, context, seed, test_frac, source=prov, path=out / "prereg.json", force=force)
    ctx = pr.ctx
    train = pr.split(units)
    pols = cand.generate_candidates(train, ctx)
    h = pr.freeze_candidates(pols, force=force)
    (out / "candidates.json").write_text(json.dumps({"sha256": h, "policies": pols}, indent=1) + "\n")
    test = pr.test_units(units, pols)
    res = run_gate_a(pols, train, test, outcome=ctx.outcome, cost=ctx.cost_per_send,
                     min_effect=ctx.min_effect, secondary=ctx.secondary, n_boot=n_boot, seed=seed)
    if certify:
        from condition.compile import certify_policy

        feature = "email_campaign"
        byname = {p["name"]: p for p in pols}
        for row in res["rows"]:  # every candidate, every unit (train + test), Flagsmith's engine
            row["gate_a"]["engine_certified"] = certify_policy(byname[row["candidate"]], units, feature)
    res.update({
        "context": {**pr.context}, "source": prov, "arm_counts": arm_counts(units),
        "prereg": {"path": pr.path, "seed": pr.seed, "test_frac": pr.test_frac,
                   "test_ids_sha256": pr.test_ids_sha256, "created_at": pr.created_at,
                   "candidates_sha256": pr.candidates_sha256, "candidates_frozen_at": pr.candidates_frozen_at,
                   "test_set_opened_at": pr.test_set_opened_at},
        "total_seconds": round(time.time() - t0, 2),
    })
    report.write_reports(res, out)
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Condition Gate A: prereg -> candidates -> held-out test -> report card")
    ap.add_argument("--source", choices=["csv", "flagsmith"], default="csv")
    ap.add_argument("--context", default="global", help="global | womens_campaign")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--test-frac", type=float, default=0.5)
    ap.add_argument("--out", default=None, help="output dir (default run/<context>)")
    ap.add_argument("--n-boot", type=int, default=N_BOOT)
    ap.add_argument("--force", action="store_true", help="re-register / re-use the test set (recorded)")
    ap.add_argument("--no-certify", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    from condition import report

    res = run(a.source, a.context, a.seed, a.test_frac, a.out, a.force, not a.no_certify, a.n_boot)
    if a.json:
        print(json.dumps(report.to_json(res), indent=1, default=str))
    else:
        report.print_report(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
