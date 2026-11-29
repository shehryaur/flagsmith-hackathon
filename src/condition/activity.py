"""Activity log: every ``condition`` command appends start/end events to run/activity.jsonl.

The dashboard (``condition dashboard``) tails this file, so running a command in the terminal
updates the page live. Logging never breaks a command: all errors are swallowed.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG = Path(os.environ.get("CONDITION_ACTIVITY", "run/activity.jsonl"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record(event: str, **data: Any) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as fh:
            fh.write(json.dumps({"at": _now(), "event": event, **data}, default=str) + "\n")
    except Exception:  # noqa: BLE001 - logging must never break the CLI
        pass


def tail(n: int = 40) -> list[dict[str, Any]]:
    if not LOG.exists():
        return []
    out = []
    for line in LOG.read_text().splitlines()[-n:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class Run:
    """Context manager: ``with Run(argv) as r: rc = ...; r.rc = rc``."""

    def __init__(self, argv: list[str]):
        self.argv = argv
        self.rc: int | None = None
        self.t0 = time.time()
        self.id = f"{int(self.t0 * 1000):x}"

    def __enter__(self) -> "Run":
        record("start", id=self.id, command=self.argv[0] if self.argv else "", argv=self.argv)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        rc = self.rc if exc_type is None else (130 if exc_type is KeyboardInterrupt else
                                               (exc.code if exc_type is SystemExit and isinstance(exc.code, int) else 1))
        from condition.narrate import narrate

        cmd = self.argv[0] if self.argv else ""
        record("end", id=self.id, command=cmd, argv=self.argv,
               rc=rc, seconds=round(time.time() - self.t0, 2), summary=narrate(cmd, self.argv[1:], rc),
               error=None if exc_type in (None, SystemExit) else f"{exc_type.__name__}: {exc}")
