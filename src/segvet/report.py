"""The report card (PLAN §3.1): one row per candidate - rich table, JSON and markdown.

Columns: Candidate | Source | In-sample gain | Held-out gain (95% CI) | Data enough? |
Flagsmith safety | Verdict (+ the number that decided it). Gains are vs the binding baseline
(the baseline the candidate came closest to losing against); baselines show their gap to the
best baseline. Gate A verdicts are frequentist (bootstrap CIs, Holm), labelled as such.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

STYLES = {"PASS": "bold green", "REFUSED": "bold red", "BLOCKED": "bold red",
          "NOT_ENOUGH_DATA": "bold yellow", "BASELINE": "dim"}
COLUMNS = ["Candidate", "Source", "In-sample gain", "Held-out gain (95% CI)", "Data enough?",
           "Flagsmith safety", "Verdict"]


def _f(x: Any, d: int = 4) -> str:
    return "-" if x is None else f"{x:+.{d}f}"


def cells(row: Mapping[str, Any]) -> list[str]:
    g = row.get("gate_a") or {}
    if row["verdict"] == "BASELINE":
        held = f"{g.get('value', 0):.4f} (Δ {_f(g.get('gain'))})"
        ins = f"{g.get('train_value', 0):.4f} (Δ {_f(g.get('train_gain'))})"
        enough = "-"
    else:
        ci = g.get("ci") or [None, None]
        held = f"{_f(g.get('gain'))} ({_f(ci[0])} to {_f(ci[1])}) vs {g.get('baseline')}"
        ins = _f(g.get("train_gain"))
        p = g.get("power") or {}
        enough = "yes" if p.get("enough") else f"no: MDE {p.get('mde', 0):.4f}, n≈{p.get('n_required', 0):,}"
    gb = row.get("gate_b")
    if gb is None:
        safety = "not run"
    else:
        codes = sorted({f.get("code") for f in gb.get("findings", []) if f.get("code")})
        safety = ("BLOCK" if gb.get("blocking") else "clean" if not codes else "warn") + (
            f" ({', '.join(codes)})" if codes else "")
    cert = g.get("engine_certified")
    if cert:
        safety += f"; engine agrees {cert['agree']:,}/{cert['units']:,}"
    return [row["candidate"], row["source"], ins, held, enough, safety, row["verdict"]]


def header(res: Mapping[str, Any]) -> list[str]:
    c = res.get("context", {})
    pr = res.get("prereg", {})
    src = res.get("source", {})
    return [
        f"Decision: {c.get('description', c.get('name'))}",
        (f"Arms: {', '.join(c.get('arms', []))} | objective: {res['objective']} (primary, binary outcome) | "
         f"min effect {res['min_effect']:g}"),
        (f"Data: {src.get('source')} | {res['n_train']:,} train / {res['n_test']:,} held-out units | "
         f"prereg seed {pr.get('seed')} | test ids sha256 {str(pr.get('test_ids_sha256'))[:12]} | "
         f"candidates frozen sha256 {str(pr.get('candidates_sha256'))[:12]} before the test set was opened"),
        f"Stats (frequentist): {res['estimator']}; {res['n_boot']} resamples, seed {res['seed']}; {res['multiplicity']}",
    ]


def build_table(res: Mapping[str, Any]) -> Table:
    t = Table(title=f"Segment Vet report card: {res.get('context', {}).get('name', '')}",
              box=box.SIMPLE_HEAVY, show_lines=True, header_style="bold")
    for col in COLUMNS:
        t.add_column(col, overflow="fold", justify="right" if "gain" in col else "left")
    for row in res["rows"]:
        c = cells(row)
        v = Text(c[-1], style=STYLES.get(c[-1], ""))
        if row.get("reason") and row["verdict"] != "BASELINE":
            v.append("\n" + row["reason"], style="dim")
        t.add_row(*c[:-1], v)
    return t


def print_report(res: Mapping[str, Any], console: Console | None = None) -> None:
    con = console or Console()
    for line in header(res):
        con.print(line, highlight=False)
    con.print(build_table(res))
    con.print(f"[bold]Recommendation:[/bold] {res['recommendation']['text']}", highlight=False)


def to_json(res: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(res, default=str))


def to_markdown(res: Mapping[str, Any]) -> str:
    out = [f"# Segment Vet report card: {res.get('context', {}).get('name', '')}", ""]
    out += [f"- {h}" for h in header(res)] + [""]
    out.append("| " + " | ".join(COLUMNS) + " | Reason |")
    out.append("|" + "---|" * (len(COLUMNS) + 1))
    for row in res["rows"]:
        c = [x.replace("|", "\\|") for x in cells(row)]
        c[-1] = f"**{c[-1]}**"
        out.append("| " + " | ".join(c) + " | " + str(row.get("reason", "")).replace("|", "\\|") + " |")
    out += ["", f"**Recommendation:** {res['recommendation']['text']}", ""]
    return "\n".join(out)


def write_reports(res: Mapping[str, Any], out_dir: Path | str) -> dict[str, str]:
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.json").write_text(json.dumps(to_json(res), indent=1) + "\n")
    (d / "report.md").write_text(to_markdown(res))
    return {"json": str(d / "report.json"), "md": str(d / "report.md")}
