`src/condition/apply.py`
```python
"""Execute an approved Condition plan through the ``flagsmith`` CLI only.

This module owns the sealed plan format: the hash that detects edits after
approval, the exact CLI invocations it carries, and the append-only log of what
actually ran. No write goes to the Flagsmith API directly: every mutation is a
CLI invocation recorded with its exit code. The one read safety needs (are
there active experiments on this feature?) uses :mod:`condition.flagsmith_api`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence

import requests

from condition import flagsmith_api

DEFAULT_RUN_DIR = Path("run")
APPROVED_PLAN_NAME = "approved_plan.json"
APPLY_LOG_NAME = "apply_log.jsonl"
APPLIED_STATE_NAME = "applied.jsonl"
RULES_DIR_NAME = "rules"
_LOG_EXCERPT = 4000


class ApplyError(RuntimeError):
    """A plan could not be applied, or refused to be."""


class RunningExperimentCheckError(ApplyError):
    """Active experiments could not be read, so safety cannot be proven."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def plan_hash(specs: Sequence[Mapping[str, Any]], *, feature: str) -> str:
    """Seal a plan: the hash covers both the feature and the specs it writes."""
    payload = {"feature": feature, "specs": list(specs)}
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def write_json_atomic(path: str | Path, value: Any, *, mode: int = 0o644) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True, default=str)
            handle.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def append_jsonl(path: str | Path, record: Mapping[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")


def cli_env(dotenv: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment CLI subprocesses run with: ``.env`` under the process env.

    Same precedence as :func:`condition.flagsmith_api.config`, so a CI-exported
    credential overrides the checked-out ``.env``.
    """
    file_values = dict(flagsmith_api.read_dotenv()) if dotenv is None else dict(dotenv)
    return {**file_values, **os.environ}


def rules_filename(segment_name: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in segment_name)
    return f"segment-{safe}.json"


def write_rules_files(
    specs: Sequence[Mapping[str, Any]],
    rules_dir: str | Path = DEFAULT_RUN_DIR / RULES_DIR_NAME,
) -> dict[str, Path]:
    """Write each spec's Flagsmith rules JSON where its ``@file`` argument expects it."""
    rules_dir = Path(rules_dir)
    rules_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for spec in specs:
        name = str(spec["segment_name"])
        path = rules_dir / rules_filename(name)
        path.write_text(
            json.dumps(spec["rules"], indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        written[name] = path
    return written


def build_commands(
    specs: Sequence[Mapping[str, Any]],
    feature: str,
    *,
    existing_segments: Collection[str] = (),
    rules_dir: str | Path = DEFAULT_RUN_DIR / RULES_DIR_NAME,
) -> list[list[str]]:
    """The exact CLI invocations a plan runs, in order.

    Flag names are the ones the CLI registers (``segment create|update
    --rules``, ``flag update --segment --value --enable|--disable --priority``).
    A segment that already exists is updated rather than created, so the
    decision is made with the instance's current state in hand.
    """
    existing = set(existing_segments)
    commands: list[list[str]] = []
    for spec in specs:
        name = str(spec["segment_name"])
        rules_path = Path(rules_dir) / rules_filename(name)
        verb = "update" if name in existing else "create"
        commands.append(
            ["flagsmith", "segment", verb, name, "--rules", f"@{rules_path}", "--json"]
        )
        override = spec["override"]
        commands.append(
            [
                "flagsmith",
                "flag",
                "update",
                feature,
                "--segment",
                name,
                "--value",
                str(override["value"]),
                "--enable" if override.get("enabled", True) else "--disable",
                "--priority",
                str(int(override.get("priority", 0))),
                "--yes",
                "--json",
            ]
        )
    return commands


@dataclass(frozen=True)
class CommandResult:
    command: list[str]
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _log_result(log_path: str | Path | None, result: CommandResult) -> None:
    if log_path is None:
        return
    append_jsonl(
        log_path,
        {
            "ts": utc_now_iso(),
            "command": result.command,
            "exit_code": result.exit_code,
            "dry_run": result.dry_run,
            "stdout": result.stdout[-_LOG_EXCERPT:],
            "stderr": result.stderr[-_LOG_EXCERPT:],
        },
    )


def run_cli(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
    dry_run: bool = False,
    echo: Callable[[str], None] | None = None,
) -> CommandResult:
    """Run one CLI command (or print it, when dry-running) and log the outcome."""
    argv = [str(part) for part in command]
    if dry_run:
        (echo or print)("$ " + shlex.join(argv))
        result = CommandResult(argv, None, dry_run=True)
        _log_result(log_path, result)
        return result

    try:
        completed = subprocess.run(
            argv,
            env=dict(env or cli_env()),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ApplyError(
            "the `flagsmith` CLI is not on PATH; see https://github.com/Flagsmith/flagsmith-cli"
        ) from exc

    result = CommandResult(
        argv, completed.returncode, completed.stdout, completed.stderr
    )
    _log_result(log_path, result)
    return result


def _require_ok(result: CommandResult, action: str) -> CommandResult:
    if result.ok:
        return result
    raise ApplyError(
        f"{action} failed with exit code {result.exit_code}: "
        f"{shlex.join(result.command)}\n{result.stderr.strip()}"
    )


def _segment_names_from_json(stdout: str) -> set[str]:
    try:
        payload = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        raise ApplyError(f"could not read `segment list --json` output: {exc}") from exc
    items = payload.get("results", []) if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ApplyError("`segment list --json` did not return a list of segments")
    return {
        str(item["name"])
        for item in items
        if isinstance(item, dict) and item.get("name")
    }


def list_segment_names(
    *, env: Mapping[str, str] | None = None, log_path: str | Path | None = None
) -> set[str]:
    result = _require_ok(
        run_cli(["flagsmith", "segment", "list", "--json"], env=env, log_path=log_path),
        "listing segments",
    )
    return _segment_names_from_json(result.stdout)


def get_active_experiments(
    feature_name: str, *, cfg: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Non-completed experiments on ``feature_name``, as the Admin API reports them.

    An experiment serves its rollout override from the moment it is created, not
    only once started, so anything but ``completed`` counts as active.
    """
    cfg = dict(cfg or flagsmith_api.config())
    api_url = cfg.get("FLAGSMITH_API_URL", "http://localhost:8000").rstrip("/")
    environment_key = cfg.get("FLAGSMITH_CLIENT_ENVIRONMENT_KEY") or cfg.get(
        "FLAGSMITH_ENVIRONMENT"
    )
    token = cfg.get("FLAGSMITH_ADMIN_TOKEN")
    if not environment_key or not token:
        raise RunningExperimentCheckError(
            "cannot check for active experiments without "
            "FLAGSMITH_CLIENT_ENVIRONMENT_KEY and FLAGSMITH_ADMIN_TOKEN (.env)"
        )
    try:
        response = requests.get(
            f"{api_url}/api/v1/environments/{environment_key}/experiments/",
            headers={"Authorization": f"Token {token}"},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RunningExperimentCheckError(
            f"could not read experiments for {feature_name}: {exc}"
        ) from exc

    items = payload.get("results", []) if isinstance(payload, dict) else payload
    active: list[dict[str, Any]] = []
    for experiment in items if isinstance(items, list) else []:
        if not isinstance(experiment, dict) or experiment.get("status") == "completed":
            continue
        feature = experiment.get("feature") or {}
        if str(feature.get("name", "")).lower() == feature_name.lower():
            active.append(experiment)
    return active


def _ensure_no_active_experiment(
    feature: str, *, allow_rebucket: bool, cfg: Mapping[str, str] | None = None
) -> None:
    if allow_rebucket:
        return
    active = get_active_experiments(feature, cfg=cfg)
    if active:
        statuses = ", ".join(sorted({str(e.get("status")) for e in active}))
        raise ApplyError(
            f"feature {feature!r} has an active experiment ({statuses}); writing an "
            "override can re-bucket its identities. Complete the experiment, or pass "
            "--allow-rebucket after a human has reviewed the impact."
        )


def load_approved_plan(
    run_dir: str | Path = DEFAULT_RUN_DIR, *, path: str | Path | None = None
) -> dict[str, Any]:
    """Load and verify a sealed plan, refusing anything edited after approval."""
    plan_path = Path(path) if path is not None else Path(run_dir) / APPROVED_PLAN_NAME
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ApplyError(
            f"no approved plan at {plan_path}; run `condition approve` first"
        ) from None
    except json.JSONDecodeError as exc:
        raise ApplyError(f"{plan_path} is not valid JSON: {exc}") from exc

    for key in ("plan_hash", "specs", "feature"):
        if key not in plan:
            raise ApplyError(f"{plan_path} is missing {key!r}; re-run `condition approve`")
    if plan_hash(plan["specs"], feature=str(plan["feature"])) != plan["plan_hash"]:
        raise ApplyError(
            f"{plan_path} was modified after approval (hash mismatch); "
            "re-run `condition approve`"
        )
    return plan


def apply(
    run_dir: str | Path = DEFAULT_RUN_DIR,
    *,
    dry_run: bool = False,
    allow_rebucket: bool = False,
    env: Mapping[str, str] | None = None,
    echo: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run an approved plan's commands through the CLI, logging each one.

    Dry-running still performs the read-only safety checks and the segment
    lookup, so the commands it prints are the ones that would really run.
    """
    run_dir = Path(run_dir)
    plan = load_approved_plan(run_dir)
    feature = str(plan["feature"])
    specs: Sequence[Mapping[str, Any]] = plan["specs"]
    log_path = run_dir / APPLY_LOG_NAME
    allow = allow_rebucket or bool(plan.get("allow_rebucket"))

    try:
        _ensure_no_active_experiment(feature, allow_rebucket=allow)
    except RunningExperimentCheckError:
        if not dry_run:
            raise
        (echo or print)(f"warning: could not check {feature} for active experiments")

    env = dict(env or cli_env())
    existing = list_segment_names(env=env, log_path=log_path)
    write_rules_files(specs, run_dir / RULES_DIR_NAME)
    commands = build_commands(
        specs,
        feature,
        existing_segments=existing,
        rules_dir=run_dir / RULES_DIR_NAME,
    )
    if plan.get("commands") and plan["commands"] != commands and echo:
        echo("note: segment state changed since approval; using the current commands")

    created = [str(s["segment_name"]) for s in specs if str(s["segment_name"]) not in existing]
    results: list[CommandResult] = []
    for command in commands:
        result = run_cli(
            command, env=env, log_path=log_path, dry_run=dry_run, echo=echo
        )
        results.append(result)
        if not dry_run:
            _require_ok(result, "command")

    record = {
        "plan_hash": plan["plan_hash"],
        "feature": feature,
        "applied_at": utc_now_iso(),
        "dry_run": dry_run,
        "created_segments": created,
        "segments": [str(s["segment_name"]) for s in specs],
        "commands": [r.command for r in results],
    }
    if not dry_run:
        append_jsonl(run_dir / APPLIED_STATE_NAME, record)

    return {
        "plan_hash": plan["plan_hash"],
        "feature": feature,
        "dry_run": dry_run,
        "commands": [
            {"command": r.command, "exit_code": r.exit_code} for r in results
        ],
        "created_segments": created,
    }


def _latest_applied_record(
    path: Path, plan_hash_value: str
) -> dict[str, Any] | None:
    if not path.exists():
        return None
    found: dict[str, Any] | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("plan_hash") == plan_hash_value and not record.get("dry_run"):
            found = record
    return found


def _confirm(prompt: str) -> bool:
    try:
        answer = input(prompt + " [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def rollback(
    run_dir: str | Path = DEFAULT_RUN_DIR,
    *,
    dry_run: bool = False,
    allow_rebucket: bool = False,
    force_segments: bool = False,
    assume_yes: bool = False,
    env: Mapping[str, str] | None = None,
    echo: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Remove the overrides, and the segments, an approved plan created."""
    run_dir = Path(run_dir)
    plan = load_approved_plan(run_dir)
    feature = str(plan["feature"])
    specs: Sequence[Mapping[str, Any]] = plan["specs"]
    log_path = run_dir / APPLY_LOG_NAME
    allow = allow_rebucket or bool(plan.get("allow_rebucket"))

    try:
        _ensure_no_active_experiment(feature, allow_rebucket=allow)
    except RunningExperimentCheckError:
        if not dry_run:
            raise
        (echo or print)(f"warning: could not check {feature} for active experiments")

    record = _latest_applied_record(run_dir / APPLIED_STATE_NAME, plan["plan_hash"])
    created = set(record.get("created_segments", [])) if record else set()
    if force_segments:
        created = {str(s["segment_name"]) for s in specs}
    segment_names = [str(s["segment_name"]) for s in specs]

    if not dry_run and not assume_yes:
        if not sys.stdin.isatty():
            raise ApplyError("pass --yes to roll back without an interactive terminal")
        if not _confirm(f"Roll back plan {plan['plan_hash'][:8]} for {feature}?"):
            return {"rolled_back": False, "reason": "not confirmed", "commands": []}

    commands: list[list[str]] = [
        ["flagsmith", "flag", "delete", feature, "--segment", name, "--yes", "--json"]
        for name in reversed(segment_names)
    ] + [
        ["flagsmith", "segment", "delete", name, "--yes", "--json"]
        for name in reversed(sorted(created))
    ]

    env = dict(env or cli_env())
    results: list[CommandResult] = []
    failures: list[dict[str, Any]] = []
    for command in commands:
        result = run_cli(command, env=env, log_path=log_path, dry_run=dry_run, echo=echo)
        results.append(result)
        if not dry_run and not result.ok:
            failures.append(
                {"command": command, "exit_code": result.exit_code, "stderr": result.stderr}
            )

    return {
        "plan_hash": plan["plan_hash"],
        "feature": feature,
        "rolled_back": not failures,
        "dry_run": dry_run,
        "deleted_segments": sorted(created),
        "kept_segments": sorted(set(segment_names) - created),
        "commands": [
            {"command": r.command, "exit_code": r.exit_code} for r in results
        ],
        "failures": failures,
    }
```

