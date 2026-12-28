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
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from benchmark.gap_matcher import CatalogScore
from benchmark.gap_scoring import GapScoreSummary, RepeatGapCounts


def provenance_section(
    *,
    repo_commit: str | None,
    wpt_pin: str,
    web_features_commit: str,
    catalog_paths: dict[str, str],
    catalog_hashes: dict[str, str | None],
) -> dict[str, Any]:
    """Build the public provenance block: paths and hashes, never behavior detail."""
    return {
        "repo_commit": repo_commit,
        "wpt_pin": wpt_pin,
        "web_features_commit": web_features_commit,
        "catalogs": {
            entry_id: {
                "path": catalog_path,
                "sha256": catalog_hashes.get(entry_id),
            }
            for entry_id, catalog_path in catalog_paths.items()
        },
    }


def catalog_section(
    out: Path,
    score: CatalogScore | None,
    problems: list[str],
    artifacts: list[Path],
    repeat_gaps: RepeatGapCounts | None = None,
    repeat_covered: Sequence[int | None] = (),
) -> dict[str, Any]:
    """The public report's catalog aggregates, never ids or raw problems."""
    section: dict[str, Any] = {
        "validation": {
            "ok": not problems,
            "failures": len(problems),
        },
        # Name the repeat directories only; private filenames stay private.
        "artifacts": sorted(
            {
                path.parent.relative_to(out).as_posix() + "/"
                for path in artifacts
            }
        ),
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
                    "suggestions_per_repeat": list(repeat_covered),
                    "behaviors_matched": score.covered.behaviors_matched,
                    "behaviors_total": score.covered.behaviors_total,
                },
                "untestable": {"total": score.untestable.total},
                "judge": {
                    "reviewed": score.judge_reviewed,
                    "matched": score.judge_matched,
                    "failures": score.judge_failures,
                },
            }
        )
        if repeat_gaps is not None:
            section["repeat_gaps"] = {
                "per_repeat": list(repeat_gaps.per_repeat),
                "every_repeat": repeat_gaps.every_repeat,
                "total": repeat_gaps.total,
            }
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
    """Format covered suggestions per repeat, marking errored repeats."""
    counts = value.get("suggestions_per_repeat") if value else None
    return (
        ", ".join("failed" if n is None else str(n) for n in counts or [])
        or "n/a"
    )


def _format_validation(value: Any) -> str:
    """Format a catalog validation result without echoing problem text."""
    if not isinstance(value, dict):
        return "n/a"
    if value.get("ok"):
        return "ok"
    return f"failed ({value.get('failures', 0)})"


def _format_repeat_gaps(value: Any) -> str:
    """Format per-repeat gap counts, marking errored repeats as failed."""
    if not isinstance(value, dict):
        return "n/a"
    total = value.get("total")
    parts: list[str] = []
    for count in value.get("per_repeat") or []:
        if count is None:
            parts.append("failed")
        elif total is not None:
            parts.append(f"{count}/{total}")
        else:
            parts.append(str(count))
    return ", ".join(parts) or "n/a"


def _format_every_repeat(value: Any) -> str:
    """Format the count of gaps found in every repeat."""
    if not isinstance(value, dict):
        return "n/a"
    every = value.get("every_repeat")
    total = value.get("total")
    if every is None:
        return "n/a"
    return f"{every}/{total}" if total is not None else str(every)


def write_score(out_dir: Path, summary: GapScoreSummary) -> None:
    """Write the machine-readable score file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(summary), indent=2)
    (out_dir / "score.json").write_text(payload, encoding="utf-8")


def build_report_markdown(report_json: dict[str, Any]) -> str:
    """Render the human-readable gap report, with a table of catalog matches."""
    summary: dict[str, Any] = report_json.get("summary", {})
    provenance: dict[str, Any] = report_json.get("provenance") or {}
    catalog_provenance: dict[str, Any] = provenance.get("catalogs") or {}
    gates: dict[str, Any] = report_json.get("quality_gates") or {}
    lines = [
        "# Gap Analysis Report",
        "",
        (
            f"WPT pin: `{report_json.get('wpt_pin', 'n/a')}` · "
            f"repo: `{provenance.get('repo_commit') or 'n/a'}` · "
            f"web-features: `{provenance.get('web_features_commit') or 'n/a'}` · "
            f"repeats: {report_json.get('repeats', 'n/a')} · "
            f"model: {summary.get('model') or 'n/a'} · "
            f"provider: {summary.get('provider') or 'n/a'}"
        ),
        "",
        "## Provenance",
        "",
        (
            "Repo commit: "
            f"`{provenance.get('repo_commit') or 'n/a'}` · "
            "web-features commit: "
            f"`{provenance.get('web_features_commit') or 'n/a'}`"
        ),
        "",
    ]
    if catalog_provenance:
        lines.extend(["| catalog | path | sha256 |", "| --- | --- | --- |"])
        for entry_id, info in sorted(catalog_provenance.items()):
            lines.append(
                f"| {entry_id} | `{info.get('path') or 'n/a'}` | "
                f"`{info.get('sha256') or 'n/a'}` |"
            )
    else:
        lines.append("No catalog provenance recorded.")
    lines.extend(
        [
            "",
            "## Mechanical checks",
            "",
            (
                f"Failures: {_format_int(summary.get('mechanical_failures'))}. "
                "These gate the run."
            ),
            "",
        ]
    )
    for name in report_json.get("mechanical_checks", []):
        lines.append(f"- `{name}`")
    if gates:
        lines.extend(["", "## Quality gates", ""])
        thresholds = gates.get("thresholds") or {}
        lines.extend(
            [
                (
                    f"min_gap_recall: `{thresholds.get('min_gap_recall')}` · "
                    "max_mechanical_issues: "
                    f"`{thresholds.get('max_mechanical_issues')}`"
                ),
                "",
            ]
        )
        failures = gates.get("failures") or []
        if failures:
            lines.append("Failures:")
            lines.extend(f"- {failure}" for failure in failures)
        else:
            lines.append("No gate failures.")
    entries = report_json.get("entries") or []
    if any(entry.get("catalog") for entry in entries):
        lines.extend(
            [
                "",
                "## Catalog match",
                "",
                (
                    "| entry | gaps | gaps per repeat | gaps in every repeat "
                    "| partial | covered suggestions per repeat "
                    "| suggestions the judge matched / reviewed "
                    "| judge failures | validation |"
                ),
                "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for entry in entries:
            catalog = entry.get("catalog") or {}
            judge = catalog.get("judge") or {}
            judge_ratio = "n/a"
            if (
                judge.get("reviewed") is not None
                and judge.get("matched") is not None
            ):
                judge_ratio = f"{judge.get('matched')}/{judge.get('reviewed')}"
            cells = [
                str(entry.get("id", "")),
                _format_ratio(catalog.get("gap")),
                _format_repeat_gaps(catalog.get("repeat_gaps")),
                _format_every_repeat(catalog.get("repeat_gaps")),
                _format_ratio(catalog.get("partial")),
                _format_covered(catalog.get("covered")),
                judge_ratio,
                _format_int(judge.get("failures")),
                _format_validation(catalog.get("validation")),
            ]
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
