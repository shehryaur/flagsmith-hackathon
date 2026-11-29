# Condition — internal interfaces (contract between modules)

Package: `src/condition/`. Python 3.12, run with `uv run`. Tests in `tests/`, run `uv run pytest`.
Never add model/LLM calls inside `src/condition/` except `src/condition/llm_candidates.py` (optional, isolated).

## Data types (plain dicts / dataclasses in `condition/types.py`)

- **Trait record**: `dict[str, str|int|float|bool]` scalar traits.
- **Unit (experiment row)**: `{"identifier": str, "traits": TraitRecord, "arm": str, "propensity": float, "outcomes": {"visit": 0/1, "conversion": 0/1, "spend": float}}`
- **Condition**: `{"property": str, "operator": <Flagsmith operator>, "value": str}` — exactly Flagsmith's segment condition shape.
- **Rule (one policy branch)**: `{"name": str, "any_of": [[Condition, ...], ...], "variant": str}` — DNF: matches if ANY inner list has ALL conditions true. Evaluated with Flagsmith semantics (use `condition.harness` / flag_engine, never a hand-rolled matcher, for anything that goes to Flagsmith).
- **Policy**: `{"name": str, "source": "search"|"llm"|"baseline"|"human", "rules": [Rule, ...] (ordered = priority 0..n-1), "default": str}` — every unit gets a variant: first matching rule wins, else `default`.
- **Verdict row** (report card): `{"candidate": str, "source": str, "gate_a": {...}, "gate_b": {...}|None, "verdict": "PASS"|"REFUSED"|"BLOCKED"|"NOT_ENOUGH_DATA", "reason": str}`.

## Compile output (`condition.compile.compile_policy(policy, feature) -> list[SegmentSpec]`)
`SegmentSpec = {"segment_name": str, "rules": <Flagsmith segment rules JSON>, "override": {"feature": str, "value": str, "enabled": true, "priority": int}}`
Segment rules JSON = `[{"type":"ALL","rules":[{"type":"ANY","rules":[...]}]}]`-style accepted by `flagsmith segment create --rules @file` (depth <= 2, <=100 conditions, values <=1000 chars). One segment per Rule.

## Harness (`condition.harness`)
- `load_document(path) -> dict` (output of `flagsmith environment document`)
- `evaluate(doc, identifier, traits) -> {"flags": {name: {"enabled","value","variant","reason"}}, "segments": [names]}` using `flagsmith.mappers` + `flag_engine.engine.get_evaluation_result`.
- `evaluate_population(doc, population) -> list[result]` where population = `[{"identifier","traits"}]`.

## Gate B (`condition.gate_b.check_change(doc_before, doc_after, population, running_experiment_features=set()) -> GateBReport`)
`GateBReport = {"blocking": bool, "findings": [{"code": "F1".."F11"|"FLIP"|"LIMIT", "severity": "block"|"warn"|"info", "message": str, "count": int, "examples": [...]}], "flips": int}`
Also `condition.lint.lint_rules(segment_rules_json, trait_types) -> findings` (static traps F3–F6, limits).

## Gate A (`condition.gate_a`)
`prereg(units, context, seed, test_frac) -> PreReg` (writes run/prereg.json, freezes test ids)
`evaluate_policy(policy, test_units, baseline_policies, objective) -> {"value","ci","vs_baseline": {...}, "n_matched", "power": {...}}`
Candidates are frozen before the test set is touched.

## CLI (`condition.cli:main`) subcommands
`condition run` (offline: CSV/units → report card), `condition gate-b` (two docs + population), `condition lint`, `condition replay` (Hillstrom → live Flagsmith), `condition ingest` (Flagsmith Postgres → units), `condition apply` (approved plan → flagsmith CLI), `condition verify` (live parity). All support `--json`.
