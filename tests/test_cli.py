from __future__ import annotations

import json
import subprocess
import sys
import types

import pytest

from condition import cli

SUBCOMMANDS = ["run", "gate-b", "lint", "replay", "ingest", "approve", "apply", "rollback", "verify", "findings"]


def test_help_lists_every_subcommand():
    out = subprocess.run([sys.executable, "-m", "condition.cli", "--help"], capture_output=True, text=True, check=True).stdout
    for name in SUBCOMMANDS:
        assert f"    {name} " in out or f"    {name}\n" in out, name


@pytest.mark.parametrize("name", ["lint", "gate-b", "approve", "apply", "rollback", "verify", "findings"])
def test_own_subcommands_take_json(name, capsys):
    with pytest.raises(SystemExit):
        cli.main([name, "--help"])
    assert "--json" in capsys.readouterr().out


@pytest.mark.parametrize("name,module", [("run", "condition.gate_a"), ("replay", "condition.replay"),
                                         ("ingest", "condition.ingest")])
def test_passthrough_dispatch(name, module, monkeypatch):
    seen = {}
    fake = types.SimpleNamespace(main=lambda argv: seen.setdefault("argv", argv) and 3)
    monkeypatch.setattr(cli.importlib, "import_module", lambda m: fake if m == module else None)
    assert cli.main([name, "--json", "--x", "1"]) == 3
    assert seen["argv"] == ["--json", "--x", "1"]


def test_apply_dispatch_and_refusal_json(monkeypatch, capsys):
    import condition.apply as ap

    def refuse(*a, **k):
        raise ap.ApplyError("no approved plan at run/approved_plan.json")

    monkeypatch.setattr(ap, "apply", refuse)
    assert cli.main(["apply", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "no approved plan at run/approved_plan.json",
                                                   "refused": True}

    monkeypatch.setattr(ap, "apply", lambda run_dir, **k: {"plan_hash": "ab" * 32, "feature": "f", "created": [],
                                                          "log": "x", "kw": k, "run_dir": run_dir})
    assert cli.main(["apply", "--json", "--dry-run", "--run-dir", "r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["run_dir"] == "r" and out["kw"]["dry_run"] is True


def test_rollback_and_approve_dispatch(monkeypatch, capsys):
    import condition.apply as ap
    import condition.approve as av

    monkeypatch.setattr(ap, "rollback", lambda run_dir, **k: {"plan_hash": "c" * 64, "removed": [], "failed": [{"x": 1}]})
    assert cli.main(["rollback", "--json"]) == 1
    monkeypatch.setattr(av, "approve", lambda run_dir, **k: {"approved": k["assume_yes"], "plan_hash": "d"})
    assert cli.main(["approve", "--json", "--yes"]) == 0
    assert cli.main(["approve", "--json"]) == 1


def test_lint_dispatch(tmp_path, capsys):
    rules = tmp_path / "r.json"
    rules.write_text(json.dumps({"type": "ALL", "conditions": [
        {"property": "id", "operator": "REGEX", "value": "^00"}]}))
    rc = cli.main(["lint", str(rules), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc in (0, 2) and str(rules) in out
