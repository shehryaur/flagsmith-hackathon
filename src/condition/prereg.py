"""Pre-registration (PLAN §3.2 stage 2): freeze the split and the question before any search.

``run/<context>/prereg.json`` records the seed, the declared decision context (arms, objective,
cost per send, minimum effect worth shipping), and the held-out identifiers - written **before**
a single candidate exists. Candidates are then frozen (``freeze_candidates``: their SHA-256 is
written into the same file) and only after that may ``test_units`` hand out the test rows. A
re-run with a *different* candidate set against the same test set is refused unless forced.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from condition.types import Policy, Unit

RUN_DIR = Path("run")


@dataclass(frozen=True)
class Context:
    """A declared decision: which arms the policy may choose between, and what it is worth."""

    name: str
    description: str
    arms: tuple[str, ...]
    outcome: str  # primary outcome, binary: visit | conversion
    cost_per_send: float = 0.0  # objective = outcome - cost * 1[arm != control]
    min_effect: float = 0.01  # smallest held-out gain (objective units) worth shipping
    secondary: tuple[str, ...] = ("spend",)

    @property
    def objective(self) -> str:
        return self.outcome if not self.cost_per_send else f"{self.outcome} - {self.cost_per_send:g}*sent"


CONTEXTS: dict[str, Context] = {
    "global": Context(
        name="global",
        description="Global: which email (Men's, Women's or none) should each customer get?",
        arms=("mens", "womens", "control"), outcome="visit", cost_per_send=0.0, min_effect=0.01),
    "womens_campaign": Context(
        name="womens_campaign",
        description=("Women's campaign: we are running the Women's email anyway; who should get it, "
                     "at a cost of 0.02 visits per email sent?"),
        arms=("womens", "control"), outcome="visit", cost_per_send=0.02, min_effect=0.005),
}


def parse_objective(spec: str) -> tuple[str, float]:
    m = re.fullmatch(r"\s*(visit|conversion)\s*(?:-\s*([0-9.]+)\s*\*\s*sent\s*)?", spec)
    if not m:
        raise ValueError(f"unsupported objective {spec!r} (want e.g. 'visit' or 'visit - 0.02*sent')")
    return m[1], float(m[2] or 0.0)


class PreregError(RuntimeError):
    pass


def policies_hash(policies: list[Policy]) -> str:
    canon = json.dumps(policies, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canon.encode()).hexdigest()


def ids_hash(ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


@dataclass
class PreReg:
    seed: int
    test_frac: float
    context: dict[str, Any]
    source: dict[str, Any]
    n_units: int
    train_ids: list[str]
    test_ids: list[str]
    test_ids_sha256: str
    created_at: str
    candidates_sha256: str | None = None
    candidates_frozen_at: str | None = None
    n_candidates: int | None = None
    test_set_opened_at: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    path: str = ""

    # -- persistence ------------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("path")
        return d

    def save(self) -> None:
        p = Path(self.path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=1) + "\n")
        tmp.replace(p)

    @classmethod
    def load(cls, path: Path | str) -> PreReg:
        raw = json.loads(Path(path).read_text())
        return cls(**raw, path=str(path))

    @property
    def ctx(self) -> Context:
        c = dict(self.context)
        c["arms"] = tuple(c["arms"])
        c["secondary"] = tuple(c.get("secondary", ()))
        c.pop("objective", None)
        return Context(**c)

    # -- the freeze protocol ----------------------------------------------------------------
    def split(self, units: list[Unit]) -> list[Unit]:
        """Train units only. The test units are released by ``test_units`` after the freeze."""
        test = set(self.test_ids)
        return [u for u in units if u["identifier"] not in test]

    def freeze_candidates(self, policies: list[Policy], force: bool = False) -> str:
        h = policies_hash(policies)
        if self.candidates_sha256 and self.candidates_sha256 != h and self.test_set_opened_at and not force:
            raise PreregError(
                f"the test set of {self.path} was already used for candidate set "
                f"{self.candidates_sha256[:12]}; refusing to re-use it for a different set {h[:12]} "
                "(pass force to re-split or override, and say so)")
        if self.candidates_sha256 != h:
            if self.candidates_sha256:
                self.history.append({"candidates_sha256": self.candidates_sha256,
                                     "test_set_opened_at": self.test_set_opened_at,
                                     "replaced_at": _now(), "forced": force})
            self.candidates_sha256 = h
            self.candidates_frozen_at = _now()
            self.n_candidates = len(policies)
            self.test_set_opened_at = None
            self.save()
        return h

    def test_units(self, units: list[Unit], policies: list[Policy]) -> list[Unit]:
        """Release the held-out units - only for the frozen candidate set."""
        if not self.candidates_sha256:
            raise PreregError("candidates are not frozen yet: call freeze_candidates first")
        if policies_hash(policies) != self.candidates_sha256:
            raise PreregError("these candidates are not the frozen set (hash mismatch)")
        test = set(self.test_ids)
        out = [u for u in units if u["identifier"] in test]
        if len(out) != len(test):
            raise PreregError(f"{len(test) - len(out)} pre-registered test ids are missing from the units")
        if not self.test_set_opened_at:
            self.test_set_opened_at = _now()
            self.save()
        return out


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def prereg(units: list[Unit], context: str | Context, seed: int = 7, test_frac: float = 0.5, *,
           source: dict[str, Any] | None = None, path: Path | str | None = None,
           force: bool = False) -> PreReg:
    """Draw and write the seeded split + declared context; re-use an identical existing one.

    The split depends only on the sorted identifiers and the seed, so the CSV and the Flagsmith
    source (same identifiers) get the same split.
    """
    ctx = CONTEXTS[context] if isinstance(context, str) else context
    if not 0 < test_frac < 1:
        raise ValueError(f"test_frac must be in (0, 1), got {test_frac}")
    ids = sorted(u["identifier"] for u in units)
    if len(set(ids)) != len(ids):
        raise ValueError("unit identifiers must be unique")
    rng = np.random.default_rng(seed)
    order = rng.permutation(len(ids))
    n_test = round(len(ids) * test_frac)
    test_ids = sorted(ids[i] for i in order[:n_test])
    train_ids = sorted(ids[i] for i in order[n_test:])
    path = Path(path) if path else RUN_DIR / ctx.name / "prereg.json"
    ctx_dict = {**asdict(ctx), "objective": ctx.objective}

    if path.exists() and not force:
        old = PreReg.load(path)
        same = (old.seed == seed and old.test_frac == test_frac and old.test_ids_sha256 == ids_hash(test_ids)
                and {k: v for k, v in old.context.items()} == json.loads(json.dumps(ctx_dict)))
        if not same:
            raise PreregError(
                f"{path} exists with a different split or context (seed {old.seed}, "
                f"objective {old.context.get('objective')!r}); pass force to re-register")
        old.source = source or old.source
        return old

    pr = PreReg(seed=seed, test_frac=test_frac, context=ctx_dict, source=source or {}, n_units=len(ids),
                train_ids=train_ids, test_ids=test_ids, test_ids_sha256=ids_hash(test_ids),
                created_at=_now(), path=str(path))
    pr.save()
    return pr
