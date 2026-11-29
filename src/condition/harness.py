"""Offline Flagsmith evaluation of a population against a real environment document.

Built exactly the way the official Python SDK does local evaluation
(``flagsmith.local_evaluation.LocalEvaluation``):

- ``flagsmith.mappers.map_environment_document_to_context`` turns the document into an
  engine context. Each feature state's context ``key`` is its ``django_id``, which the
  server sets to the feature state's ``mv_hashing_seed`` (``api/util/mappers/engine.py``);
  that key is the first element of the variant hash ``[feature key, identity key]``.
- identity overrides (present only if ``use_identity_overrides_in_local_eval``) become a
  per-identifier segment via ``map_environment_document_to_identity_overrides_segments``.
- ``map_context_and_identity_data_to_context`` adds the identity, then
  ``flag_engine.engine.get_evaluation_result`` evaluates it.

Identity key (``$.identity.key``): the engine fills ``f"{environment.key}_{identifier}"``
when none is set (``get_enriched_context``), which equals the server's
``Identity.composite_key`` used when ``use_identity_composite_key_for_hashing`` is on (the
default). When it is off, the server hashes the identity's database id (persisted
identities) or the identifier (transient ones); pass ``"key"`` in the unit to reproduce
that, otherwise the identifier is used and a warning is recorded in ``key_mode``.

Nothing here re-implements rule matching or bucketing.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, TypedDict

from flag_engine.engine import get_evaluation_result
from flag_engine.segments.constants import DEFAULT_PRIORITY
from flagsmith.mappers import (
    map_context_and_identity_data_to_context,
    map_environment_document_to_context,
    map_environment_document_to_identity_overrides_segments,
)

__all__ = [
    "Evaluation",
    "Evaluator",
    "FlagEvaluation",
    "evaluate",
    "evaluate_population",
    "identity_key",
    "load_document",
    "load_persisted_population",
]


class FlagEvaluation(TypedDict):
    enabled: bool
    value: Any
    variant: str | None
    reason: str


class ServedBy(TypedDict):
    """The feature state that produced a flag: its hash seed (context key) and where it lives."""

    key: str  # feature-context key = document django_id = Core mv_hashing_seed
    source: str  # "environment" | "segment:<name>" | "identity_override"
    variants: tuple[tuple[str | None, float], ...]  # (variant key, weight) in engine priority order


class Evaluation(TypedDict):
    identifier: str
    flags: dict[str, FlagEvaluation]
    segments: list[str]
    served_by: dict[str, ServedBy]


def load_document(path: str | Path) -> dict[str, Any]:
    """Read the JSON written by ``flagsmith environment document``."""
    with open(path, encoding="utf-8") as fh:
        doc: dict[str, Any] = json.load(fh)
    return doc


def identity_key(doc: Mapping[str, Any], identifier: str, key: str | None = None) -> str:
    """The ``$.identity.key`` the server would hash for this identifier.

    Mirrors ``environments/identities/models.py::Identity.get_hash_key``.
    """
    if key is not None:
        return str(key)
    if doc.get("use_identity_composite_key_for_hashing", True):
        return f"{doc['api_key']}_{identifier}"
    return identifier  # transient identity; persisted ones hash their DB id (pass key=)


class Evaluator:
    """Reusable evaluator for one document (context built once, like LocalEvaluation)."""

    def __init__(self, doc: Mapping[str, Any]):
        self.doc = doc
        self.context = map_environment_document_to_context(doc)  # type: ignore[arg-type]
        self.identity_segments = map_environment_document_to_identity_overrides_segments(
            doc  # type: ignore[arg-type]
        )

    def evaluate(
        self, identifier: str, traits: Mapping[str, Any] | None = None, key: str | None = None
    ) -> Evaluation:
        identifier = str(identifier)
        ctx: dict[str, Any] = dict(
            map_context_and_identity_data_to_context(
                context=self.context,  # type: ignore[arg-type]
                identifier=identifier,
                traits=dict(traits or {}),
            )
        )
        ctx["identity"] = {
            **ctx["identity"],
            "key": identity_key(self.doc, identifier, key),
        }
        if (seg := self.identity_segments.get(identifier)) is not None:
            ctx["segments"] = {**(ctx.get("segments") or {}), seg["key"]: seg}
        result = get_evaluation_result(ctx)  # type: ignore[arg-type]
        flags = {
            name: FlagEvaluation(
                enabled=bool(f["enabled"]),
                value=f["value"],
                variant=f.get("variant"),
                reason=str(f.get("reason", "")),
            )
            for name, f in result["flags"].items()
        }
        return Evaluation(
            identifier=identifier,
            flags=flags,
            segments=[s["name"] for s in result["segments"]],
            served_by=_served_by(ctx, result["segments"]),
        )


def _variants_signature(fc: Mapping[str, Any]) -> tuple[tuple[str | None, float], ...]:
    vs = sorted(fc.get("variants") or (), key=lambda v: v["priority"])
    return tuple((v.get("key", v.get("value")), float(v["weight"])) for v in vs)


def _served_by(ctx: Mapping[str, Any], segment_results: list[Mapping[str, Any]]) -> dict[str, ServedBy]:
    """Which feature context the engine served each flag from.

    Same precedence as ``flag_engine.segments.evaluator.evaluate_segments``/``_wins_over``:
    among matched segments in context order, the override with the strictly lowest
    ``priority`` wins (missing = +inf), first seen wins a tie; else the environment default.
    """
    segs = ctx.get("segments") or {}
    winners: dict[str, tuple[Mapping[str, Any], str]] = {}
    for res in segment_results:
        meta = res.get("metadata") or {}
        seg_key = str(meta["id"]) if meta.get("source") == "api" else "identity_overrides"
        seg = segs.get(seg_key)
        if seg is None:
            continue
        source = "identity_override" if seg_key == "identity_overrides" else f"segment:{seg['name']}"
        for ov in seg.get("overrides") or ():
            inc = winners.get(ov["name"])
            if inc is None or ov.get("priority", DEFAULT_PRIORITY) < inc[0].get("priority", DEFAULT_PRIORITY):
                winners[ov["name"]] = (ov, source)
    out: dict[str, ServedBy] = {}
    for name, fc in (ctx.get("features") or {}).items():
        chosen, source = winners.get(name, (fc, "environment"))
        out[name] = ServedBy(key=str(chosen.get("key", "")), source=source,
                             variants=_variants_signature(chosen))
    return out


def evaluate(doc: Mapping[str, Any], identifier: str, traits: Mapping[str, Any] | None = None,
             key: str | None = None) -> Evaluation:
    """Evaluate one identity against an environment document."""
    return Evaluator(doc).evaluate(identifier, traits, key)


def evaluate_population(doc: Mapping[str, Any], population: Iterable[Mapping[str, Any]]) -> list[Evaluation]:
    """Evaluate ``[{"identifier", "traits", optional "key"}]``; results keep input order."""
    ev = Evaluator(doc)
    return [ev.evaluate(u["identifier"], u.get("traits") or {}, u.get("key")) for u in population]


# ---- population source: persisted identities + typed traits (self-hosted Postgres) ----------
_TRAIT_SQL = """
select i.identifier, t.trait_key, t.value_type,
       t.string_value, t.integer_value, t.float_value, t.boolean_value