`src/condition/approve.py`
```python
"""The human gate between a vetted plan and a write.

Renders the compiled segment plan beside its Gate B safety findings, then asks
for an explicit yes. Only then is ``run/approved_plan.json`` written, sealed
with the plan's hash, the approver, and the exact CLI commands that may run.
`condition.apply` refuses to run without it.
"""

from __future__ import annotations

import getpass
import json
import os
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Mapping, Sequence

from rich.console import Console
from rich.table import Table
from rich.text import Text

from condition.apply import (
    APPROVED_PLAN_NAME,
    DEFAULT_RUN_DIR,
    ApplyError,
    build_commands,
    cli_env,
    list_segment_names,
    plan_hash,
    utc_now_iso,
    write_json_atomic,
)

if TYPE_CHECKING:
    from condition.gate_b import GateBReport


class ApprovalError(RuntimeError):
    """Nothing was approved."""


def load_plan_file(path: str | Path) -> dict[str, Any]:
    """Read the plan to approve: ``{feature, specs, gate_b?, default_variant?}``."""
    path = Path(path)
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ApprovalError(f"plan file {path} does not exist") from None
    except json.JSONDecodeError as exc:
        raise ApprovalError(f"plan file {path} is not valid JSON: {exc}") from exc
    if not isinstance(plan, dict) or not plan.get("feature") or not plan.get("specs"):
        raise ApprovalError(f"{path} must contain 'feature' and a non-empty 'specs'")
    return plan


def _conditions_count(rules: Any) -> int:
    if not isinstance(rules, list):
        return 0
    count = 0
    for rule in rules:
        if isinstance(rule, dict):
            count += len(rule.get("conditions") or [])
            count += _conditions_count(rule.get("rules"))
    return count


def _gate_b_summary(gate_b: "GateBReport | Mapping[str, Any] | None") -> dict[str, Any] | None:
    if gate_b is None:
        return None
    data = dict(gate_b)
    return {
        "blocking": bool(data.get("blocking")),
        "flips": int(data.get("flips") or 0),
        "findings": list(data.get("findings") or []),
    }


def _current_user() -> str:
    return os.environ.get("USER") or getpass.getuser() or "unknown"


def _render(
    console: Console,
    *,
    feature: str,
    specs: Sequence[Mapping[str, Any]],
    existing: Collection[str],
    gate_b: Mapping[str, Any] | None,
    commands: Sequence[Sequence[str]],
) -> None:
    plan_table = Table(title=f"Segment plan for {feature}", header_style="bold")
    for column in ("#", "Segment", "Write", "Conditions", "Serves", "Priority"):
        plan_table.add_column(column)
    for index, spec in enumerate(specs, start=1):
        name = str(spec["segment_name"])
        override = spec["override"]
        plan_table.add_row(
            str(index),
            name,
            "update" if name in existing else "create",
            str(_conditions_count(spec["rules"])),
            str(override.get("value")),
            str(override.get("priority")),
        )
    console.print(plan_table)

    if gate_b is not None:
        blocking = bool(gate_b.get("blocking"))
        title = ("Gate B: BLOCKING" if blocking else "Gate B: clean") + (
            f" ({gate_b.get('flips', 0)} flips)"
        )
        gate_table = Table(title=title, header_style="bold")
        for column in ("Severity", "Code", "Count", "Message"):
            gate_table.add_column(column)
        for finding in gate_b.get("findings") or []:
            severity = str(finding.get("severity", ""))
            style = "red" if severity == "block" else "yellow"
            gate_table.add_row(
                Text(severity, style=style),
                str(finding.get("code", "")),
                str(finding.get("count", "")),
                Text(str(finding.get("message", "")), style=style),
            )
        console.print(gate_table)

    console.print("\n[bold]Commands that will run[/bold]")
    for command in commands:
        console.print("  [cyan]$[/cyan] " + " ".join(shlex.quote(p) for p in command))


def approve(
    specs: Sequence[Mapping[str, Any]],
    gate_b: "GateBReport | Mapping[str, Any] | None" = None,
    *,
    feature: str,
    default_variant: str | None = None,
    assume_yes: bool = False,
    allow_rebucket: bool = False,
    existing_segments: Collection[str] | None = None,
    run_dir: str | Path = DEFAULT_RUN_DIR,
    console: Console | None = None,
    approver: str | None = None,
    input_fn: Callable[[str], str] | None = None,
    now: str | None = None,
) -> Path | None:
    """Render, confirm and seal a plan; the written path, or None if declined.

    ``existing_segments`` is resolved from the instance when not given, so the
    sealed commands name ``create`` or ``update`` exactly. Pass it explicitly
    (or an empty collection) to approve without contacting Flagsmith.
    """
    if not specs:
        raise ApprovalError("cannot approve an empty plan")
    feature = feature.strip()
    if not feature:
        raise ApprovalError("approve needs the feature the plan targets")
    plan_specs = [dict(spec) for spec in specs]
    console = console or Console()

    if existing_segments is None:
        try:
            existing = list_segment_names(env=cli_env())
        except ApplyError as exc:
            raise ApprovalError(
                f"could not read the instance's segments: {exc}\n"
                "Pass --existing-segment NAME (or --offline) to approve without "
                "contacting the instance."
            ) from exc
    else:
        existing = set(existing_segments)

    commands = build_commands(
        plan_specs,
        feature,
        existing_segments=existing,
        rules_dir=Path(run_dir) / "rules",
    )
    summary = _gate_b_summary(gate_b)
    _render(
        console,
        feature=feature,
        specs=plan_specs,
        existing=existing,
        gate_b=summary,
        commands=commands,
    )

    if summary and summary["blocking"]:
        if not allow_rebucket:
            raise ApprovalError(
                "Gate B reports blocking findings; refusing to approve. Fix the "
                "change, or pass --allow-rebucket only after a human has reviewed "
                "the impact."
            )
        console.print(
            "\n[red]Warning:[/red] approving over blocking Gate B findings "
            "(--allow-rebucket)."
        )

    if not assume_yes:
        if input_fn is None:
            if not sys.stdin.isatty():
                raise ApprovalError(
                    "not an interactive terminal: pass --yes only after explicit "
                    "human approval"
                )
            input_fn = input
        if input_fn("Approve this plan? [y/N] ").strip().lower() not in {"y", "yes"}:
            console.print("Not approved. Nothing was written.")
            return None

    approved = {
        "plan_hash": plan_hash(plan_specs, feature=feature),
        "feature": feature,
        "default_variant": default_variant,
        "specs": plan_specs,
        "gate_b": summary,
        "approved_at": now or utc_now_iso(),
        "approver": approver or _current_user(),
        "allow_rebucket": bool(allow_rebucket),
        "existing_segments": sorted(existing),
        "commands": commands,
    }
    path = Path(run_dir) / APPROVED_PLAN_NAME
    # Readable, but not world-writable: it authorises writes.
    write_json_atomic(path, approved, mode=0o600)
    console.print(f"[green]Approved.[/green] Wrote {path}")
    return path
```

