You have the Flagsmith source above plus PLAN.md and INTERFACES.md attached. Write production-quality Python 3.12 for ONLY:
- `src/condition/report.py`: render the report card (rich table) and JSON.
- `src/condition/compile.py`: Policy → Flagsmith segment specs per INTERFACES.md (DNF → segment rules JSON shape accepted by the API serializer `SegmentRuleSerializer` / CLI `segment create --rules`: top-level rule type and nesting; check depth<=2, conditions<=100, value<=1000; bool values "true"/"false"). Verify the exact JSON shape against the API serializers in the source above and cite them.
- tests/test_compile.py: compile a 2-rule policy, assert JSON shape, depth<=2, bool values 'true'/'false', and that evaluating the compiled segments with flag_engine (via flagsmith.mappers-style contexts) assigns the same variants as the policy on 200 synthetic trait dicts.
Output each file in a fenced block preceded by its path. Keep total output under 600 lines.
