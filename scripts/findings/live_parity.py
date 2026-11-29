"""Live parity: offline harness (SDK mappers + flag_engine over the pulled environment document)
vs the running Flagsmith server (`flagsmith evaluate --identity ... --trait ... --json`).

    uv run python scripts/findings/live_parity.py [--n 2000] [--feature email_campaign] [--json]

Population = identities persisted in the environment (Postgres), with their typed traits.
Pass criterion: value AND variant equal for every sampled identity.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_common import live_evaluate_many, pull_document

from condition.harness import Evaluator, load_persisted_population


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--feature", default="email_campaign")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    doc = pull_document()
    pop = load_persisted_population(limit=a.n)
    ev = Evaluator(doc)
    t0 = time.time()
    offline = [ev.evaluate(u["identifier"], u["traits"])["flags"][a.feature] for u in pop]
    t_off = time.time() - t0
    t0 = time.time()
    live = live_evaluate_many(pop, a.feature)
    t_live = time.time() - t0

    mismatches = []
    reason_mismatch = 0
    for u, o, lv in zip(pop, offline, live):
        if (o["value"], o["variant"], o["enabled"]) != (lv["value"], lv.get("variant"), lv["enabled"]):
            mismatches.append({"identifier": u["identifier"], "offline": o, "live": lv})
        if o["reason"] != lv.get("reason"):
            reason_mismatch += 1
    out = {
        "feature": a.feature,
        "n": len(pop),
        "matched": len(pop) - len(mismatches),
        "mismatches": len(mismatches),
        "reason_mismatches": reason_mismatch,
        "offline_variants": dict(Counter(o["variant"] for o in offline)),
        "live_variants": dict(Counter(lv.get("variant") for lv in live)),
        "document": {
            "api_key": doc["api_key"],
            "use_identity_composite_key_for_hashing": doc.get("use_identity_composite_key_for_hashing"),
            "segments": [s["name"] for s in doc["project"]["segments"]],
        },
        "seconds": {"offline": round(t_off, 2), "live": round(t_live, 1)},
        "examples": mismatches[:5],
    }
    if a.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        print(f"parity {a.feature}: {out['matched']}/{out['n']} identical (value+variant+enabled); "
              f"reason mismatches {reason_mismatch}")
        print(f"offline {out['offline_variants']}  live {out['live_variants']}")
        print(f"offline {t_off:.2f}s, live {t_live:.1f}s; segments in doc: {out['document']['segments']}")
        for m in out["examples"]:
            print("MISMATCH", m)
    return 0 if not mismatches else 1


if __name__ == "__main__":
    raise SystemExit(main())