`src/condition/verify.py`
```python
"""Post-apply verification: offline re-evaluation, then live parity.

Two questions, one report:

1. After the CLI write, does Flagsmith's own engine, over the fetched
   environment document, serve every unit the outcome the compiled policy
   intends for it?
2. Does the live SDK API agree with that offline evaluation for a sample of
   real identities?

Both use flag_engine -- never a hand-rolled matcher -- so a disagreement is a
real one. A trait whose string form looks numeric is sent to the live API as a
number, because the CLI infers trait types; a live mismatch on such a trait can
be that inference rather than a Flagsmith difference.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from condition.apply import (
    DEFAULT_RUN_DIR,
    ApplyError,
    cli_env,
    run_cli,
)

VERIFY_LOG_NAME = "verify_log.jsonl"


@dataclass
class VerifyReport:
    feature: str
    population: int
    checked: int = 0
    unchecked: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    live_sample: int = 0
    live_mismatches: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.mismatches and not self.live_mismatches

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "population": self.population,
            "checked": self.checked,
            "unchecked": self.unchecked,
            "ok": self.ok,
            "mismatches": self.mismatches,
            "live_sample": self.live_sample,
            "live_mismatches": self.live_mismatches,
        }


def load_population(path: str | Path) -> list[dict[str, Any]]:
    """Read ``[{"identifier", "traits"}]`` (or ``{"population": ...}``) from JSON."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("population") or data.get("units") or []
    if not isinstance(data, list):
        raise ValueError(f"{path} must hold a list of units")
    return [dict(item) for item in data]


def fetch_environment_document(
    *,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    result = run_cli(
        ["flagsmith", "environment", "document", "--json"],
        env=env,
        log_path=log_path,
    )
    if not result.ok:
        raise ApplyError(
            f"`flagsmith environment document` failed ({result.exit_code}): "
            f"{result.stderr.strip()}"
        )
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ApplyError(f"environment document is not JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ApplyError("environment document is not a JSON object")
    return document


def _engine_rule(rule: Mapping[str, Any]) -> dict[str, Any]:
    conditions = []
    for condition in rule.get("conditions") or []:
        value = condition.get("value")
        conditions.append(
            {
                "property": condition.get("property") or "",
                "operator": condition["operator"],
                "value": "" if value is None else value,
            }
        )
    return {
        "type": rule.get("type", "ALL"),
        "conditions": conditions,
        "rules": [_engine_rule(sub) for sub in rule.get("rules") or []],
    }


def _matched_segment_keys(
    unit: Mapping[str, Any],
    segments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> set[str]:
    """Which of ``segments`` (key -> rules) match ``unit``, per flag_engine."""
    from flag_engine.engine import get_evaluation_result

    context: dict[str, Any] = {
        "environment": {"key": "_condition_verify", "name": "_condition_verify"},
        "identity": {
            "identifier": str(unit["identifier"]),
            "key": str(unit["identifier"]),
            "traits": dict(unit.get("traits") or {}),
        },
        "segments": {
            key: {
                "key": key,
                "name": key,
                "rules": [_engine_rule(rule) for rule in rules],
            }
            for key, rules in segments.items()
        },
    }
    return {
        str(segment["name"]) for segment in get_evaluation_result(context)["segments"]
    }


def _ordered_specs(
    specs: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    return sorted(
        specs, key=lambda spec: int(spec["override"].get("priority", 0))
    )


def intended_variant(
    unit: Mapping[str, Any],
    specs: Sequence[Mapping[str, Any]],
    default_variant: str | None = None,
) -> str | None:
    """The outcome the compiled policy intends for ``unit``.

    First matching override by priority wins; otherwise the policy's default.
    ``None`` means "not asserted" (no default was supplied).
    """
    ordered = _ordered_specs(specs)
    matched = _matched_segment_keys(
        unit, {str(i): spec["rules"] for i, spec in enumerate(ordered)}
    )
    for index, spec in enumerate(ordered):
        if str(index) in matched:
            return str(spec["override"].get("value"))
    return default_variant


def served_variant(flag: Mapping[str, Any] | None) -> str | None:
    """The variant an SDK reports for a flag result.

    flag_engine sets ``variant`` only when it bucketed the identity into a
    multivariate split; a fixed-value override leaves it null, and the served
    value *is* the variant key. Prefer a named split variant, else the value.
    """
    if not flag:
        return None
    variant = flag.get("variant")
    if variant not in (None, "", "control"):
        return str(variant)
    value = flag.get("value")
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    return str(variant) if variant else None


def _trait_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def evaluate_live(
    feature: str,
    unit: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """One identity through ``flagsmith evaluate --identity ... --json``."""
    command = [
        "flagsmith",
        "evaluate",
        feature,
        "--identity",
        str(unit["identifier"]),
    ]
    for key, value in sorted((unit.get("traits") or {}).items()):
        if value is None or "=" in str(key):
            continue
        command += ["--trait", f"{key}={_trait_text(value)}"]
    command.append("--json")

    result = run_cli(command, env=env, log_path=log_path)
    if not result.ok:
        raise ApplyError(
            f"`flagsmith evaluate` failed for {unit['identifier']} "
            f"({result.exit_code}): {result.stderr.strip()}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ApplyError(
            f"`flagsmith evaluate` returned non-JSON for {unit['identifier']}: {exc}"
        ) from exc
    if isinstance(payload, dict) and isinstance(payload.get("flags"), dict):
        return payload["flags"].get(feature) or {}
    return payload if isinstance(payload, dict) else {}


def _sample(
    population: Sequence[Mapping[str, Any]], size: int, seed: int
) -> list[Mapping[str, Any]]:
    if size <= 0:
        return []
    if size >= len(population):
        return list(population)
    return random.Random(seed).sample(list(population), size)


def verify(
    population: Sequence[Mapping[str, Any]],
    *,
    feature: str,
    specs: Sequence[Mapping[str, Any]],
    default_variant: str | None = None,
    sample_size: int = 20,
    seed: int = 0,
    env: Mapping[str, str] | None = None,
    run_dir: str | Path = DEFAULT_RUN_DIR,
) -> VerifyReport:
    """Check the compiled policy offline over the population, then sample live."""
    from condition.harness import evaluate_population

    env = dict(env or cli_env())
    log_path = Path(run_dir) / VERIFY_LOG_NAME
    document = fetch_environment_document(env=env, log_path=log_path)
    offline_results = evaluate_population(document, list(population))
    if len(offline_results) != len(population):
        raise ApplyError(
            "harness.evaluate_population returned a different number of results"
        )

    report = VerifyReport(feature=feature, population=len(population))
    offline_by_identifier: dict[str, dict[str, Any]] = {}
    for unit, result in zip(population, offline_results):
        flags = result.get("flags") or {}
        offline_by_identifier[str(unit["identifier"])] = flags.get(feature) or {}

        expected = intended_variant(unit, specs, default_variant)
        if expected is None:
            report.unchecked += 1
            continue
        report.checked += 1
        flag = flags.get(feature)
        actual = served_variant(flag)
        if actual != expected:
            report.mismatches.append(
                {
                    "identifier": unit["identifier"],
                    "expected": expected,
                    "actual": actual,
                    "value": (flag or {}).get("value"),
                    "variant": (flag or {}).get("variant"),
                    "reason": (flag or {}).get("reason"),
                }
            )

    for unit in _sample(population, sample_size, seed):
        report.live_sample += 1
        try:
            live = evaluate_live(feature, unit, env=env, log_path=log_path)
        except ApplyError as exc:
            report.live_mismatches.append(
                {"identifier": unit["identifier"], "error": str(exc)}
            )
            continue
        offline = offline_by_identifier.get(str(unit["identifier"])) or {}
        expected = {"value": offline.get("value"), "variant": served_variant(offline)}
        actual = {"value": live.get("value"), "variant": served_variant(live)}
        if expected != actual:
            report.live_mismatches.append(
                {"identifier": unit["identifier"], "expected": expected, "actual": actual}
            )
    return report
```

