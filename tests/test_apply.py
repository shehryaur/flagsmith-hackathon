"""approve/apply/rollback refusals and command sequences; the flagsmith CLI and API are mocked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from condition import apply as ap
from condition import approve as av
from condition.compile import to_environment_document

POLICY = {"name": "womens -> womens", "source": "human", "default": "control",
          "rules": [{"name": "w", "any_of": [[{"property": "womens", "operator": "EQUAL", "value": "true"}]],
                     "variant": "womens"}]}
BASELINE = {"name": "all mens", "source": "baseline", "default": "mens", "rules": []}
POP = [{"identifier": f"u{i}", "traits": {"womens": i % 2 == 0}} for i in range(20)]


class FakeCLI:
    """Records argv; answers the reads apply makes."""

    def __init__(self, features=("email_campaign",), segments=(), fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.features, self.segments, self.fail_on = list(features), list(segments), fail_on

    def __call__(self, argv, **kw):
        args = list(argv[1:])
        self.calls.append(args)
        out = ""
        if args[:2] == ["feature", "list"]:
            out = json.dumps([{"name": f} for f in self.features])
        elif args[:2] == ["segment", "list"]:
            out = json.dumps([{"name": s} for s in self.segments])
        rc = 1 if self.fail_on and self.fail_on in " ".join(args) else 0
        return subprocess.CompletedProcess(argv, rc, out, "boom" if rc else "")

    def writes(self):
        return [c for c in self.calls if c[1] not in ("list",)]


@pytest.fixture
def cli(monkeypatch):
    fake = FakeCLI()
    monkeypatch.setattr(ap.subprocess, "run", fake)
    monkeypatch.setattr(ap, "experiment_features", lambda cfg=None: {})
    return fake


def _doc():
    return to_environment_document([], "email_campaign", "none")


def _plan(tmp_path: Path, policy=POLICY, feature="email_campaign_policy", experiments=None, approve=True,
          allow_rebucket=False):
    plan = av.make_plan(policy, feature, doc_before=_doc(), population=POP, population_source="test",
                        experiments=experiments or {}, run_dir=tmp_path)
    ap.write_json(tmp_path / "plan.json", plan)
    if approve:
        av.approve(tmp_path, assume_yes=True, allow_rebucket=allow_rebucket, echo=lambda s: None,
                   experiments=experiments or {})
    return plan


def test_apply_refuses_without_approved_plan(tmp_path, cli):
    with pytest.raises(ap.ApplyError, match="no approved plan"):
        ap.apply(tmp_path)
    assert cli.calls == []


def test_apply_refuses_hash_mismatch(tmp_path, cli):
    _plan(tmp_path)
    p = tmp_path / "approved_plan.json"
    data = json.loads(p.read_text())
    data["specs"][0]["override"]["value"] = "mens"  # tampered after approval
    p.write_text(json.dumps(data))
    with pytest.raises(ap.ApplyError, match="hash mismatch"):
        ap.apply(tmp_path)
    assert cli.writes() == []


def test_apply_refuses_plan_hash_prefix_mismatch(tmp_path, cli):
    _plan(tmp_path)
    with pytest.raises(ap.ApplyError, match="refusing"):
        ap.apply(tmp_path, plan_hash_prefix="deadbeef")


def test_approve_refuses_blocking_gate_b(tmp_path, cli, monkeypatch):
    monkeypatch.setattr("condition.gate_b.check_change", lambda *a, **k: {
        "blocking": True, "flips": 7, "findings": [{"code": "F1", "severity": "block", "message": "re-bucket",
                                                    "count": 7, "examples": []}], "per_feature": {}})
    _plan(tmp_path, approve=False)
    with pytest.raises(av.ApprovalError, match="BLOCKING"):
        av.approve(tmp_path, assume_yes=True, echo=lambda s: None, experiments={})
    assert not (tmp_path / "approved_plan.json").exists()
    # approving over it needs --allow-rebucket at approve AND apply
    av.approve(tmp_path, assume_yes=True, allow_rebucket=True, echo=lambda s: None, experiments={})
    with pytest.raises(ap.ApplyError, match="blocking"):
        ap.apply(tmp_path)
    assert cli.writes() == []


def test_apply_refuses_running_experiment_on_target(tmp_path, cli, monkeypatch):
    _plan(tmp_path, feature="email_campaign")
    monkeypatch.setattr(ap, "experiment_features", lambda cfg=None: {"email_campaign": ["#1 running"]})
    with pytest.raises(ap.ApplyError, match="non-completed experiment"):
        ap.apply(tmp_path)
    assert cli.calls == []


def test_approve_refuses_running_experiment_and_non_tty(tmp_path, cli, monkeypatch):
    _plan(tmp_path, feature="email_campaign", approve=False)
    with pytest.raises(ap.ApplyError, match="non-completed experiment"):
        av.approve(tmp_path, assume_yes=True, echo=lambda s: None, experiments={"email_campaign": ["#1 running"]})
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(av.ApprovalError, match="human must approve"):
        av.approve(tmp_path, echo=lambda s: None, experiments={})
    assert av.approve(tmp_path, input_fn=lambda _: "n", echo=lambda s: None, experiments={})["approved"] is False


def test_apply_then_rollback_segment_policy(tmp_path, cli):
    _plan(tmp_path)
    res = ap.apply(tmp_path)
    w = cli.writes()
    assert [c[:2] for c in w] == [["feature", "create"], ["segment", "create"], ["flag", "update"]]
    assert w[0][2] == "email_campaign_policy" and "--value" in w[0] and w[0][w[0].index("--value") + 1] == "control"
    rules = json.loads(Path(w[1][w[1].index("--rules") + 1][1:]).read_text())
    assert isinstance(rules, dict) and rules["type"] == "ANY"  # one rule object, not the API list
    assert w[2][w[2].index("--value") + 1] == "womens" and "--type" in w[2] and "--priority" in w[2]
    assert len(res["created"]) == 3
    assert all(json.loads(line)["rc"] == 0 for line in (tmp_path / "apply_log.jsonl").read_text().splitlines())
    with pytest.raises(ap.ApplyError, match="not rolled back"):
        ap.apply(tmp_path)
    cli.calls.clear()
    rb = ap.rollback(tmp_path)
    assert [c[:2] for c in cli.calls] == [["flag", "delete"], ["segment", "delete"], ["feature", "delete"]]
    assert rb["rolled_back"] and not rb["failed"]
    with pytest.raises(ap.ApplyError, match="already rolled back"):
        ap.rollback(tmp_path)


def test_baseline_on_existing_feature_sets_and_restores_default(tmp_path, cli):
    doc = to_environment_document([], "email_campaign_policy", "control")
    plan = av.make_plan(BASELINE, "email_campaign_policy", doc_before=doc, population=POP,
                        population_source="test", experiments={}, run_dir=tmp_path)
    assert plan["specs"] == [] and plan["set_default"] == {"from": "control", "to": "mens"}
    ap.write_json(tmp_path / "plan.json", plan)
    av.approve(tmp_path, assume_yes=True, echo=lambda s: None, experiments={})
    cli.features.append("email_campaign_policy")
    ap.apply(tmp_path)
    assert cli.writes() == [["flag", "update", "email_campaign_policy", "--value", "mens", "--type", "string",
                             "--yes", "--no-input", "--json"]]
    cli.calls.clear()
    ap.rollback(tmp_path)
    assert cli.calls[0][:5] == ["flag", "update", "email_campaign_policy", "--value", "control"]


def test_failed_write_is_recorded_for_rollback(tmp_path, monkeypatch):
    fake = FakeCLI(fail_on="flag update")
    monkeypatch.setattr(ap.subprocess, "run", fake)
    monkeypatch.setattr(ap, "experiment_features", lambda cfg=None: {})
    _plan(tmp_path)
    with pytest.raises(ap.ApplyError, match="failed"):
        ap.apply(tmp_path)
    rec = json.loads((tmp_path / "applied.json").read_text())
    assert rec["created"] == [{"feature": "email_campaign_policy"},
                              {"segment": "condition-womens-womens-0"}]


def test_dry_run_writes_nothing(tmp_path, cli):
    _plan(tmp_path)
    res = ap.apply(tmp_path, dry_run=True)
    assert cli.writes() == [] and len(res["commands"]) == 3 and not (tmp_path / "applied.json").exists()


def test_load_policy_requires_override_for_non_pass(tmp_path):
    (tmp_path / "report.json").write_text(json.dumps({
        "recommendation": {"action": "dont_segment", "policy": "all mens", "text": "ship all mens"},
        "rows": [{"candidate": "all mens", "verdict": "BASELINE"},
                 {"candidate": "womens -> womens", "verdict": "NOT_ENOUGH_DATA", "reason": "needs n"}]}))
    (tmp_path / "candidates.json").write_text(json.dumps({"sha256": "x", "policies": [BASELINE, POLICY]}))
    pol, prov = av.load_policy(report=str(tmp_path))
    assert pol["name"] == "all mens" and prov["gate_a_verdict"] == "BASELINE"
    with pytest.raises(av.ApprovalError, match="NOT_ENOUGH_DATA"):
        av.load_policy(report=str(tmp_path), candidate="womens -> womens")
    with pytest.raises(av.ApprovalError):
        av.load_policy(report=str(tmp_path), candidate="womens -> womens", override_verdict="PASS", reason="x")
    _, prov = av.load_policy(report=str(tmp_path), candidate="womens -> womens",
                             override_verdict="NOT_ENOUGH_DATA", reason="demo")
    assert prov["override"] == {"verdict": "NOT_ENOUGH_DATA", "reason": "demo"}
