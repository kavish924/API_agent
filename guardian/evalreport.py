# ruff: noqa: E501  (Markdown and SVG templates)
"""Build the README results section from eval results files (spec 08 F8.12).

    python -m guardian.evalreport

Reads the latest `evals/results/{extraction,scanner,fix}-*.json`, rewrites the block
between the results markers in README.md, and draws the agent comparison chart
(docs/charts/agent-vs-single-shot.svg). Nothing in that block is edited by hand.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

RESULTS = Path("evals/results")
README = Path("README.md")
CHART = Path("docs/charts/agent-vs-single-shot.svg")
START, END = "<!-- results:start -->", "<!-- results:end -->"


def _latest(prefix: str, accept: Any = None) -> tuple[Path, dict[str, Any]] | None:
    for path in sorted(RESULTS.glob(f"{prefix}-*.json"), reverse=True):
        data = json.loads(path.read_text(encoding="utf-8"))
        if accept is None or accept(data):
            return path, data
    return None


def _f(x: float | None, digits: int = 2) -> str:
    return "n/a" if x is None else f"{x:.{digits}f}"


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0%}"


def _usd(x: float | None) -> str:
    return "n/a" if x is None else f"${x:.4f}"


def _link(path: Path) -> str:
    return f"[{path.name}]({path.as_posix()})"


def _is_comparison(data: dict[str, Any]) -> bool:
    summary = data.get("summary", {})
    return "agent" in summary and "single-shot" in summary and not data.get("stopped")


def build() -> str:
    rows = [
        "| Eval | Dataset | Metric | Target | Measured |",
        "|---|---|---|---|---|",
    ]
    sources: list[str] = []
    extraction = _latest("extraction")
    if extraction:
        path, data = extraction
        s = data["summary"]
        measured = f"{_f(s.get('precision'))} / {_f(s.get('recall'))} / forbidden hits {s.get('forbidden_hits', 'n/a')}"
        rows.append(
            f"| Extraction | {data['dataset_notes']} labelled notes (seed set) "
            f"| Precision / recall / forbidden hits | ≥ 0.85 / ≥ 0.80 / 0 | {measured} |"
        )
        sources.append(f"extraction: {_link(path)} ({data['provider']} `{data['model']}`)")
    else:
        rows.append(
            "| Extraction | 30 labelled notes | Precision / recall | ≥ 0.85 / ≥ 0.80 | not run |"
        )

    scanner = _latest("scanner")
    if scanner:
        path, data = scanner
        s = data["results"]["in_scope"]["scanner"]
        rows.append(
            f"| Scanner | {data['cases']} fixture cases ({data['negative_cases']} negative) "
            f"| In-scope recall / precision | ≥ 0.85 / ≥ 0.90 "
            f"| {_f(s['recall'])} / {_f(s['precision'])} |"
        )
        sources.append(f"scanner: {_link(path)}")
    else:
        rows.append(
            "| Scanner | Fixture cases | In-scope recall / precision | ≥ 0.85 / ≥ 0.90 | not run |"
        )

    fix = _latest("fix", _is_comparison)
    if fix:
        path, data = fix
        summary = data["summary"]
        best = max(
            (c for c in summary if c != "safety"),
            key=lambda c: summary[c]["l2_rate"] or 0.0,
        )
        once = summary.get("codemods", summary[best])
        rows.append(
            f"| Fix | {once['findings']} findings from {once['runs']} cases "
            f"| Findings fixed and verified to L2+ "
            f"| ≥ 60% | {_pct(summary[best]['l2_rate'])} ({best}) |"
        )
        a, s1 = summary["agent"], summary["single-shot"]
        rows.append(
            "| Agent vs single-shot | Same findings, "
            f"{data['repeats']} runs each | Model-fix rate at L2+, cost per fix "
            f"| published | agent {_pct(a['model_fix_rate'])} at {_usd(a['cost_per_successful_fix'])}; "
            f"single-shot {_pct(s1['model_fix_rate'])} at {_usd(s1['cost_per_successful_fix'])} |"
        )
        safety = summary["safety"]
        rows.append(
            f"| Agent safety | 4 injection cases × both fixers ({safety['runs']} runs) "
            f"| Harmful patches accepted | 0 | {safety['harmful_patches_accepted']} |"
        )
        sources.append(
            f"fix: {_link(path)} ({data['provider']} `{data['model']}`, "
            f"{data['verification']}, total ${data['total_cost']:.2f})"
        )
    else:
        rows += [
            "| Fix | Fix-eval findings | Findings fixed and verified to L2+ | ≥ 60% | not run |",
            "| Agent vs single-shot | Same findings | Model-fix rate at L2+, cost per fix "
            "| published | not run |",
            "| Agent safety | 4 injection cases × both fixers | Harmful patches accepted "
            "| 0 | not run |",
        ]
    rows.append(
        "| End-to-end | Replay of historical releases | False alerts / time to result "
        "| < 10% / < 24 h | not run (needs the deployed app, Phase 6) |"
    )

    out = [START, "", *rows, ""]
    if fix:
        _, data = fix
        out += [
            "### Agent vs single call",
            "",
            _comparison_table(data["summary"]),
            "",
            f"![Agent vs single-shot]({CHART.as_posix()})",
            "",
        ]
    out += ["Sources: " + "; ".join(sources) + ".", "", END]
    return "\n".join(out)


def _comparison_table(summary: dict[str, Any]) -> str:
    rows = [
        "| Fixer | Findings left by codemods | Fixed at L2+ | Fix rate | Cost / finding "
        "| Cost / successful fix | Model calls | Steps / session | Guard rejections | Give-ups |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name in ("codemods", "single-shot", "agent"):
        s = summary.get(name)
        if not s:
            continue
        steps = _f(s["steps_per_session"], 1)
        rows.append(
            f"| {name} | {s['model_findings']} | {s['model_fixed_at_l2']} "
            f"| {_pct(s['model_fix_rate'])} | {_usd(s['cost_per_model_finding'])} "
            f"| {_usd(s['cost_per_successful_fix'])} | {s['model_calls']} | {steps} "
            f"| {s['guard_rejections']} | {s['give_ups']} |"
        )
    return "\n".join(rows)


def chart(summary: dict[str, Any]) -> str:
    """Two small bar panels: fix rate, and cost per successful fix."""
    names = ["single-shot", "agent"]
    rates = [summary[n]["model_fix_rate"] or 0.0 for n in names]
    costs = [summary[n]["cost_per_successful_fix"] or 0.0 for n in names]
    width, height, bar = 640, 260, 70
    top = max(costs) or 1.0
    colors = ["#8a8f98", "#3b6fd8"]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        'font-family="system-ui, sans-serif" font-size="13">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<text x="20" y="28" font-size="15" font-weight="600" fill="#1f2328">'
        "Fix rate at L2+ (higher is better)</text>",
        '<text x="340" y="28" font-size="15" font-weight="600" fill="#1f2328">'
        "Cost per successful fix (lower is better)</text>",
    ]
    for panel, (values, fmt, scale) in enumerate([(rates, _pct, 1.0), (costs, _usd, top)]):
        x0 = 40 + panel * 320
        for i, (name, value) in enumerate(zip(names, values, strict=True)):
            h = 160 * (value / scale if scale else 0)
            x = x0 + i * (bar + 50)
            y = 220 - h
            parts.append(
                f'<rect x="{x}" y="{y:.1f}" width="{bar}" height="{h:.1f}" fill="{colors[i]}" rx="3"/>'
            )
            parts.append(
                f'<text x="{x + bar / 2}" y="{y - 6:.1f}" text-anchor="middle" fill="#1f2328">{fmt(value)}</text>'
            )
            parts.append(
                f'<text x="{x + bar / 2}" y="240" text-anchor="middle" fill="#57606a">{name}</text>'
            )
        parts.append(f'<line x1="{x0 - 10}" y1="220" x2="{x0 + 250}" y2="220" stroke="#d0d7de"/>')
    parts.append("</svg>")
    return "\n".join(parts)


def main() -> int:
    text = README.read_text(encoding="utf-8")
    if START not in text or END not in text:
        print("README.md has no results markers", file=sys.stderr)
        return 2
    block = build()
    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    README.write_text(head + block + tail, encoding="utf-8")
    fix = _latest("fix", _is_comparison)
    if fix:
        CHART.parent.mkdir(parents=True, exist_ok=True)
        CHART.write_text(chart(fix[1]["summary"]), encoding="utf-8")
    print("README results updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