from environments_identity i
join environments_environment e on e.id = i.environment_id
left join environments_trait t on t.identity_id = i.id
where e.api_key = %s
order by i.id
"""


def _typed_trait(value_type: str | None, s: Any, i: Any, f: Any, b: Any) -> Any:
    # environments/identities/traits/models.py stores one typed column per value_type
    return {"int": i, "float": f, "bool": b}.get(value_type or "", s)


def load_persisted_population(environment_key: str | None = None, dsn: str | None = None,
                              limit: int | None = None) -> list[dict[str, Any]]:
    """``[{"identifier", "traits"}]`` for every identity persisted in the environment.

    The environment document carries no identities (PLAN §3.2 stage 6), so Gate B's
    population comes from Flagsmith's own database.
    """
    import psycopg

    from condition.flagsmith_api import config

    cfg = config()
    env_key = environment_key or cfg["FLAGSMITH_CLIENT_ENVIRONMENT_KEY"]
    dsn = dsn or cfg.get("CONDITION_PG_DSN", "postgresql://postgres:password@localhost:5432/flagsmith")
    people: dict[str, dict[str, Any]] = {}
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(_TRAIT_SQL, (env_key,))
        for ident, k, vt, s, i, f, b in cur:
            unit = people.setdefault(ident, {"identifier": ident, "traits": {}})
            if k is not None:
                unit["traits"][k] = _typed_trait(vt, s, i, f, b)
    pop = list(people.values())
    return pop[:limit] if limit else pop
