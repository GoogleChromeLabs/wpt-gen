# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for gap score reporting."""

import json
from pathlib import Path
from typing import Any

from benchmark.gap_matcher import (
    CatalogScore,
    CoveredCount,
    MatchCount,
    TotalCount,
)
from benchmark.gap_score_report import (
    build_report_markdown,
    catalog_section,
    write_score,
)
from benchmark.gap_scoring import GapScoreSummary


def _summary() -> GapScoreSummary:
    return GapScoreSummary(
        verdict_flip_rate=0.5,
        mechanical_failures=0,
        model="test-model",
        provider="test-provider",
    )


def _absent_summary() -> GapScoreSummary:
    return GapScoreSummary()


def test_write_score_records_flip_rate(tmp_path: Path) -> None:
    out_dir = tmp_path / "score"

    write_score(out_dir, _summary())

    data = json.loads((out_dir / "score.json").read_text(encoding="utf-8"))
    assert data["verdict_flip_rate"] == 0.5
    assert data["mechanical_failures"] == 0
    assert data["model"] == "test-model"
    assert data["provider"] == "test-provider"


def test_build_report_markdown_shows_checks_and_flip_rates() -> None:
    report_json: dict[str, Any] = {
        "summary": {"mechanical_failures": 0, "model": "m", "provider": "p"},
        "flip_rates": {
            "overall": 0.25,
            "by_entry": {"corpus-example": 0.25},
            "report_only": True,
        },
        "wpt_pin": "pin-value",
        "repeats": 3,
        "mechanical_checks": ["errored_run_is_error"],
    }

    report = build_report_markdown(report_json)

    assert "# Gap Analysis Report" in report
    assert "Failures: 0. These gate the run." in report
    assert "- `errored_run_is_error`" in report
    assert "Report only; never gated." in report
    assert "Overall: 0.25" in report
    assert "### By feature type" not in report
    assert "| corpus-example | 0.25 |" in report
    assert "model: m" in report
    assert "provider: p" in report


def test_build_report_markdown_uses_na_for_absent_values() -> None:
    report = build_report_markdown({"summary": {}, "flip_rates": {}})

    assert "Failures: n/a. These gate the run." in report
    assert "Overall: n/a" in report
    assert "model: n/a" in report
    assert "provider: n/a" in report


def test_absent_summary_defaults_are_reportable() -> None:
    assert _absent_summary().verdict_flip_rate is None
    assert _absent_summary().mechanical_failures is None


def _catalog_score() -> CatalogScore:
    return CatalogScore(
        gap=MatchCount(4, 4),
        partial=MatchCount(3, 6),
        covered=CoveredCount(20, 6, 6),
        untestable=TotalCount(1),
        judge_only=["judge-only-id"],
        validation_problems=["raw problem text"],
        gap_matched_ids={"gap-id"},
        partial_matched_ids={"partial-id"},
        covered_matched_ids={"covered-id"},
        covered_suggestion_ids={"R1"},
    )


def test_catalog_section_is_aggregate_only(tmp_path: Path) -> None:
    out = tmp_path / "out"
    artifact = out / "runs" / "foo" / "rep-0" / "catalog_matches.json"

    section = catalog_section(
        out, _catalog_score(), ["raw problem text"], [artifact]
    )

    assert section == {
        "validation": {"ok": False, "failures": 1},
        "artifacts": ["runs/foo/rep-0/catalog_matches.json"],
        "gap": {"matched": 4, "total": 4},
        "partial": {"matched": 3, "total": 6},
        "covered": {
            "suggestions": 20,
            "behaviors_matched": 6,
            "behaviors_total": 6,
        },
        "untestable": {"total": 1},
    }
    serialized = json.dumps(section)
    for sentinel in [
        "judge-only-id",
        "gap-id",
        "covered-id",
        "raw problem text",
    ]:
        assert sentinel not in serialized


def test_catalog_section_without_a_catalog_omits_counts(
    tmp_path: Path,
) -> None:
    section = catalog_section(tmp_path / "out", None, ["missing"], [])

    assert section == {
        "validation": {"ok": False, "failures": 1},
        "artifacts": [],
    }


def _catalog_report(validation_failures: int = 0) -> dict[str, Any]:
    return {
        "summary": {"mechanical_failures": 0},
        "flip_rates": {"overall": 0.0, "by_entry": {}},
        "entries": [
            {
                "id": "audiolistener",
                "flip_rate": 0.0,
                "catalog": {
                    "gap": {"matched": 4, "total": 4},
                    "partial": {"matched": 3, "total": 6},
                    "covered": {
                        "suggestions": 20,
                        "behaviors_matched": 6,
                        "behaviors_total": 6,
                    },
                    "untestable": {"total": 1},
                    "validation": {
                        "ok": validation_failures == 0,
                        "failures": validation_failures,
                    },
                    "artifacts": [
                        "runs/audiolistener/rep-0/catalog_matches.json"
                    ],
                },
            }
        ],
    }


def test_build_report_markdown_renders_catalog_match() -> None:
    report = build_report_markdown(_catalog_report())

    assert "## Catalog match" in report
    assert "| audiolistener | 4/4 | 3/6 | 20 | ok |" in report


def test_build_report_markdown_reports_catalog_validation_failures() -> None:
    report = build_report_markdown(_catalog_report(validation_failures=2))

    assert "| audiolistener | 4/4 | 3/6 | 20 | failed (2) |" in report
