"""The experiment as Units (docs/INTERFACES.md), from either source.

* ``csv``: ``data/hillstrom.csv`` read through ``condition.replay.load_rows`` so identifiers
  (``h00001`` ...), arm keys (``mens`` / ``womens`` / ``control``) and trait types are exactly
  the ones replay sent to Flagsmith. Propensity = 1/3 (Hillstrom randomised a third per arm).
* ``flagsmith``: ``condition.ingest.load_units_from_flagsmith()``: the same units read back from
  Flagsmith's own Postgres events table, with propensities from the experiment's rollout config
  (mens 0.3333 / womens 0.3333 / control 0.3334).

Both sources produce identical identifiers, arms, traits and outcomes (ingest ``--check-csv``).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from condition.types import Unit

ARMS: tuple[str, ...] = ("mens", "womens", "control")
CONTROL = "control"
CSV_PROPENSITY = 1 / 3
SOURCES = ("csv", "flagsmith")


def load_csv(path: Path | str | None = None, limit: int | None = None) -> list[Unit]:
    from condition.replay import CSV_PATH, identifier, load_rows

    rows = load_rows(Path(path) if path else CSV_PATH, limit=limit)
    return [
        Unit(identifier=identifier(r["rownum"]), traits=r["traits"], arm=r["arm"],
             propensity=CSV_PROPENSITY,
             outcomes={"visit": r["visit"], "conversion": r["conversion"], "spend": r["spend"]})
        for r in rows
    ]


def load_flagsmith(**kwargs: Any) -> tuple[list[Unit], dict[str, Any]]:
    from condition.ingest import load_units_from_flagsmith

    units, stats = load_units_from_flagsmith(**kwargs)
    bad = [u["identifier"] for u in units if u["propensity"] is None][:5]
    if bad:
        raise ValueError(f"units with an arm outside the experiment's config: {bad}")
    return units, stats  # type: ignore[return-value]


def load_units(source: str = "csv", **kwargs: Any) -> tuple[list[Unit], dict[str, Any]]:
    """(units, provenance) for ``source`` in {"csv", "flagsmith"}."""
    if source == "csv":
        units = load_csv(**kwargs)
        return units, {"source": "csv", "path": "data/hillstrom.csv", "units": len(units),
                       "propensity": CSV_PROPENSITY}
    if source == "flagsmith":
        units, stats = load_flagsmith(**kwargs)
        keep = ("source", "experiment_id", "experiment_status", "feature", "window", "propensities",
                "units", "quarantined", "identities")
        return units, {k: stats.get(k) for k in keep}
    raise ValueError(f"unknown source {source!r} (want one of {SOURCES})")


def arm_counts(units: list[Unit]) -> dict[str, int]:
    return dict(sorted(Counter(u["arm"] for u in units).items()))