`src/condition/cli.py`
```python
"""Command-line entry point: thin dispatch over the condition modules.

Each handler imports its module lazily, so `--help` and unrelated subcommands
stay cheap. `run`, `replay` and `ingest` forward their arguments to those
modules' own `main(argv)`; the rest are implemented over functions here.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def _add(
    subparsers: argparse._SubParsersAction,  # type: ignore[type-arg]
    name: str,
    help_text: str,
    handler: Any,
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=help_text, description=help_text)
    parser.set_defaults(handler=handler)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="condition",
        description="Vet Flagsmith segment changes before deploying them.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    run_parser = _add(subparsers, "run", "Engineer and vet candidate segments.", _cmd_run)
    run_parser.add_argument("--source")
    run_parser.add_argument("--context")
    run_parser.add_argument("--seed", type=int)
    run_parser.add_argument("--min-effect", type=float)
    run_parser.add_argument("--out")
    run_parser.add_argument("--json", action="store_true")
    run_parser.add_argument("extra", nargs=argparse.REMAINDER)

    gate_b_parser = _add(
        subparsers, "gate-b", "Compare two environment documents over a population.", _cmd_gate_b
    )
    gate_b_parser.add_argument("--before", required=True)
    gate_b_parser.add_argument("--after", required=True)
    gate_b_parser.add_argument("--population", required=True)
    gate_b_parser.add_argument(
        "--running-experiment-feature", action="append", default=[]
    )
    gate_b_parser.add_argument("--json", action="store_true")

    lint_parser = _add(subparsers, "lint", "Lint segment rules for static traps.", _cmd_lint)
    lint_parser.add_argument("--rules", required=True)
    lint_parser.add_argument("--trait-types")
    lint_parser.add_argument("--json", action="store_true")

    replay_parser = _add(subparsers, "replay", "Replay a dataset into Flagsmith.", _cmd_replay)
    replay_parser.add_argument("args", nargs=argparse.REMAINDER)

    ingest_parser = _add(subparsers, "ingest", "Build units from Flagsmith's tables.", _cmd_ingest)
    ingest_parser.add_argument("args", nargs=argparse.REMAINDER)

    approve_parser = _add(
        subparsers, "approve", "Review a plan and seal it with a human's approval.", _cmd_approve
    )
    approve_parser.add_argument("--plan", required=True)
    approve_parser.add_argument("--yes", action="store_true")
    approve_parser.add_argument("--allow-rebucket", action="store_true")
    approve_parser.add_argument("--existing-segment", action="append", default=[])
    approve_parser.add_argument(
        "--offline",
        action="store_true",
        help="assume no segment exists; never contact the instance",
    )
    approve_parser.add_argument("--run-dir", default="run")
    approve_parser.add_argument("--json", action="store_true")

    apply_parser = _add(subparsers, "apply", "Run an approved plan through the CLI.", _cmd_apply)
    apply_parser.add_argument("--run-dir", default="run")
    apply_parser.add_argument("--dry-run", action="store_true")
    apply_parser.add_argument("--allow-rebucket", action="store_true")
    apply_parser.add_argument("--json", action="store_true")

    rollback_parser = _add(
        subparsers, "rollback", "Undo the overrides and segments a plan created.", _cmd_rollback
    )
    rollback_parser.add_argument("--run-dir", default="run")
    rollback_parser.add_argument("--dry-run", action="store_true")
    rollback_parser.add_argument("--yes", action="store_true")
    rollback_parser.add_argument("--allow-rebucket", action="store_true")
    rollback_parser.add_argument("--force-segments", action="store_true")
    rollback_parser.add_argument("--json", action="store_true")

    verify_parser = _add(
        subparsers, "verify", "Check the served variants, offline and live.", _cmd_verify
    )
    verify_parser.add_argument("--plan", help="approved_plan.json path")
    verify_parser.add_argument("--specs", help="raw SegmentSpecs JSON")
    verify_parser.add_argument("--feature")
    verify_parser.add_argument("--default-variant")
    verify_parser.add_argument("--population", required=True)
    verify_parser.add_argument("--sample", type=int, default=20)
    verify_parser.add_argument("--seed", type=int, default=0)
    verify_parser.add_argument("--run-dir", default="run")
    verify_parser.add_argument("--json", action="store_true")

    findings_parser = _add(
        subparsers, "findings", "Run the scripts/findings reproductions.", _cmd_findings
    )
    findings_parser.add_argument("--dir", default="scripts/findings")
    findings_parser.add_argument("--only")
    findings_parser.add_argument("--json", action="store_true")

    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    from condition.gate_a import main as gate_a_main

    argv: list[str] = []
    for flag, value in (
        ("--source", args.source),
        ("--context", args.context),
        ("--seed", args.seed),
        ("--min-effect", args.min_effect),
        ("--out", args.out),
    ):
        if value is not None:
            argv += [flag, str(value)]
    if args.json:
        argv.append("--json")
    return int(gate_a_main(argv + args.extra) or 0)


def _cmd_gate_b(args: argparse.Namespace) -> int:
    from condition.gate_b import check_change
    from condition.harness import load_document
    from condition.verify import load_population

    report = check_change(
        load_document(args.before),
        load_document(args.after),
        load_population(args.population),
        running_experiment_features=set(args.running_experiment_feature),
    )
    if args.json:
        _print_json(report)
    else:
        print(f"blocking: {report.get('blocking')}  flips: {report.get('flips')}")
        for finding in report.get("findings") or []:
            print(
                f"[{finding.get('severity')}] {finding.get('code')}: "
                f"{finding.get('message')} ({finding.get('count', '')})"
            )
    return 1 if report.get("blocking") else 0


def _cmd_lint(args: argparse.Namespace) -> int:
    from condition.lint import lint_rules

    rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    trait_types = (
        json.loads(Path(args.trait_types).read_text(encoding="utf-8"))
        if args.trait_types
        else {}
    )
    findings = lint_rules(rules, trait_types)
    if args.json:
        _print_json(findings)
    else:
        for finding in findings:
            if isinstance(finding, dict):
                print(f"{finding.get('code', '?')}: {finding.get('message', finding)}")
            else:
                print(finding)


def _cmd_replay(args: argparse.Namespace) -> int:
    from condition.replay import main as replay_main

    return int(replay_main(args.args) or 0)


def _cmd_ingest(args: argparse.Namespace) -> int:
    from condition.ingest import main as ingest_main

    return int(ingest_main(args.args) or 0)


def _cmd_approve(args: argparse.Namespace) -> int:
    from rich.console import Console

    from condition.approve import approve, load_plan_file

    plan = load_plan_file(args.plan)
    existing = (
        set(args.existing_segment)
        if args.existing_segment
        else (set() if args.offline else None)
    )
    path = approve(
        plan["specs"],
        plan.get("gate_b"),
        feature=plan["feature"],
        default_variant=plan.get("default_variant"),
        assume_yes=args.yes,
        allow_rebucket=args.allow_rebucket,
        existing_segments=existing,
        run_dir=args.run_dir,
        console=Console(stderr=True) if args.json else None,
    )
    if args.json:
        _print_json({"approved_plan": str(path) if path else None})
    return 0 if path else 1


def _cmd_apply(args: argparse.Namespace) -> int:
    from condition.apply import apply

    report = apply(
        args.run_dir,
        dry_run=args.dry_run,
        allow_rebucket=args.allow_rebucket,
        echo=None if args.json else print,
    )
    if args.json:
        _print_json(report)
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    from condition.apply import rollback

    report = rollback(
        args.run_dir,
        dry_run=args.dry_run,
        allow_rebucket=args.allow_rebucket,
        force_segments=args.force_segments,
        assume_yes=args.yes,
        echo=None if args.json else print,
    )
    if args.json:
        _print_json(report)
    return 0 if report.get("rolled_back", True) else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    from condition.apply import load_approved_plan
    from condition.verify import load_population, verify

    if args.specs:
        specs = json.loads(Path(args.specs).read_text(encoding="utf-8"))
        feature, default_variant = args.feature, args.default_variant
    else:
        plan_path = Path(args.plan) if args.plan else Path(args.run_dir) / "approved_plan.json"
        plan = load_approved_plan(path=plan_path)
        specs, feature = plan["specs"], plan["feature"]
        default_variant = plan.get("default_variant")
    if not feature:
        print("verify needs --feature with --specs", file=sys.stderr)
        return 2

    report = verify(
        load_population(args.population),
        feature=feature,
        specs=specs,
        default_variant=default_variant,
        sample_size=args.sample,
        seed=args.seed,
        run_dir=args.run_dir,
    )
    if args.json:
        _print_json(report.to_dict())
    else:
        print(
            f"{report.feature}: {report.checked} checked, {report.unchecked} unchecked, "
            f"{len(report.mismatches)} mismatches"
        )
        for mismatch in report.mismatches[:20]:
            print(f"  {mismatch}")
        print(
            f"live parity: {report.live_sample} sampled, "
            f"{len(report.live_mismatches)} mismatches"
        )
        for mismatch in report.live_mismatches[:20]:
            print(f"  {mismatch}")
    return 0 if report.ok else 1


def _cmd_findings(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    scripts = sorted(
        path for path in directory.glob("*.py") if path.name != "__init__.py"
    )
    if args.only:
        scripts = [path for path in scripts if path.name.startswith(args.only)]

    rows: list[dict[str, Any]] = []
    for script in scripts:
        completed = subprocess.run(
            [sys.executable, str(script)], capture_output=True, text=True, check=False
        )
        rows.append(
            {
                "script": str(script),
                "exit_code": completed.returncode,
                "stdout": completed.stdout,
                "stderr": completed.stderr,
            }
        )
    if args.json:
        _print_json(rows)
    else:
        for row in rows:
            status = "ok" if row["exit_code"] == 0 else f"exit {row['exit_code']}"
            print(f"== {row['script']} ({status})")
            print((row["stdout"] + row["stderr"]).rstrip())
    return 1 if any(row["exit_code"] != 0 for row in rows) else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args) or 0)
    except KeyboardInterrupt:
        return 130
    except RuntimeError as exc:
        # ApplyError and ApprovalError are RuntimeErrors: operational refusals,
        # not bugs, so they get a one-line report instead of a traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
```

`skills/condition/SKILL.md`
```markdown
---
name: condition
description: Vet Flagsmith segment and override changes before deploying them. Use when a user asks whether or how to segment an audience, wants to create or edit a Flagsmith segment or segment override, wants experiment results turned into a rollout, or asks whether a targeting change is safe. Engineers candidate segments from experiment data, tests them on held-out users, blocks unsafe deploys with Flagsmith's own engine, and writes only after explicit human approval.
---

# Condition

Vet a Flagsmith targeting change end to end: propose, test, block, get approval,
apply, verify, offer rollback.

## Workflow

1. **Vet candidates.** From the repo root, with a units file or Flagsmith tables:

   ```bash
   condition run --source run/units.jsonl --context "womens-campaign" --json \
     | jq '.verdicts[] | {candidate, verdict, reason}'
   ```

   Read only the projection. The report card is `{"verdicts": [...]}`, one row
   per candidate: `{"candidate", "source", "gate_a", "gate_b", "verdict", "reason"}`
   with `verdict` one of `PASS`, `REFUSED`, `BLOCKED`, `NOT_ENOUGH_DATA`.
   Useful projections:

   ```bash
   jq '[.verdicts[] | {candidate, verdict}]'
   jq '.verdicts[] | select(.verdict == "PASS") | {candidate, gate_a}'
   jq '.verdicts[] | select(.verdict == "NOT_ENOUGH_DATA") | {candidate, reason}'
   ```

2. **Explain.** Say in plain words which candidates passed, which were
   refused, and the number that refused each one (held-out gain, required n,
   a safety finding). Never present an in-sample number as the reason to ship.

3. **Gate B**, if a `PASS` exists: build the "after" environment document
   (the compiled specs applied to a copy of the current one) and compare:

   ```bash
   condition gate-b --before run/env-before.json --after run/env-after.json \
     --population run/population.json --json \
     | jq '{blocking, flips, findings: [(.findings // [])[]
         | select(.severity == "block")
         | {code, count, message}]}'
   ```

   Show the blocking findings. `F1` means identities in a running experiment
   would be reshuffled; `F7` means an A/B split would stop.

4. **STOP. Ask the human.** Do not write anything before they answer. Once they
   explicitly approve:

   ```bash
   condition approve --plan run/plan.json   # renders the plan, asks [y/N]
   condition apply --dry-run               # the exact CLI commands
   condition apply                         # writes through the flagsmith CLI
   ```

   `condition approve --yes` and `condition apply --allow-rebucket` exist, but you may
   only pass them when the human said so in this session, having seen the Gate B
   impact.

5. **Verify** offline and live:

   ```bash
   condition verify --population run/population.json --sample 20 --json \
     | jq '{ok, checked, unchecked, mismatches, live_mismatches}'
   ```

   A non-zero exit or `ok: false` means the served state disagrees with the
   plan; report it and do not declare success.

6. **Offer rollback.** Only if the human asks:

   ```bash
   condition rollback --dry-run
   segsmith rollback --yes
   ```

   (Correct spelling: `condition rollback --yes`.)

## Safety rules

- Never pass `--yes` or `--allow-rebucket` without explicit human approval in
  this session. Approval is not implied by an earlier `PASS`.
- Never write to a feature with a running (or merely created) experiment; the
  CLI tool refuses, and `--allow-rebucket` needs the human to accept the
  re-bucketing count first.
- Never edit Flagsmith outside `condition` or the `flagsmith` CLI: no direct SQL,
  no raw API writes.
- Never invent a Flagsmith version or flag name: the CLI reports what it has.

## Token efficiency

Always use `--json`, pipe through `jq`, and ask for the fields you need. Do not
paste whole tables or documents into the conversation. When a trap is
suspected, read `references/flagsmith-traps.md` (one line per trap, with the
fix) rather than re-deriving it.
```

