# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Score output and report formatting for the gap benchmark."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from benchmark.gap_matcher import CatalogScore
from benchmark.gap_scoring import GapScoreSummary


def catalog_section(
    out: Path,
    score: CatalogScore | None,
    problems: list[str],
    artifacts: list[Path],
) -> dict[str, Any]:
    """The public report's catalog aggregates, never ids or raw problems."""
    section: dict[str, Any] = {
        "validation": {
            "ok": not problems,
            "failures": len(problems),
        },
        "artifacts": [path.relative_to(out).as_posix() for path in artifacts],
    }
    if score is not None:
        section.update(
            {
                "gap": {
                    "matched": score.gap.matched,
                    "total": score.gap.total,
                },
                "partial": {
                    "matched": score.partial.matched,
                    "total": score.partial.total,
                },
                "covered": {
                    "suggestions": score.covered.suggestions,
                    "behaviors_matched": score.covered.behaviors_matched,
                    "behaviors_total": score.covered.behaviors_total,
                },
                "untestable": {"total": score.untestable.total},
            }
        )
    return section


def _format_float(value: float | None) -> str:
    """Format a metric, using n/a when the metric was not recorded."""
    return "n/a" if value is None else f"{value:.2f}"


def _format_int(value: int | None) -> str:
    """Format a count, using n/a when the count was not recorded."""
    return "n/a" if value is None else str(value)


def _format_ratio(value: Any) -> str:
    """Format a matched/total pair, using n/a when it was not recorded."""
    if not isinstance(value, dict):
        return "n/a"
    matched = value.get("matched")
    total = value.get("total")
    if matched is None or total is None:
        return "n/a"
    return f"{matched}/{total}"


def _format_covered(value: Any) -> str:
    """Format the count of covered suggestions, or n/a when absent."""
    if not isinstance(value, dict):
        return "n/a"
    suggestions = value.get("suggestions")
    return "n/a" if suggestions is None else str(suggestions)


def _format_validation(value: Any) -> str:
    """Format a catalog validation result without echoing problem text."""
    if not isinstance(value, dict):
        return "n/a"
    if value.get("ok"):
        return "ok"
    return f"failed ({value.get('failures', 0)})"


def write_score(out_dir: Path, summary: GapScoreSummary) -> None:
    """Write the machine-readable score file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(summary), indent=2)
    (out_dir / "score.json").write_text(payload, encoding="utf-8")


def build_report_markdown(report_json: dict[str, Any]) -> str:
    """Render the human-readable gap report, including flip-rate breakdowns."""
    summary: dict[str, Any] = report_json.get("summary", {})
    flips: dict[str, Any] = report_json.get("flip_rates", {})
    lines = [
        "# Gap Analysis Report",
        "",
        (
            f"WPT pin: `{report_json.get('wpt_pin', 'n/a')}` · "
            f"repeats: {report_json.get('repeats', 'n/a')} · "
            f"model: {summary.get('model') or 'n/a'} · "
            f"provider: {summary.get('provider') or 'n/a'}"
        ),
        "",
        "## Mechanical checks",
        "",
        (
            f"Failures: {_format_int(summary.get('mechanical_failures'))}. "
            "These gate the run."
        ),
        "",
    ]
    for name in report_json.get("mechanical_checks", []):
        lines.append(f"- `{name}`")
    lines.extend(
        ["", "## Verdict flip rate", "", "Report only; never gated.", ""]
    )
    overall = flips.get("overall")
    lines.append(f"Overall: {_format_float(overall)}")
    lines.extend(
        ["", "### By entry", "", "| entry | flip rate |", "| --- | ---: |"]
    )
    for entry_id, rate in sorted(flips.get("by_entry", {}).items()):
        lines.append(f"| {entry_id} | {_format_float(rate)} |")

    entries = report_json.get("entries") or []
    if any(entry.get("catalog") for entry in entries):
        lines.extend(
            [
                "",
                "## Catalog match",
                "",
                (
                    "| entry | gaps | partial | covered suggestions "
                    "| validation |"
                ),
                "| --- | ---: | ---: | ---: | --- |",
            ]
        )
        for entry in entries:
            catalog = entry.get("catalog") or {}
            cells = [
                str(entry.get("id", "")),
                _format_ratio(catalog.get("gap")),
                _format_ratio(catalog.get("partial")),
                _format_covered(catalog.get("covered")),
                _format_validation(catalog.get("validation")),
            ]
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
