"""Shared helpers for the live_* scripts: run the real `flagsmith` CLI against the local instance.

Credentials come from .env (same as `set -a; . ./.env; set +a`).
"""

from __future__ import annotations

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from condition.flagsmith_api import config

_CFG = config()
CLI_ENV = {**os.environ, **_CFG}
FLAGSMITH = os.path.expanduser("~/.local/bin/flagsmith")


def cli(*args: str, check: bool = True) -> str:
    p = subprocess.run([FLAGSMITH, *args], env=CLI_ENV, capture_output=True, text=True, timeout=120, check=False)
    if check and p.returncode != 0:
        raise RuntimeError(f"flagsmith {' '.join(args)} -> rc={p.returncode}\n{p.stdout}\n{p.stderr}")
    return p.stdout


def pull_document() -> dict[str, Any]:
    """`flagsmith environment document` (server key, SDK API)."""
    return json.loads(cli("environment", "document"))


def _trait_arg(k: str, v: Any) -> str:
    if isinstance(v, bool):
        v = "true" if v else "false"
    return f"{k}={v}"


def live_evaluate(identifier: str, traits: dict[str, Any], feature: str) -> dict[str, Any]:
    """`flagsmith evaluate <feature> --identity <id> --trait k=v ... --json` (always with --identity)."""
    args = ["evaluate", feature, "--identity", identifier, "--json"]
    for k, v in traits.items():
        args += ["--trait", _trait_arg(k, v)]
    return json.loads(cli(*args))


def live_evaluate_many(units: list[dict[str, Any]], feature: str, workers: int = 8) -> list[dict[str, Any]]:
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(lambda u: live_evaluate(u["identifier"], u.get("traits") or {}, feature), units))


def cli_ok(*args: str) -> bool:
    """Run the CLI, return True on rc=0 (the CLI prints its ✓ lines to stderr)."""
    p = subprocess.run([FLAGSMITH, *args], env=CLI_ENV, capture_output=True, text=True, timeout=120, check=False)
    return p.returncode == 0


def admin_post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    """Classic v1 Admin API POST with the organisation API key (the dashboard's write path)."""
    import requests

    key = _CFG["FLAGSMITH_API_KEY_localhost_8000"]
    r = requests.post(f"{_CFG['FLAGSMITH_API_URL'].rstrip('/')}{path}", json=body,
                      headers={"Authorization": f"Api-Key {key}"}, timeout=30)
    r.raise_for_status()
    return r.json()