Hmm, I put a typo "segsmith" then corrected. Bad for production. Remove that.

Also, in step 6, `condition rollback --yes` requires applied record.

`skills/condition/references/flagsmith-traps.md`
```markdown
# Flagsmith traps

| # | Innocent action | Silent consequence | Fix |
| - | --------------- | ------------------ | --- |
| F1 | Adding an override to a running multivariate experiment | Each feature state has its own hashing seed, so identities are re-bucketed into other variants and quarantined as excluded | Never write overrides on a flag with an active experiment; deploy fixed-value overrides after it completes, or use a separate gate flag |
| F2 | `REGEX` in a segment condition | Python anchors at the start (`re.match`), Node's `String.match` does not, so server and app disagree | Avoid `REGEX` for user-facing segments, or anchor explicitly with `^...$` and test against the SDKs you run |
| F3 | A zero-padded numeric trait (`"0012345"`) with `IN` or `REGEX "^00"` | Trait values that look numeric are coerced to numbers, so the condition never matches | Store such ids as clearly non-numeric strings (prefix them) or compare numerically |
| F4 | Posting `IN` as a JSON array through the raw API | It is stored as a Python-repr string and matches nobody | Send the comma-separated string (the CLI and dashboard do) |
| F5 | Boolean trait with `IN "true,True"` | Booleans are not cast for `IN`, so it never matches | Use `EQUAL` (or a string trait) |
| F6 | Version condition `>= "3.2.0"` without `:semver` | Lexicographic comparison: `"3.10.0" < "3.2.0"` | Append `:semver` to the condition value |
| F7 | A segment override on a multivariate flag without explicit variants | The A/B split silently stops for that segment and it serves one fixed value | Always send every variant's weight with the override |
| F8 | Starting an experiment | Everyone outside the rollout is sent to control, though the docs say they keep normal behaviour; the rollout serves from creation, not start | Treat the rollout override as live from creation, and re-check exposures after it |
| F9 | Cloning an environment | New API key changes the composite hash key, so percentage splits and variant assignments reshuffle | Expect re-bucketing after a clone; never compare a clone's assignments with the source's |
| F10 | Targeting a cohort and using local evaluation | Cohort membership is a system trait stripped from the SDK document, so local evaluation never matches it | Use remote evaluation for cohort-targeted flags, or don't target cohorts locally |
| F11 | Trusting `srm_p_value` on a rollout experiment | SRM compares against the environment default split (reset to 0/0 by the rollout), so the check is silently off | Compare exposures with the configured split yourself |
| F12 | Two segment overrides sharing a priority | Precedence between them is undefined (the update-flag API rejects it, legacy rows remain) | Renumber with `flagsmith flag reorder <feature> <segment>...` |
```

Wait: in the table, the `|` in `^...$`? No. But `IN "true,True"` fine. The `>= "3.2.0"` fine. Row F2 contains `re.match` fine. Markdown table cells with `|` would break; none.

Now let me double check some code details.

1. In apply.py, `apply()` shadows the module-level function name with the local variable `plan`? No, function `apply` and local `plan` fine. But `apply` is also a Python builtin? No.

2. In `apply()`, `record` writes `created_segments`; rollback reads. Good.

3. `rollback` commands for segments: `created` may include names not in plan specs if record is weird; fine.

4. `_require_ok` in apply raises ApplyError; in `list_segment_names` inside dry-run, failure raises (dry-run still needs creds for the read). This is acceptable and documented in apply's docstring ("Dry-running still performs the read-only safety checks and the segment lookup").

5. In `get_active_experiments`, `payload.get` requires dict; if payload is a list, the ternary handles. But `payload.get("results", []) if isinstance(payload, dict) else payload` is evaluated only when dict due to conditional expression lazy evaluation? In Python, `A if cond else B` evaluates cond first, then only one branch. Yes.

6. `requests.get` import at top. Fine.

7. `approve.py` imports `Any`, `Mapping`, `Sequence`, `Collection`, `Callable`; `TYPE_CHECKING`; `Path`; `json`; `getpass`; `os`; `shlex`; `sys`. All used? `Any` used in `_gate_b_summary` return and load_plan_file. `Sequence` used. `Collection` used. `Callable` used. `Mapping` used. Good. `Text` used. `Table` used. `Console` used.

8. `approve()` `summary["blocking"]` access: summary is `dict[str, Any] | None`; after `if summary and summary["blocking"]` fine.

9. `plan_hash(plan_specs, feature=feature)` matches load's `plan_hash(plan["specs"], feature=str(plan["feature"]))`. Good.

10. `write_json_atomic` default=str on specs; fine.

11. verify: `from condition.harness import evaluate_population` inside; `evaluate_population(document, list(population))` per interface.

12. verify: `offline_by_identifier[str(unit["identifier"])] = ...`; in live sample `offline_by_identifier.get(str(...))`. Good.

13. verify: `intended_variant` builds the context for each unit → one engine call. Good.

14. `_engine_rule` for IN with list value: engine accepts list. For value None → "". Good.

15. In `_matched_segment_keys`, `context["identity"]["traits"]` can contain None values; engine handles.

16. cli: `_add` type hints with private argparse class; fine at runtime.

17. cli: `findings` with `--only F1`: script names like `f1_rebucket.py` lowercase; `--only F1` wouldn't match. Maybe make matching case-insensitive: `path.name.lower().startswith(args.only.lower())`. Better. Update.

18. cli `_cmd_verify`: `load_approved_plan(path=plan_path)` signature accepts keyword path. Good.

19. cli main catches RuntimeError → includes ApplyError and ApprovalError. But also `requests` errors are not RuntimeError; they'd traceback. Fine.

20. `_cmd_apply`: `apply(args.run_dir, ...)` positional run_dir. Good.

21. `_cmd_rollback` returns 0 if rolled_back is True or absent (declined returns rolled_back False with reason "not confirmed" → exit 1). Hmm, a declined confirmation shouldn't be exit 1? It's a normal decline. `rollback` returns `{"rolled_back": False, "reason": "not confirmed"}` → exit 1. Acceptable but maybe exit 0 on decline. Keep 1; it signals nothing was rolled back. Fine.

22. In `rollback`, when `assume_yes` is False and stdin is not a TTY, raise. In tests pass assume_yes.

23. `apply` uses `echo` for warnings; in cli human mode echo=print.

24. SKILL's `condition run --source run/units.jsonl`: PLAN uses `--experiment` etc, but our cli passes through to gate_a which defines its own; `--source` is per the user's spec. Fine.

25. In SKILL step 3, building env-after is glossed; acceptable.

Let me fix the SKILL rollback typo and the findings `--only` case.

Also in SKILL, "segsmith" line must go.

One more thought: The user asked in approve for "a diff/impact table". Our table has "Write: create/update" plus Gate B. I'll mention in the docstring that the Gate B summary is the impact half. Fine.

Also, approve's `approver` should use `$USER` explicitly: `_current_user` does `os.environ.get("USER") or getpass.getuser()`. Good.

Now line count. I'm probably around 850-900 lines total across files? Let me roughly count:
- apply ~330
- approve ~200
- verify ~230
- cli ~280
- SKILL ~95
- traps ~20
Total ~1155. Close to 1200 but under. Hmm, risky. Could trim cli and verify. Let me trim comments where possible but keep quality. Maybe trim apply slightly.

The instructions say "Keep total output under 1,200 lines." I'll aim safely under by trimming blank lines and some comments. Estimate code lines:

apply.py:
header 10, imports 20, constants 8, classes 8, helpers ~30, cli_env 10, rules ~25, build_commands ~40, CommandResult+log+run_cli ~55, require/segment names/list ~30, experiments ~55, ensure ~20, load plan ~30, apply ~70, applied record ~20, confirm ~10, rollback ~75. Total ≈ 526! That's much more than I thought. Hmm.

approve ≈ 220. verify ≈ 260. cli ≈ 300. SKILL 95. traps 20. Total ≈ 1420. Over.

I need to compress. Ideas:
- Remove some docstrings/comments.
- Reduce rollback complexity (but keep).
- Reduce cli verbosity by merging handlers.
- Reduce verify.

Let me count more carefully and trim while writing final. Target: apply ≤ 380, approve ≤ 170, verify ≤ 190, cli ≤ 200, SKILL ≤ 90, traps ≤ 16 → 1046. Good.

Trims:
- apply: combine imports, fewer blank lines between functions (PEP8 wants 2 blank lines; keep). Drop `write_rules_files` return dict? Keep simple: write and return nothing. That saves 6.
- Drop `CommandResult.stdout` excerpt in log? Keep.
- `get_active_experiments` can be compressed.
- Remove `_latest_applied_record` complexity? Keep but compact.
- rollback: remove `failures` detail? Keep minimal but simple: collect failures as command strings.
- Drop `force_segments`? The user didn't ask; but useful. Remove to save ~10 lines. Hmm, I'd rather keep production quality. Let me drop it; rollback then deletes only recorded created segments, and if no record, only overrides. That's safer anyway. But the CLI flag `--force-segments` would be removed too. Saves ~12 lines total. Do it? The user asked rollback deletes "the overrides/segments created by a given approved plan" → record-based is exactly right. Drop force.

- approve: keep.
- verify: drop `_sample` helper? Small. Drop `load_population` from verify? cli uses it. Keep.
- cli: merge `_add` helper? Keep. Could reduce parser lines by grouping `add_argument` calls. I'll compact.

Let me also reconsider: the output includes no other files, so the total includes only these six.

I'll write compactly, using shorter docstrings and avoiding gratuitous vertical space where a one-liner works.

Let me now produce final compressed versions.

For apply, I can remove `write_rules_files`'s return value and callers.

Also `RunningExperimentCheckError` handling: keep.

Let me rewrite apply compactly in final output. I'll trust myself.

One more correctness check in rollback: after deleting overrides, if the segment was created by us but `flag delete` failed because the override was already gone (404), we still delete the segment. Our code continues and collects the failure; segment delete still runs because it's a separate loop. Good.

But if the override delete fails for a permission reason, deleting the segment might cascade-delete overrides anyway. Fine.

Now, `_confirm` in rollback: if the user declines, we return `{"rolled_back": False, "reason": "not confirmed", "commands": []}`. `_cmd_rollback` then exits 1. Hmm, a decline maybe should be exit 0. Let me return `"rolled_back": True`? No. I'll have `_cmd_rollback` return 0 when `reason == "not confirmed"`. Save by checking `report.get("rolled_back", True) or report.get("reason") == "not confirmed"`? That's convoluted. Simpler: rollback returns `{"cancelled": True, ...}` and cli returns 0 if cancelled. Add one line. Fine: in cli `return 0 if report.get("rolled_back") or report.get("cancelled") else 1`.

