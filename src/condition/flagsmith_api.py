"""Tiny HTTP client for the local self-hosted Flagsmith (SDK + Admin API), configured from `.env`.

Used by `condition.replay` and `condition.ingest`. Values come from the process environment first,
then from `<repo>/.env` (written by scripts/infra/bootstrap.py and experiment.py):

    FLAGSMITH_API_URL                  http://localhost:8000
    FLAGSMITH_CLIENT_ENVIRONMENT_KEY   client-side env key (X-Environment-Key for /api/v1/events/)
    FLAGSMITH_SERVER_KEY               server-side `ser.` key (trait persistence, env document)
    FLAGSMITH_ADMIN_TOKEN              DRF user token (Authorization: Token ...), used for experiments
    FLAGSMITH_EXPERIMENT_ID, FLAGSMITH_FEATURE_NAME, CONDITION_PG_DSN, CONDITION_EVENTS_TABLE
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[2]
ENV_PATH = ROOT / ".env"
MAX_BODY_BYTES = 2_097_152  # experimentation/constants.py
REFRESH_THROTTLE_SECONDS = 300  # experimentation/views.py: one refresh per 5 minutes


def read_dotenv(path: Path = ENV_PATH) -> dict[str, str]:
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


def config() -> dict[str, str]:
    """`.env` values overridden by the process environment."""
    cfg = read_dotenv()
    for k, v in os.environ.items():
        if k.startswith(("FLAGSMITH_", "CONDITION_")):
            cfg[k] = v
    cfg.setdefault("FLAGSMITH_API_URL", "http://localhost:8000")
    cfg.setdefault("FLAGSMITH_FEATURE_NAME", "email_campaign")
    cfg.setdefault("CONDITION_EVENTS_TABLE", "experimentation_sdkexperimentationevent")
    return cfg


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)  # py3.11+ parses a trailing Z


class FlagsmithError(RuntimeError):
    def __init__(self, method: str, url: str, status: int, body: str):
        super().__init__(f"{method} {url} -> HTTP {status}: {body[:600]}")
        self.status = status
        self.body = body


class Flagsmith:
    def __init__(self, cfg: dict[str, str] | None = None):
        self.cfg = cfg or config()
        self.base = self.cfg["FLAGSMITH_API_URL"].rstrip("/")
        self.client_key = self.cfg.get("FLAGSMITH_CLIENT_ENVIRONMENT_KEY", "")
        self.server_key = self.cfg.get("FLAGSMITH_SERVER_KEY", "")
        self.s = requests.Session()

    # ---- low level -------------------------------------------------------------------------
    def _req(self, method: str, path: str, *, headers: dict, body: Any = None,
             data: bytes | None = None, ok=(200, 201, 202, 204), timeout: int = 120) -> Any:
        url = path if path.startswith("http") else f"{self.base}{path}"
        h = dict(headers)
        if data is not None:
            h["Content-Type"] = "application/json"
            r = self.s.request(method, url, data=data, headers=h, timeout=timeout)
        else:
            r = self.s.request(method, url, json=body, headers=h, timeout=timeout)
        if r.status_code not in ok:
            raise FlagsmithError(method, url, r.status_code, r.text)
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text

    def _admin(self) -> dict:
        tok = self.cfg.get("FLAGSMITH_ADMIN_TOKEN")
        if not tok:
            raise RuntimeError("FLAGSMITH_ADMIN_TOKEN missing (.env); run scripts/infra/bootstrap.py")
        return {"Authorization": f"Token {tok}"}

    def _env_base(self, env_key: str | None = None) -> str:
        return f"/api/v1/environments/{env_key or self.client_key}"

    # ---- SDK -------------------------------------------------------------------------------
    def post_events_raw(self, body: bytes, env_key: str | None = None) -> dict:
        """POST a pre-serialised {"events": [...]} body. Returns {"accepted", "rejected"}."""
        if len(body) > MAX_BODY_BYTES:
            raise ValueError(f"batch is {len(body)} bytes > {MAX_BODY_BYTES}")
        return self._req("POST", "/api/v1/events/", data=body, ok=(202, 400),
                         headers={"X-Environment-Key": env_key or self.client_key})

    def bulk_traits(self, items: list[dict]) -> Any:
        """PUT /api/v1/traits/bulk/ (persists identities + traits; server key always allowed)."""
        return self._req("PUT", "/api/v1/traits/bulk/", body=items,
                         headers={"X-Environment-Key": self.server_key or self.client_key})

    # ---- Admin: experiments ----------------------------------------------------------------
    def experiment(self, experiment_id: int | str | None = None, env_key: str | None = None) -> dict:
        eid = experiment_id or self.cfg["FLAGSMITH_EXPERIMENT_ID"]
        return self._req("GET", f"{self._env_base(env_key)}/experiments/{eid}/", headers=self._admin())

    def metric_definitions(self, env_key: str | None = None) -> dict[int, dict]:
        """{metric_id: {"name", "aggregation", "event"}} from GET .../experiment-metrics/."""
        data = self._req("GET", f"{self._env_base(env_key)}/experiment-metrics/", headers=self._admin())
        items = data if isinstance(data, list) else data.get("results", [])
        return {m["id"]: {"name": m["name"], "aggregation": m["aggregation"],
                          "event": (m.get("definition") or {}).get("event", m["name"])} for m in items}

    def refresh(self, what: str, experiment_id: int | str | None = None) -> int:
        """Queue an exposures/results recompute. Returns HTTP status (202 queued, 429 throttled)."""
        eid = experiment_id or self.cfg["FLAGSMITH_EXPERIMENT_ID"]
        try:
            self._req("POST", f"{self._env_base()}/experiments/{eid}/{what}/refresh/", headers=self._admin())
            return 202
        except FlagsmithError as e:
            if e.status in (400, 429):
                return e.status
            raise

    def stored(self, what: str, experiment_id: int | str | None = None) -> dict:
        """GET exposures/results: {"<what>": {"as_of", "refresh_requested_at", "payload", ...}}."""
        eid = experiment_id or self.cfg["FLAGSMITH_EXPERIMENT_ID"]
        return self._req("GET", f"{self._env_base()}/experiments/{eid}/{what}/", headers=self._admin())


def experiment_propensities(exp: dict) -> dict[str, float]:
    """Assignment probability per variant key from an experiment's configured rollout.

    Inside the rollout, each multivariate option gets its percentage_allocation and control
    (reserved key "control") the remainder; outside the rollout everyone gets control
    (experimentation/services.py::_reset_default_allocations_to_control). Audience segments
    are not modelled here (they're empty for the Hillstrom experiment); raise if present.
    """
    ro = exp["experiment_rollout"]
    if (ro.get("audience") or {}).get("segments"):
        raise NotImplementedError("audience-restricted experiments: propensity depends on audience match")
    keys = {o["id"]: o["key"] for o in exp["feature"]["multivariate_options"]}
    rollout = float(ro.get("rollout_percentage", 100.0)) / 100.0
    props: dict[str, float] = {}
    for mv in ro.get("multivariate_feature_state_values", []):
        props[keys[mv["multivariate_feature_option"]]] = rollout * float(mv["percentage_allocation"]) / 100.0
    props["control"] = 1.0 - sum(props.values())
    return props


def dumps_compact(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()
