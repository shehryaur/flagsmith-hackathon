"""Execute an approved plan through the ``flagsmith`` CLI, and undo it (PLAN §3.2 stage 8, §3.3).

Every write is one ``flagsmith`` subprocess, appended to ``run/apply_log.jsonl`` with its exit
code. The only direct API call is a read: the experiments list, so we can refuse to touch a
feature with a non-completed experiment (an experiment's rollout override serves traffic from
*creation*, not start; NOTES ## Infra).

CLI flags used (checked against ``vendor/src/flagsmith-cli/internal/cmd`` and ``--help``, v2.0.0):

* ``feature create <name> --value V --enabled --description D``   (feature.go)
* ``segment create|update <name> --rules @file --description D`` - the file holds ONE
  SegmentRule object; the CLI wraps it in the API's list (segment.go ``rulesForWrite``)
* ``flag update <feature> --segment <name> --value V --type string --enable --priority N``
  (flag_update.go; a missing override is created, ``--type string`` stops "true"/"123" being
  sent as boolean/integer by ``inferFeatureValue``)
* ``flag delete <feature> --segment <name>``, ``segment delete <name>``, ``feature delete <name>``
* global ``--yes`` (skip confirmations) and ``--no-input`` (never prompt).
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

from condition import flagsmith_api

RUN_DIR = Path("run")
PLAN_NAME = "plan.json"
APPROVED_NAME = "approved_plan.json"
APPLIED_NAME = "applied.json"
LOG_NAME = "apply_log.jsonl"
FLAGSMITH_BIN = os.environ.get("FLAGSMITH_BIN") or "flagsmith"
_EXCERPT = 2000


class ApplyError(RuntimeError):
    """A refusal or a failed write. ``main`` prints it as one line, exit 1."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


SEALED_KEYS = ("feature", "create_feature", "environment_default", "set_default", "specs", "policy", "keep_split", "gate_b")


def plan_hash(plan: Mapping[str, Any]) -> str:
    """sha256 over what gets written (feature, feature creation, specs, policy) and the Gate B verdict."""
    return hashlib.sha256(canonical({k: plan.get(k) for k in SEALED_KEYS}).encode()).hexdigest()


def write_json(path: str | Path, value: Any, mode: int = 0o644) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return path


