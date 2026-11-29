"""Shared helpers for scripts/infra/*.py: .env I/O, redaction, a tiny Admin API client.

Not part of the condition package on purpose (infra only). Stdlib + requests.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[2]
ENV_PATH = ROOT / ".env"
DEFAULT_API_URL = "http://localhost:8000"


def redact(value: str | None, keep: int = 4) -> str:
    if not value:
        return "<empty>"
    if len(value) <= keep * 2:
        return "****"
    return f"{value[:keep]}…{value[-2:]}"


def read_env(path: Path = ENV_PATH) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def write_env(updates: dict[str, str], path: Path = ENV_PATH) -> None:
    """Merge `updates` into .env, preserving unrelated lines and order."""
    lines = path.read_text().splitlines() if path.exists() else []
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if m and m.group(1) in updates:
            k = m.group(1)
            new_lines.append(f"{k}={updates[k]}")
            seen.add(k)
        else:
            new_lines.append(line)
    missing = [k for k in updates if k not in seen]
    if missing:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for k in missing:
            new_lines.append(f"{k}={updates[k]}")
    path.write_text("\n".join(new_lines) + "\n")
    os.chmod(path, 0o600)


class APIError(RuntimeError):
    def __init__(self, method: str, path: str, status: int, body: str):
        super().__init__(f"{method} {path} -> HTTP {status}: {body[:800]}")
        self.status = status
        self.body = body


class Client:
    """Admin API client. auth is a full Authorization header value
    ("Token <key>" for a user token, "Api-Key <key>" for an org API key)."""

    def __init__(self, base_url: str, auth: str | None = None, verbose: bool = False):
        self.base = base_url.rstrip("/")
        self.s = requests.Session()
        if auth:
            self.s.headers["Authorization"] = auth
        self.verbose = verbose

    def req(self, method: str, path: str, body: Any = None, ok=(200, 201, 202, 204), **kw) -> Any:
        url = path if path.startswith("http") else f"{self.base}{path}"
        r = self.s.request(method, url, json=body, timeout=60, **kw)
        if self.verbose:
            print(f"  {method} {path} -> {r.status_code}", file=sys.stderr)
        if r.status_code not in ok:
            raise APIError(method, path, r.status_code, r.text)
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text

    def get(self, path: str, **kw) -> Any:
        return self.req("GET", path, **kw)

    def post(self, path: str, body: Any = None, **kw) -> Any:
        return self.req("POST", path, body, **kw)

    def patch(self, path: str, body: Any = None, **kw) -> Any:
        return self.req("PATCH", path, body, **kw)

    def list_all(self, path: str) -> list[dict]:
        """GET a possibly paginated list endpoint and return all results."""
        out: list[dict] = []
        data = self.get(path)
        while True:
            if isinstance(data, list):
                return out + data
            out.extend(data.get("results", []))
            nxt = data.get("next")
            if not nxt:
                return out
            data = self.get(nxt)


def admin_client(verbose: bool = False) -> tuple[Client, dict[str, str]]:
    """Client authenticated with the admin user token from .env."""
    env = read_env()
    base = env.get("FLAGSMITH_API_URL", DEFAULT_API_URL)
    token = env.get("FLAGSMITH_ADMIN_TOKEN")
    if not token:
        sys.exit("FLAGSMITH_ADMIN_TOKEN missing from .env; run scripts/infra/bootstrap.py first")
    return Client(base, f"Token {token}", verbose=verbose), env


def dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, default=str)