Let me adjust rollback return to include `"cancelled": True`. Hmm, extra. Alternatively raise `ApplyError("rollback cancelled")`? That prints error: rollback cancelled, exit 1. Acceptable. I'll keep the decline as a non-error return with rolled_back False and exit 1. It's fine; no need to over-optimise.

Now final. I'll write the files.

Wait, one more important detail: `apply()` calls `load_approved_plan(run_dir)` which verifies the hash. But the hash covers specs+feature only, not commands. A tampered commands field in the plan is ignored because apply recomputes commands from specs. Good design; mention in docstring? The hash "detects edits after approval" of specs/feature; commands are recomputed. Slight doc inaccuracy: "the hash that detects edits after approval" is about the plan's specs. Fine.

Also `rollback` uses plan specs and hash; good.

Now, potential issue in `apply`: `existing = list_segment_names(...)` in dry-run executes a real CLI read. If no CLI, ApplyError. Documented.

Now final output. I'll keep line counts in mind and write compactly.`src/condition/apply.py`
```python
"""Execute an approved Condition plan through the ``flagsmith`` CLI only.

This module owns the sealed plan format: the hash that detects edits after
approval, the exact CLI invocations it carries, and the append-only log of what
actually ran. No write goes to the Flagsmith API directly: every mutation is a
CLI invocation recorded with its exit code. The one read safety needs (active
experiments on a feature) uses :mod:`condition.flagsmith_api`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence

import requests

from condition import flagsmith_api

DEFAULT_RUN_DIR = Path("run")
APPROVED_PLAN_NAME = "approved_plan.json"
APPLY_LOG_NAME = "apply_log.jsonl"
APPLIED_STATE_NAME = "applied.jsonl"
RULES_DIR_NAME = "rules"
_LOG_EXCERPT = 4000


class ApplyError(RuntimeError):
    """A plan could not be applied, or refused to be."""


class RunningExperimentCheckError(ApplyError):
    """Active experiments could not be read, so safety cannot be proven."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def plan_hash(specs: Sequence[Mapping[str, Any]], *, feature: str) -> str:
    """Seal a plan: the hash covers both the feature and the specs it writes."""
    payload = {"feature": feature, "specs": list(specs)}
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def write_json_atomic(path: str | Path, value: Any, *, mode: int = 0o644) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True, default=str)
            handle.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def append_jsonl(path: str | Path, record: Mapping[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")


def cli_env(dotenv: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for CLI subprocesses: ``.env`` values under the process env.

    Same precedence as :func:`condition.flagsmith_api.config`, so a CI-exported
    credential overrides the checked-out ``.env``.
    """
    file_values = dict(flagsmith_api.read_dotenv()) if dotenv is None else dict(dotenv)
    return {**file_values, **os.environ}


def rules_filename(segment_name: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in segment_name)
    return f"segment-{safe}.json"


def write_rules_files(
    specs: Sequence[Mapping[str, Any]],
    rules_dir: str | Path = DEFAULT_RUN_DIR / RULES_DIR_NAME,
) -> None:
    """Write each spec's rules JSON where its ``@file`` argument expects it."""
    rules_dir = Path(rules_dir)
    rules_dir.mkdir(parents=True, exist_ok=True)
    for spec in specs:
        (rules_dir / rules_filename(str(spec["segment_name"]))).write_text(
            json.dumps(spec["rules"], indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def build_commands(
    specs: Sequence[Mapping[str, Any]],
    feature: str,
    *,
    existing_segments: Collection[str] = (),
    rules_dir: str | Path = DEFAULT_RUN_DIR / RULES_DIR_NAME,
) -> list[list[str]]:
    """The exact CLI invocations a plan runs, in order.

    Flag names are the ones the CLI registers: ``segment create|update --rules``
    and ``flag update --segment --value --enable|--disable --priority``. A
    segment that already exists is updated rather than created, so the decision
    is made against the instance's current state.
    """
    existing = set(existing_segments)
    commands: list[list[str]] = []
    for spec in specs:
        name = str(spec["segment_name"])
        rules_path = Path(rules_dir) / rules_filename(name)
        verb = "update" if name in existing else "create"
        commands.append(
            ["flagsmith", "segment", verb, name, "--rules", f"@{rules_path}", "--json"]
        )
        override = spec["override"]
        commands.append(
            [
                "flagsmith", "flag", "update", feature,
                "--segment", name,
                "--value", str(override["value"]),
                "--enable" if override.get("enabled", True) else "--disable",
                "--priority", str(int(override.get("priority", 0))),
                "--yes", "--json",
            ]
        )
    return commands


@dataclass(frozen=True)
class CommandResult:
    command: list[str]
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _log_result(log_path: str | Path | None, result: CommandResult) -> None:
    if log_path is None:
        return
    append_jsonl(
        log_path,
        {
            "ts": utc_now_iso(),
            "command": result.command,
            "exit_code": result.exit_code,
            "dry_run": result.dry_run,
            "stdout": result.stdout[-_LOG_EXCERPT:],
            "stderr": result.stderr[-_LOG_EXCERPT:],
        },
    )


def run_cli(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
    dry_run: bool = False,
    echo: Callable[[str], None] | None = None,
) -> CommandResult:
    """Run one CLI command (or print it, when dry-running) and log the outcome."""
    argv = [str(part) for part in command]
    if dry_run:
        (echo or print)("$ " + shlex.join(argv))
        result = CommandResult(argv, None, dry_run=True)
        _log_result(log_path, result)
        return result
    try:
        completed = subprocess.run(
            argv, env=dict(env or cli_env()), capture_output=True, text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ApplyError(
            "the `flagsmith` CLI is not on PATH; see "
            "https://github.com/Flagsmith/flagsmith-cli"
        ) from exc
    result = CommandResult(argv, completed.returncode, completed.stdout, completed.stderr)
    _log_result(log_path, result)
    return result


def _require_ok(result: CommandResult, action: str) -> CommandResult:
    if result.ok:
        return result
    raise ApplyError(
        f"{action} failed with exit code {result.exit_code}: "
        f"{shlex.join(result.command)}\n{result.stderr.strip()}"
    )


def _segment_names_from_json(stdout: str) -> set[str]:
    try:
        payload = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        raise ApplyError(f"could not read `segment list --json` output: {exc}") from exc
    items = payload.get("results", []) if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ApplyError("`segment list --json` did not return a list of segments")
    return {
        str(item["name"]) for item in items if isinstance(item, dict) and item.get("name")
    }


def list_segment_names(
    *, env: Mapping[str, str] | None = None, log_path: str | Path | None = None
) -> set[str]:
    result = _require_ok(
        run_cli(["flagsmith", "segment", "list", "--json"], env=env, log_path=log_path),
        "listing segments",
    )
    return _segment_names_from_json(result.stdout)


def get_active_experiments(
    feature_name: str, *, cfg: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Non-completed experiments on ``feature_name``, as the Admin API reports them.

    An experiment serves its rollout override from creation, not only from
    start, so anything but ``completed`` counts as active.
    """
    cfg = dict(cfg or flagsmith_api.config())
    api_url = cfg.get("FLAGSMITH_API_URL", "http://localhost:8000").rstrip("/")
    environment_key = cfg.get("FLAGSMITH_CLIENT_ENVIRONMENT_KEY") or cfg.get(
        "FLAGSMITH_ENVIRONMENT"
    )
    token = cfg.get("FLAGSMITH_ADMIN_TOKEN")
    if not environment_key or not token:
        raise RunningExperimentCheckError(
            "cannot check for active experiments without "
            "FLAGSMITH_CLIENT_ENVIRONMENT_KEY and FLAGSMITH_ADMIN_TOKEN (.env)"
        )
    try:
        response = requests.get(
            f"{api_url}/api/v1/environments/{environment_key}/experiments/",
            headers={"Authorization": f"Token {token}"},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RunningExperimentCheckError(
            f"could not read experiments for {feature_name}: {exc}"
        ) from exc

    items = payload.get("results", []) if isinstance(payload, dict) else payload
    active: list[dict[str, Any]] = []
    for experiment in items if isinstance(items, list) else []:
        if not isinstance(experiment, dict) or experiment.get("status") == "completed":
            continue
        if str((experiment.get("feature") or {}).get("name", "")).lower() == feature_name.lower():
            active.append(experiment)
    return active


def _ensure_no_active_experiment(feature: str, *, allow_rebucket: bool) -> None:
    if allow_rebucket:
        return
    active = get_active_experiments(feature)
    if active:
        statuses = ", ".join(sorted({str(e.get("status")) for e in active}))
        raise ApplyError(
            f"feature {feature!r} has an active experiment ({statuses}); writing an "
            "override can re-bucket its identities. Complete the experiment, or pass "
            "--allow-rebucket after a human has reviewed the impact."
        )


def load_approved_plan(
    run_dir: str | Path = DEFAULT_RUN_DIR, *, path: str | Path | None = None
) -> dict[str, Any]:
    """Load and verify a sealed plan, refusing anything edited after approval."""
    plan_path = Path(path) if path is not None else Path(run_dir) / APPROVED_PLAN_NAME
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ApplyError(f"no approved plan at {plan_path}; run `condition approve` first") from None
    except json.JSONDecodeError as exc:
        raise ApplyError(f"{plan_path} is not valid JSON: {exc}") from exc
    for key in ("plan_hash", "specs", "feature"):
        if key not in plan:
            raise ApplyError(f"{plan_path} is missing {key!r}; re-run `condition approve`")
    if plan_hash(plan["specs"], feature=str(plan["feature"])) != plan["plan_hash"]:
        raise ApplyError(
            f"{plan_path} was modified after approval (hash mismatch); re-run `condition approve`"
        )
    return plan


def apply(
    run_dir: str | Path = DEFAULT_RUN_DIR,
    *,
    dry_run: bool = False,
    allow_rebucket: bool = False,
    env: Mapping[str, str] | None = None,
    echo: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run an approved plan's commands through the CLI, logging each one.

    Dry-running still performs the read-only safety check and segment lookup,
    so the commands it prints are the ones that would really run.
    """
    run_dir = Path(run_dir)
    plan = load_approved_plan(run_dir)
    feature = str(plan["feature"])
    specs: Sequence[Mapping[str, Any]] = plan["specs"]
    log_path = run_dir / APPLY_LOG_NAME
    allow = allow_rebucket or bool(plan.get("allow_rebucket"))

    try:
        _ensure_no_active_experiment(feature, allow_rebucket=allow)
    except RunningExperimentCheckError:
        if not dry_run:
            raise
        (echo or print)(f"warning: could not check {feature} for active experiments")

    env = dict(env or cli_env())
    existing = list_segment_names(env=env, log_path=log_path)
    write_rules_files(specs, run_dir / RULES_DIR_NAME)
    commands = build_commands(
        specs, feature, existing_segments=existing, rules_dir=run_dir / RULES_DIR_NAME
    )
    if plan.get("commands") and plan["commands"] != commands and echo:
        echo("note: segment state changed since approval; using current commands")

    created = [str(s["segment_name"]) for s in specs if str(s["segment_name"]) not in existing]
    results: list[CommandResult] = []
    for command in commands:
        result = run_cli(command, env=env, log_path=log_path, dry_run=dry_run, echo=echo)
        results.append(result)
        if not dry_run:
            _require_ok(result, "command")

    if not dry_run:
        append_jsonl(
            run_dir / APPLIED_STATE_NAME,
            {
                "plan_hash": plan["plan_hash"],
                "feature": feature,
                "applied_at": utc_now_iso(),
                "created_segments": created,
                "segments": [str(s["segment_name"]) for s in specs],
                "commands": [r.command for r in results],
            },
        )
    return {
        "plan_hash": plan["plan_hash"],
        "feature": feature,
        "dry_run": dry_run,
        "commands": [{"command": r.command, "exit_code": r.exit_code} for r in results],
        "created_segments": created,
    }


def _latest_applied_record(path: Path, plan_hash_value: str) -> dict[str, Any] | None:
    if not path.exists():
        return None
    found: dict[str, Any] | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("plan_hash") == plan_hash_value and not record.get("dry_run"):
            found = record
    return found


def _confirm(prompt: str) -> bool:
    try:
        answer = input(prompt + " [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def rollback(
    run_dir: str | Path = DEFAULT_RUN_DIR,
    *,
    dry_run: bool = False,
    allow_rebucket: bool = False,
    assume_yes: bool = False,
    env: Mapping[str, str] | None = None,
    echo: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Remove the overrides, and the segments, an approved plan created.

    Segments are only deleted when this plan created them, as recorded in
    ``run/applied.jsonl``: a pre-existing segment is left in place.
    """
    run_dir = Path(run_dir)
    plan = load_approved_plan(run_dir)
    feature = str(plan["feature"])
    specs: Sequence[Mapping[str, Any]] = plan["specs"]
    log_path = run_dir / APPLY_LOG_NAME
    allow = allow_rebucket or bool(plan.get("allow_rebucket"))

    try:
        _ensure_no_active_experiment(feature, allow_rebucket=allow)
    except RunningExperimentCheckError:
        if not dry_run:
            raise
        (echo or print)(f"warning: could not check {feature} for active experiments")

    record = _latest_applied_record(run_dir / APPLIED_STATE_NAME, plan["plan_hash"])
    created = set(record.get("created_segments", [])) if record else set()
    segment_names = [str(s["segment_name"]) for s in specs]

    if not dry_run and not assume_yes:
        if not sys.stdin.isatty():
            raise ApplyError("pass --yes to roll back without an interactive terminal")
        if not _confirm(f"Roll back plan {plan['plan_hash'][:8]} for {feature}?"):
            return {"rolled_back": False, "reason": "not confirmed", "commands": []}

    commands = [
        ["flagsmith", "flag", "delete", feature, "--segment", name, "--yes", "--json"]
        for name in reversed(segment_names)
    ] + [
        ["flagsmith", "segment", "delete", name, "--yes", "--json"]
        for name in reversed(sorted(created))
    ]

    env = dict(env or cli_env())
    results: list[CommandResult] = []
    failures: list[dict[str, Any]] = []
    for command in commands:
        result = run_cli(command, env=env, log_path=log_path, dry_run=dry_run, echo=echo)
        results.append(result)
        if not dry_run and not result.ok:
            failures.append(
                {"command": command, "exit_code": result.exit_code, "stderr": result.stderr}
            )
    return {
        "plan_hash": plan["plan_hash"],
        "feature": feature,
        "rolled_back": not failures,
        "dry_run": dry_run,
        "deleted_segments": sorted(created),
        "kept_segments": sorted(set(segment_names) - created),
        "commands": [{"command": r.command, "exit_code": r.exit_code} for r in results],
        "failures": failures,
    }
```