def read_json(path: str | Path, what: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ApplyError(f"no {what} at {path}") from None
    except json.JSONDecodeError as e:
        raise ApplyError(f"{path} is not valid JSON: {e}") from None


# ---- the CLI ---------------------------------------------------------------------------------

def cli_env() -> dict[str, str]:
    """Process env + ``.env`` (same precedence as ``flagsmith_api.config``), ``~/.local/bin`` on PATH."""
    env = {**os.environ, **flagsmith_api.config()}
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = env.get("PATH", "") + os.pathsep + local_bin
    return env


def run_cli(args: Sequence[str], *, log: str | Path | None = None, dry_run: bool = False,
            check: bool = False, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``flagsmith <args>``; log it (when ``log``); with ``dry_run`` only log and return rc 0."""
    argv = [FLAGSMITH_BIN, *map(str, args)]
    if dry_run:
        proc = subprocess.CompletedProcess(argv, 0, "", "")
    else:
        try:
            proc = subprocess.run(argv, env=dict(env or cli_env()), capture_output=True, text=True,
                                  timeout=120, check=False)
        except FileNotFoundError:
            raise ApplyError("the `flagsmith` CLI is not on PATH (curl -fsSL https://get.flagsmith.com | sh)") from None
    if log is not None:
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(canonical({"ts": now_iso(), "argv": argv, "rc": proc.returncode, "dry_run": dry_run,
                                "stdout": (proc.stdout or "")[-_EXCERPT:],
                                "stderr": (proc.stderr or "")[-_EXCERPT:]}) + "\n")
    if check and proc.returncode != 0:
        raise ApplyError(f"`{shlex.join(argv)}` failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:800]}")
    return proc


def cli_json(args: Sequence[str], **kw: Any) -> Any:
    proc = run_cli([*args, "--json"], check=True, **kw)
    try:
        return json.loads(proc.stdout or "null")
    except json.JSONDecodeError as e:
        raise ApplyError(f"`flagsmith {' '.join(args)} --json` returned non-JSON: {e}") from None


def environment_document(**kw: Any) -> dict[str, Any]:
    doc = cli_json(["environment", "document"], **kw)
    if not isinstance(doc, dict) or "feature_states" not in doc:
        raise ApplyError("`flagsmith environment document` did not return an environment document")
    return doc


def feature_exists(feature: str, **kw: Any) -> bool:
    names = {f.get("name") for f in cli_json(["feature", "list"], **kw) or []}
    return feature in names


def segment_names(**kw: Any) -> set[str]:
    return {s.get("name") for s in cli_json(["segment", "list"], **kw) or []}


# ---- the one API read: experiments -------------------------------------------------------------

def active_experiments(cfg: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Non-``completed`` experiments in the environment (``created`` already serves the rollout).

    Raises ApplyError if they can't be read: safety that can't be checked is not assumed."""
    cfg = dict(cfg or flagsmith_api.config())
    env_key = cfg.get("FLAGSMITH_CLIENT_ENVIRONMENT_KEY") or cfg.get("FLAGSMITH_ENVIRONMENT")
    if cfg.get("FLAGSMITH_ADMIN_TOKEN"):
        auth = f"Token {cfg['FLAGSMITH_ADMIN_TOKEN']}"
    else:
        host = cfg.get("FLAGSMITH_API_URL", "").split("//")[-1].replace(":", "_").replace(".", "_")
        key = cfg.get(f"FLAGSMITH_API_KEY_{host}") or cfg.get("FLAGSMITH_API_KEY")
        auth = f"Api-Key {key}" if key else ""
    if not env_key or not auth:
        raise ApplyError("cannot check for running experiments: no environment key / admin credential in .env")
    url = f"{cfg.get('FLAGSMITH_API_URL', 'http://localhost:8000').rstrip('/')}/api/v1/environments/{env_key}/experiments/"
    try:
        r = requests.get(url, headers={"Authorization": auth}, timeout=15)
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        raise ApplyError(f"cannot check for running experiments ({url}): {e}") from None
    items = data.get("results", []) if isinstance(data, dict) else data
    return [e for e in items if isinstance(e, dict) and e.get("status") != "completed"]


def experiment_features(cfg: Mapping[str, str] | None = None) -> dict[str, list[str]]:
    """{feature name: ["#1 running", ...]} for every non-completed experiment."""
    out: dict[str, list[str]] = {}
    for e in active_experiments(cfg):
        out.setdefault((e.get("feature") or {}).get("name", "?"), []).append(f"#{e.get('id')} {e.get('status')}")
    return out


def guard_running_experiment(feature: str, allow_rebucket: bool,
                             experiments: Mapping[str, list[str]] | None = None) -> list[str]:
    """Refuse (ApplyError) if ``feature`` has a non-completed experiment, unless allowed."""
    exps = (experiment_features() if experiments is None else experiments).get(feature, [])
    if exps and not allow_rebucket:
        raise ApplyError(
            f"refusing to write to {feature!r}: it has a non-completed experiment ({', '.join(exps)}). "
            "Any override re-buckets its identities (F1) and Flagsmith quarantines them. Deploy to a "
            "separate feature, or complete the experiment first; --allow-rebucket only after a human "
            "has seen the Gate B re-bucket count.")
    return exps


# ---- plan -> commands ------------------------------------------------------------------------

def rules_path(run_dir: Path, segment: str) -> Path:
    return run_dir / "rules" / f"{''.join(c if c.isalnum() or c in '-_' else '-' for c in segment)}.json"


def build_commands(plan: Mapping[str, Any], run_dir: Path, *, existing_segments: set[str],
                   feature_present: bool) -> list[dict[str, Any]]:
    """Ordered ``[{"args": [...], "creates": {...}|None}]``. ``creates`` records what rollback undoes."""
    from condition.compile import cli_rules_file

    feature = plan["feature"]
    cmds: list[dict[str, Any]] = []
    if not feature_present:
        cf = plan.get("create_feature")
        if not cf:
            raise ApplyError(f"feature {feature!r} does not exist and the plan does not create it")
        cmds.append({"args": ["feature", "create", feature, "--value", str(cf["value"]), "--enabled",
                              "--description", cf.get("description", "condition policy"), "--json"],
                     "creates": {"feature": feature}})
    elif plan.get("set_default"):  # baseline policy on an existing feature: change the environment default
        sd = plan["set_default"]
        cmds.append({"args": ["flag", "update", feature, "--value", str(sd["to"]), "--type", "string",
                              "--yes", "--no-input", "--json"], "creates": {"default": [feature, sd["from"]]}})
    for spec in plan["specs"]:
        seg, ov = spec["segment_name"], spec["override"]
        path = rules_path(run_dir, seg)
        verb = "update" if seg in existing_segments else "create"
        cmds.append({"args": ["segment", verb, seg, "--rules", f"@{path}", "--description",
                              f"condition plan {plan.get('plan_hash', '')[:12]}", "--json"],
                     "creates": {"segment": seg} if verb == "create" else None, "rules_file": str(path),
                     "rules": cli_rules_file(spec)})
        cmds.append({"args": ["flag", "update", feature, "--segment", seg, "--value", str(ov["value"]),
                              "--type", "string", "--enable" if ov.get("enabled", True) else "--disable",
                              "--priority", str(int(ov["priority"])), "--yes", "--no-input", "--json"],
                     "creates": {"override": [feature, seg]}})
    return cmds


def load_approved(run_dir: Path) -> dict[str, Any]:
    plan = read_json(run_dir / APPROVED_NAME, "approved plan (run `condition approve` first)")
    if not isinstance(plan, dict) or "plan_hash" not in plan or "approval" not in plan:
        raise ApplyError(f"{run_dir / APPROVED_NAME} is not an approved plan; run `condition approve`")
    if plan_hash(plan) != plan["plan_hash"]:
        raise ApplyError(f"{run_dir / APPROVED_NAME} was modified after approval (hash mismatch); re-approve")
    return plan


def apply(run_dir: str | Path = RUN_DIR, *, plan_hash_prefix: str | None = None, dry_run: bool = False,
          allow_rebucket: bool = False, echo: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Apply ``run/approved_plan.json``. Refuses: no plan, hash mismatch, ``--plan-hash`` mismatch,
    a blocking Gate B that the approval did not override, a running experiment on the feature."""
    run_dir = Path(run_dir)
    plan = load_approved(run_dir)
    feature, h = plan["feature"], plan["plan_hash"]
    if plan_hash_prefix and not h.startswith(plan_hash_prefix):
        raise ApplyError(f"approved plan is {h[:12]}, not {plan_hash_prefix}; refusing")
    gate_b = plan.get("gate_b") or {}
    rebucket = allow_rebucket and bool(plan["approval"].get("allow_rebucket"))
    if gate_b.get("blocking") and not rebucket:
        raise ApplyError("the approved plan's Gate B is blocking; needs --allow-rebucket at approve AND apply")
    guard_running_experiment(feature, rebucket)
    log = run_dir / LOG_NAME
    cmds = build_commands(plan, run_dir, existing_segments=segment_names(), feature_present=feature_exists(feature))
    if (run_dir / APPLIED_NAME).exists() and not dry_run:
        prev = read_json(run_dir / APPLIED_NAME, "applied record")
        if not prev.get("rolled_back_at") and not prev.get("dry_run"):
            raise ApplyError(f"plan {prev.get('plan_hash', '?')[:12]} is applied and not rolled back "
                             f"({run_dir / APPLIED_NAME}); `condition rollback` first")
    created: list[dict[str, Any]] = []
    record = {"plan_hash": h, "feature": feature, "started_at": now_iso(), "created": created, "dry_run": dry_run}
    try:
        for c in cmds:
            if "rules_file" in c:
                write_json(c["rules_file"], c["rules"])
            (echo or (lambda s: None))("$ flagsmith " + shlex.join(c["args"]))
            run_cli(c["args"], log=log, dry_run=dry_run, check=True)
            if c["creates"]:
                created.append(c["creates"])
    finally:
        record["finished_at"] = now_iso()
        if not dry_run:
            write_json(run_dir / APPLIED_NAME, record)  # even partial, so rollback can undo it
    return {"applied": not dry_run, "plan_hash": h, "feature": feature, "created": created,
            "commands": ["flagsmith " + shlex.join(c["args"]) for c in cmds], "log": str(log)}


def rollback(run_dir: str | Path = RUN_DIR, *, dry_run: bool = False,
             echo: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Undo exactly what ``run/applied.json`` says apply created, newest first: overrides
    (``flag delete``), segments, a changed environment default (restored), then the feature."""
    run_dir = Path(run_dir)
    rec = read_json(run_dir / APPLIED_NAME, "applied record (nothing to roll back)")
    if rec.get("rolled_back_at"):
        raise ApplyError(f"plan {rec['plan_hash'][:12]} was already rolled back at {rec['rolled_back_at']}")
    order = {"override": 0, "segment": 1, "default": 2, "feature": 3}
    created = list(enumerate(rec.get("created", [])))
    items = [c for _, c in sorted(created, key=lambda ic: (order[next(iter(ic[1]))], -ic[0]))]
    log, done, failed = run_dir / LOG_NAME, [], []
    for item in items:
        kind, ref = next(iter(item.items()))
        if kind == "override":
            args = ["flag", "delete", ref[0], "--segment", ref[1]]
        elif kind == "segment":
            args = ["segment", "delete", ref]
        elif kind == "default":
            args = ["flag", "update", ref[0], "--value", str(ref[1]), "--type", "string"]
        else:
            args = ["feature", "delete", ref]
        args += ["--yes", "--no-input"]
        (echo or (lambda s: None))("$ flagsmith " + shlex.join(args))
        proc = run_cli(args, log=log, dry_run=dry_run)
        (done if proc.returncode == 0 else failed).append(
            {kind: ref} if proc.returncode == 0 else {kind: ref, "rc": proc.returncode, "stderr": proc.stderr.strip()[:300]})
    if not dry_run and not failed:
        rec["rolled_back_at"] = now_iso()
        write_json(run_dir / APPLIED_NAME, rec)
    return {"rolled_back": not failed and not dry_run, "dry_run": dry_run, "plan_hash": rec["plan_hash"],
            "removed": done, "failed": failed}
