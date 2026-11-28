## Real errors

**(1) Bootstrap can silently return `nan` SE/CI, corrupting the verdict**
`gate_a.py:Bootstrap.draws` / `_diff_stats`. In `draws`, `a / b` is computed per resample; whenever a policy's matched weight sum `b` is 0 in a resample, that entry is `nan`/`inf`. `_diff_stats` then does `np.std(boot_diff, ddof=1)` and `np.percentile(...)`, which propagate `nan` for the whole comparison. `se=nan` → `p=nan` → `mde=nan` → `enough=False`, and `ci_high < min_effect` is `False` for `nan`, so the row silently becomes NOT_ENOUGH_DATA (or a bogus PASS if `se==0`). This hits policies with small matched subsets, exactly the ones most in need of a careful verdict.
Fix:
```python
with np.errstate(divide="ignore", invalid="ignore"):
    v = a / b - cost * s / self.n
out[done:done + m] = np.where(b > 0, v, np.nan)
...
se = float(np.nanstd(boot_diff, ddof=1))
lo, hi = (float(x) for x in np.nanpercentile(boot_diff, [2.5, 97.5]))
```

**(2) The p-value and the CI used for decisions come from different procedures**
`gate_a.py:_diff_stats` + verdict block in `run_gate_a`. PASS is decided by a Wald p (`1-Φ(diff/se)`), but the "rule out" branch uses the *two-sided percentile* CI: `st["ci_high"] < min_effect`. These can disagree (the normal-approx tail and the percentile CI are not the same functional), and the CI bound is a 97.5% one-sided bound being compared to a one-sided decision threshold, which is conservative but inconsistent with the reported p. A judge will point at a row where the CI excludes 0 but `p > threshold`, or vice versa.
Fix: use one set of one-sided quantities for all decisions, e.g.
```python
lo5, hi95 = (float(x) for x in np.percentile(boot_diff, [5, 95]))
p_boot = (1 + float((boot_diff <= 0).sum())) / (len(boot_diff) + 1)
# rule-out branch: elif hi95 < min_effect ...
```
and display `[lo5, hi95]` (or keep the 95% two-sided CI for display only and say so).

**(3) The recommendation's baseline is chosen on the test set**
`gate_a.py:run_gate_a`: `best_base = max(base, key=lambda b: val[b["name"]])`. This selects the baseline by held-out performance, so the "don't segment, ship all mens" recommendation is optimistic, and the baseline rows' `gain`/`reason` ("best baseline on test") encode that selection. It's a real (if mild) reuse of the test set in a pipeline that otherwise goes to great lengths to freeze before touching it.
Fix: `best_base = max(base, key=lambda b: tr_val[b["name"]])["name"]` (or report every baseline's test value and don't pick one).

**(4) "Paired" bootstrap is genuinely paired — and correctly so**
`Bootstrap.draws`: one seeded set of `counts` is shared by all policies, and each policy's *ratio* is recomputed per resample. This is the right thing and it matters a lot: the candidate and baseline match overlapping unit sets, so `Var(diff) = Var_c + Var_b - 2Cov`; independent bootstraps would drop the covariance and inflate the SE (roughly by √2 when the subsets nearly coincide), turning NOT_ENOUGH_DATA into PASS. No fix needed; keep it.

**(5) The power rule is post-hoc power in disguise**
`gate_a.py:run_gate_a`: `z_alpha = Φ⁻¹(1 - h["threshold"])` uses the *observed* Holm rank, and `se` is the observed paired SE. So MDE is a random, data-dependent quantity: a candidate with a small p lands in rank 0, gets a small threshold (large `z_alpha`), and is *more* likely to be labelled NOT_ENOUGH_DATA, while a candidate with a large p gets an easier MDE. That's backwards for a design statement and is the classic post-hoc-power trap (Hoenig & Heisey). `n_required = ceil(n·(mde/min_effect)²)` additionally assumes the same policy would be regenerated and the SE scales exactly as `1/√n`, which is optimistic.
Minimal fix: use a fixed family threshold for the design calculation,
```python
z_alpha = _Z.inv_cdf(1 - alpha / len(cands))   # not h["threshold"]
```
and phrase the verdict as *inconclusive*: “CI spans the minimum effect and MDE ≈ mde at 80% power; n_required is a lower bound (same policy, SE ∝ 1/√n).”

**(6) `evaluate_policy` passes the test set as the train set**
`gate_a.py:evaluate_policy`: `run_gate_a([pol, *baseline_policies], test_units, test_units, ...)`. Every `train_value`/`train_gain` in that view is computed on test rows, so the “in-sample vs held-out” contrast the interface advertises is meaningless (it is held-out vs held-out). Fix: pass actual train units, or set `train_gain=None` in that view.

Minor: `_diff_stats` returns `p=0` when `se==0 and diff>0`, which would PASS a zero-variance policy; guard it (`p=1.0` unless `diff>0` is backed by positive matched n). The Wald p with a bootstrap SE is also anti-conservative in the tails for a skewed ratio statistic; at n=32k it's fine, but report the bootstrap p alongside.

## Wording a judge will attack

- **PASS**: it means “Holm rejected the intersection-union null under a Wald approximation,” not “the policy is better.” The displayed percentile CI can contradict the p (see (2)).
- **NOT_ENOUGH_DATA**: it implies more data resolves it, but `n_required` assumes the *same* candidate survives regeneration on a larger train set. Say “inconclusive at this n,” not “needs exactly n≈104,800.”
- **womens_campaign “real direction”**: the held-out CI is −0.0017…+0.0092 (p=0.087); it includes 0 *and* the 0.005 minimum effect. The direction is consistent in-sample and held-out, but “real” overstates a CI that includes zero.
- Baseline rows labelled “best baseline on test” carry the test-selection of (3) into the narrative.

## Verdict

**Global: correct.** All-mens (test 0.1831, full data 0.1828) is the best arm; every candidate is REFUSED, and the PLAN hypothesis (womens→W else mens, 0.1776) is worse. “Ship mens” is the right call, though the recommendation should pick the baseline on train (3).

**womens_campaign: the “not enough data” part is correct; “real direction” is not.** At n=32k test the human policy is +0.0039 (CI −0.0017…+0.0092), and MDE ≈0.009 > 0.005, so it is genuinely inconclusive and even the required n is a lower bound (5). The honest phrasing is: *directionally consistent, inconclusive at n=32k; the effect is not distinguishable from zero or from the 0.005 minimum effect.* Nothing in the data supports calling the direction established.

The structural conclusions (no leakage before the freeze, correct SNIPS, correctly paired bootstrap, valid Holm over valid IU p-values) hold; the errors above are about how the verdicts are computed and worded at the margins, not about the main pipeline.