`src/condition/approve.py`
```python
"""The human gate between a vetted plan and a write.

Renders the compiled segment plan beside its Gate B safety findings (the
impact half of the diff), then asks for an explicit yes. Only then is
``run/approved_plan.json`` written, sealed with the plan's hash, the approver,
and the exact CLI commands that may run. :mod:`condition.apply` refuses without it.
"""

from __future__ import annotations

import getpass
import json
import os
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Mapping, Sequence

from rich.console import Console
from rich.table import Table
from rich.text import Text

from condition.apply import (
    APPROVED_PLAN_NAME,
    DEFAULT_RUN_DIR,
    ApplyError,
    build_commands,
    cli_env,
    list_segment_names,
    plan_hash,
    utc_now_iso,
    write_json_atomic,
)

if TYPE_CHECKING:
    from condition.gate_b import GateBReport


class ApprovalError(RuntimeError):
    """Nothing was approved."""


def load_plan_file(path: str | Path) -> dict[str, Any]:
    """Read the plan to approve: ``{feature, specs, gate_b?, default_variant?}``."""
    path = Path(path)
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ApprovalError(f"plan file {path} does not exist") from None
    except json.JSONDecodeError as exc:
        raise ApprovalError(f"plan file {path} is not valid JSON: {exc}") from exc
    if not isinstance(plan, dict) or not plan.get("feature") or not plan.get("specs"):
        raise ApprovalError(f"{path} must contain 'feature' and a non-empty 'specs'")
    return plan


def _conditions_count(rules: Any) -> int:
    if not isinstance(rules, list):
        return 0
    count = 0
    for rule in rules:
        if isinstance(rule, dict):
            count += len(rule.get("conditions") or [])
            count += _conditions_count(rule.get("rules"))
    return count


def _gate_b_summary(
    gate_b: "GateBReport | Mapping[str, Any] | None",
) -> dict[str, Any] | None:
    if gate_b is None:
        return None
    data = dict(gate_b)
    return {
        "blocking": bool(data.get("blocking")),
        "flips": int(data.get("flips") or 0),
        "findings": list(data.get("findings") or []),
    }


def _current_user() -> str:
    return os.environ.get("USER") or getpass.getuser() or "unknown"


def _render(
    console: Console,
    *,
    feature: str,
    specs: Sequence[Mapping[str, Any]],
    existing: Collection[str],
    gate_b: Mapping[str, Any] | None,
    commands: Sequence[Sequence[str]],
) -> None:
    plan_table = Table(title=f"Segment plan for {feature}", header_style="bold")
    for column in ("#", "Segment", "Write", "Conditions", "Serves", "Priority"):
        plan_table.add_column(column)
    for index, spec in enumerate(specs, start=1):
        name = str(spec["segment_name"])
        override = spec["override"]
        plan_table.add_row(
            str(index),
            name,
            "update" if name in existing else "create",
            str(_conditions_count(spec["rules"])),
            str(override.get("value")),
            str(override.get("priority")),
        )
    console.print(plan_table)

    if gate_b is not None:
        blocking = bool(gate_b.get("blocking"))
        title = ("Gate B: BLOCKING" if blocking else "Gate B: clean") + (
            f" ({gate_b.get('flips', 0)} flips)"
        )
        gate_table = Table(title=title, header_style="bold")
        for column in ("Severity", "Code", "Count", "Message"):
            gate_table.add_column(column)
        for finding in gate_b.get("findings") or []:
            severity = str(finding.get("severity", ""))
            style = "red" if severity == "block" else "yellow"
            gate_table.add_row(
                Text(severity, style=style),
                str(finding.get("code", "")),
                str(finding.get("count", "")),
                Text(str(finding.get("message", "")), style=style),
            )
        console.print(gate_table)

    console.print("\n[bold]Commands that will run[/bold]")
    for command in commands:
        console.print("  [cyan]$[/cyan] " + " ".join(shlex.quote(p) for p in command))


def approve(
    specs: Sequence[Mapping[str, Any]],
    gate_b: "GateBReport | Mapping[str, Any] | None" = None,
    *,
    feature: str,
    default_variant: str | None = None,
    assume_yes: bool = False,
    allow_rebucket: bool = False,
    existing_segments: Collection[str] | None = None,
    run_dir: str | Path = DEFAULT_RUN_DIR,
    console: Console | None = None,
    approver: str | None = None,
    input_fn: Callable[[str], str] | None = None,
    now: str | None = None,
) -> Path | None:
    """Render, confirm and seal a plan; the written path, or None if declined.

    ``existing_segments`` is resolved from the instance when not given, so the
    sealed commands name ``create`` or ``update`` exactly. Pass it explicitly
    (or an empty collection) to approve without contacting Flagsmith.
    """
    if not specs:
        raise ApprovalError("cannot approve an empty plan")
    feature = feature.strip()
    if not feature:
        raise ApprovalError("approve needs the feature the plan targets")
    plan_specs = [dict(spec) for spec in specs]
    console = console or Console()

    if existing_segments is None:
        try:
            existing = list_segment_names(env=cli_env())
        except ApplyError as exc:
            raise ApprovalError(
                f"could not read the instance's segments: {exc}\n"
                "Pass --existing-segment NAME (or --offline) to approve without "
                "contacting the instance."
            ) from exc
    else:
        existing = set(existing_segments)

    commands = build_commands(
        plan_specs,
        feature,
        existing_segments=existing,
        rules_dir=Path(run_dir) / "rules",
    )
    summary = _gate_b_summary(gate_b)
    _render(
        console,
        feature=feature,
        specs=plan_specs,
        existing=existing,
        gate_b=summary,
        commands=commands,
    )

    if summary and summary["blocking"]:
        if not allow_rebucket:
            raise ApprovalError(
                "Gate B reports blocking findings; refusing to approve. Fix the "
                "change, or pass --allow-rebucket only after a human has reviewed "
                "the impact."
            )
        console.print(
            "\n[red]Warning:[/red] approving over blocking Gate B findings "
            "(--allow-rebucket)."
        )

    if not assume_yes:
        if input_fn is None:
            if not sys.stdin.isatty():
                raise ApprovalError(
                    "not an interactive terminal: pass --yes only after explicit "
                    "human approval"
                )
            input_fn = input
        if input_fn("Approve this plan? [y/N] ").strip().lower() not in {"y", "yes"}:
            console.print("Not approved. Nothing was written.")
            return None

    approved = {
        "plan_hash": plan_hash(plan_specs, feature=feature),
        "feature": feature,
        "default_variant": default_variant,
        "specs": plan_specs,
        "gate_b": summary,
        "approved_at": now or utc_now_iso(),
        "approver": approver or _current_user(),
        "allow_rebucket": bool(allow_rebucket),
        "existing_segments": sorted(existing),
        "commands": commands,
    }
    path = Path(run_dir) / APPROVED_PLAN_NAME
    # Readable by the user, closed to others: it authorises writes.
    write_json_atomic(path, approved, mode=0o600)
    console.print(f"[green]Approved.[/green] Wrote {path}")
    return path
```

`src/condition/verify.py`
```python
"""Post-apply verification: offline re-evaluation, then live parity.

Two questions, one report:

1. After the CLI write, does Flagsmith's own engine, over the fetched
   environment document, serve every unit the outcome the compiled policy
   intends for it?
2. Does the live SDK API agree with that offline evaluation for a sample of
   real identities?

Both use flag_engine -- never a hand-rolled matcher -- so a disagreement is a
real one. The CLI infers trait types, so a trait whose string form looks
numeric is sent to the live API as a number; a live mismatch on such a trait
can be that inference rather than a Flagsmith difference.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from condition.apply import DEFAULT_RUN_DIR, ApplyError, cli_env, run_cli

VERIFY_LOG_NAME = "verify_log.jsonl"


@dataclass
class VerifyReport:
    feature: str
    population: int
    checked: int = 0
    unchecked: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    live_sample: int = 0
    live_mismatches: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.mismatches and not self.live_mismatches

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "population": self.population,
            "checked": self.checked,
            "unchecked": self.unchecked,
            "ok": self.ok,
            "mismatches": self.mismatches,
            "live_sample": self.live_sample,
            "live_mismatches": self.live_mismatches,
        }


def load_population(path: str | Path) -> list[dict[str, Any]]:
    """Read ``[{"identifier", "traits"}]`` (or ``{"population": ...}``) from JSON."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("population") or data.get("units") or []
    if not isinstance(data, list):
        raise ValueError(f"{path} must hold a list of units")
    return [dict(item) for item in data]


def fetch_environment_document(
    *, env: Mapping[str, str] | None = None, log_path: str | Path | None = None
) -> dict[str, Any]:
    result = run_cli(
        ["flagsmith", "environment", "document", "--json"], env=env, log_path=log_path
    )
    if not result.ok:
        raise ApplyError(
            f"`flagsmith environment document` failed ({result.exit_code}): "
            f"{result.stderr.strip()}"
        )
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ApplyError(f"environment document is not JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ApplyError("environment document is not a JSON object")
    return document


def _engine_rule(rule: Mapping[str, Any]) -> dict[str, Any]:
    conditions = []
    for condition in rule.get("conditions") or []:
        value = condition.get("value")
        conditions.append(
            {
                "property": condition.get("property") or "",
                "operator": condition["operator"],
                "value": "" if value is None else value,
            }
        )
    return {
        "type": rule.get("type", "ALL"),
        "conditions": conditions,
        "rules": [_engine_rule(sub) for sub in rule.get("rules") or []],
    }


def _matched_segment_keys(
    unit: Mapping[str, Any], segments: Mapping[str, Sequence[Mapping[str, Any]]]
) -> set[str]:
    """Which of ``segments`` (key -> rules) match ``unit``, per flag_engine."""
    from flag_engine.engine import get_evaluation_result

    context: dict[str, Any] = {
        "environment": {"key": "_condition_verify", "name": "_condition_verify"},
        "identity": {
            "identifier": str(unit["identifier"]),
            "key": str(unit["identifier"]),
            "traits": dict(unit.get("traits") or {}),
        },
        "segments": {
            key: {"key": key, "name": key, "rules": [_engine_rule(r) for r in rules]}
            for key, rules in segments.items()
        },
    }
    return {str(segment["name"]) for segment in get_evaluation_result(context)["segments"]}


def intended_variant(
    unit: Mapping[str, Any],
    specs: Sequence[Mapping[str, Any]],
    default_variant: str | None = None,
) -> str | None:
    """The outcome the compiled policy intends for ``unit``.

    The first matching override by priority wins; otherwise the policy's
    default. ``None`` means "not asserted" (no default was supplied).
    """
    ordered = sorted(specs, key=lambda spec: int(spec["override"].get("priority", 0)))
    matched = _matched_segment_keys(
        unit, {str(i): spec["rules"] for i, spec in enumerate(ordered)}
    )
    for index, spec in enumerate(ordered):
        if str(index) in matched:
            return str(spec["override"].get("value"))
    return default_variant


def served_variant(flag: Mapping[str, Any] | None) -> str | None:
    """The variant an SDK reports for a flag result.

    flag_engine sets ``variant`` only when it bucketed the identity into a
    multivariate split; a fixed-value override leaves it null, and the served
    value *is* the variant key. Prefer a named split variant, else the value.
    """
    if not flag:
        return None
    variant = flag.get("variant")
    if variant not in (None, "", "control"):
        return str(variant)
    value = flag.get("value")
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    return str(variant) if variant else None


def _trait_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def evaluate_live(
    feature: str,
    unit: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """One identity through ``flagsmith evaluate --identity ... --json``."""
    command = ["flagsmith", "evaluate", feature, "--identity", str(unit["identifier"])]
    for key, value in sorted((unit.get("traits") or {}).items()):
        if value is None or "=" in str(key):
            continue
        command += ["--trait", f"{key}={_trait_text(value)}"]
    command.append("--json")

    result = run_cli(command, env=env, log_path=log_path)
    if not result.ok:
        raise ApplyError(
            f"`flagsmith evaluate` failed for {unit['identifier']} "
            f"({result.exit_code}): {result.stderr.strip()}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ApplyError(
            f"`flagsmith evaluate` returned non-JSON for {unit['identifier']}: {exc}"
        ) from exc
    if isinstance(payload, dict) and isinstance(payload.get("flags"), dict):
        return payload["flags"].get(feature) or {}
    return payload if isinstance(payload, dict) else {}


def _sample(
    population: Sequence[Mapping[str, Any]], size: int, seed: int
) -> list[Mapping[str, Any]]:
    if size <= 0:
        return []
    if size >= len(population):
        return list(population)
    return random.Random(seed).sample(list(population), size)


def verify(
    population: Sequence[Mapping[str, Any]],
    *,
    feature: str,
    specs: Sequence[Mapping[str, Any]],
    default_variant: str | None = None,
    sample_size: int = 20,
    seed: int = 0,
    env: Mapping[str, str] | None = None,
    run_dir: str | Path = DEFAULT_RUN_DIR,
) -> VerifyReport:
    """Check the compiled policy offline over the population, then sample live."""
    from condition.harness import evaluate_population

    env = dict(env or cli_env())
    log_path = Path(run_dir) / VERIFY_LOG_NAME
    document = fetch_environment_document(env=env, log_path=log_path)
    offline_results = evaluate_population(document, list(population))
    if len(offline_results) != len(population):
        raise ApplyError(
            "harness.evaluate_population returned a different number of results"
        )

    report = VerifyReport(feature=feature, population=len(population))
    offline_by_identifier: dict[str, dict[str, Any]] = {}
    for unit, result in zip(population, offline_results):
        flags = result.get("flags") or {}
        offline_by_identifier[str(unit["identifier"])] = flags.get(feature) or {}

        expected = intended_variant(unit, specs, default_variant)
        if expected is None:
            report.unchecked += 1
            continue
        report.checked += 1
        flag = flags.get(feature)
        actual = served_variant(flag)
        if actual != expected:
            report.mismatches.append(
                {
                    "identifier": unit["identifier"],
                    "expected": expected,
                    "actual": actual,
                    "value": (flag or {}).get("value"),
                    "variant": (flag or {}).get("variant"),
                    "reason": (flag or {}).get("reason"),
                }
            )

    for unit in _sample(population, sample_size, seed):
        report.live_sample += 1
        try:
            live = evaluate_live(feature, unit, env=env, log_path=log_path)
        except ApplyError as exc:
            report.live_mismatches.append(
                {"identifier": unit["identifier"], "error": str(exc)}
            )
            continue
        offline = offline_by_identifier.get(str(unit["identifier"])) or {}
        expected = {"value": offline.get("value"), "variant": served_variant(offline)}
        actual = {"value": live.get("value"), "variant": served_variant(live)}
        if expected != actual:
            report.live_mismatches.append(
                {"identifier": unit["identifier"], "expected": expected, "actual": actual}
            )
    return report
```

`src/condition/cli.py`
```python
"""Command-line entry point: thin dispatch over the condition modules.

Each handler imports its module lazily, so ``--help`` and unrelated
subcommands stay cheap. ``run``, ``replay`` and ``ingest`` forward their
arguments to those modules' own ``main(argv)``; the rest wrap functions here.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def _add(
    subparsers: argparse._SubParsersAction,  # type: ignore[type-arg]
    name: str,
    help_text: str,
    handler: Any,
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=help_text, description=help_text)
    parser.set_defaults(handler=handler)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="condition", description="Vet Flagsmith segment changes before deploying."
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    run = _add(sub, "run", "Engineer and vet candidate segments.", _cmd_run)
    run.add_argument("--source")
    run.add_argument("--context")
    run.add_argument("--seed", type=int)
    run.add_argument("--min-effect", type=float)
    run.add_argument("--out")
    run.add_argument("--json", action="store_true")
    run.add_argument("extra", nargs=argparse.REMAINDER)

    gate_b = _add(sub, "gate-b", "Compare two environment documents over a population.", _cmd_gate_b)
    gate_b.add_argument("--before", required=True)
    gate_b.add_argument("--after", required=True)
    gate_b.add_argument("--population", required=True)
    gate_b.add_argument("--running-experiment-feature", action="append", default=[])
    gate_b.add_argument("--json", action="store_true")

    lint = _add(sub, "lint", "Lint segment rules for static traps.", _cmd_lint)
    lint.add_argument("--rules", required=True)
    lint.add_argument("--trait-types")
    lint.add_argument("--json", action="store_true")

    replay = _add(sub, "replay", "Replay a dataset into Flagsmith.", _cmd_replay)
    replay.add_argument("args", nargs=argparse.REMAINDER)
    ingest = _add(sub, "ingest", "Build units from Flagsmith's tables.", _cmd_ingest)
    ingest.add_argument("args", nargs=argparse.REMAINDER)

    approve = _add(sub, "approve", "Review a plan and seal it with human approval.", _cmd_approve)
    approve.add_argument("--plan", required=True)
    approve.add_argument("--yes", action="store_true")
    approve.add_argument("--allow-rebucket", action="store_true")
    approve.add_argument("--existing-segment", action="append", default=[])
    approve.add_argument(
        "--offline", action="store_true",
        help="assume no segment exists; never contact the instance",
