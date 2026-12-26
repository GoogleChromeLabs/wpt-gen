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
    provenance_section,
    write_score,
)
from benchmark.gap_scoring import GapScoreSummary, RepeatGapCounts


def _summary() -> GapScoreSummary:
    return GapScoreSummary(
        mechanical_failures=0,
        model="test-model",
        provider="test-provider",
    )


def _absent_summary() -> GapScoreSummary:
    return GapScoreSummary()


def test_write_score_records_the_summary(tmp_path: Path) -> None:
    out_dir = tmp_path / "score"

    write_score(out_dir, _summary())

    data = json.loads((out_dir / "score.json").read_text(encoding="utf-8"))
    assert data["mechanical_failures"] == 0
    assert data["model"] == "test-model"
    assert data["provider"] == "test-provider"


def test_provenance_section_is_paths_and_hashes_only() -> None:
    section = provenance_section(
        repo_commit="abc123",
        wpt_pin="wpt-pin",
        web_features_commit="wf-pin",
        catalog_paths={
            "audiolistener": "benchmarks/gap/catalogs/audiolistener.yaml"
        },
        catalog_hashes={"audiolistener": "catalog-hash"},
    )

    assert section == {
        "repo_commit": "abc123",
        "wpt_pin": "wpt-pin",
        "web_features_commit": "wf-pin",
        "catalogs": {
            "audiolistener": {
                "path": "benchmarks/gap/catalogs/audiolistener.yaml",
                "sha256": "catalog-hash",
            }
        },
    }
    serialized = json.dumps(section)
    for sentinel in ["behavior-id", "anchor-id", "term", "raw problem text"]:
        assert sentinel not in serialized


def test_provenance_section_records_missing_hash_as_none() -> None:
    section = provenance_section(
        repo_commit=None,
        wpt_pin="wpt-pin",
        web_features_commit="wf-pin",
        catalog_paths={"broken": "catalogs/broken.yaml"},
        catalog_hashes={},
    )

    assert section["repo_commit"] is None
    assert section["catalogs"]["broken"]["sha256"] is None


def test_build_report_markdown_shows_checks_and_provenance() -> None:
    report_json: dict[str, Any] = {
        "summary": {"mechanical_failures": 0, "model": "m", "provider": "p"},
        "wpt_pin": "pin-value",
        "provenance": {
            "repo_commit": "abc123",
            "web_features_commit": "wf-pin",
            "catalogs": {
                "corpus-example": {
                    "path": "catalogs/corpus-example.yaml",
                    "sha256": "catalog-hash",
                }
            },
        },
        "repeats": 3,
        "mechanical_checks": ["errored_run_is_error"],
    }

    report = build_report_markdown(report_json)

    assert "# Gap Analysis Report" in report
    assert "Failures: 0. These gate the run." in report
    assert "- `errored_run_is_error`" in report
    assert "model: m" in report
    assert "provider: p" in report
    assert "Repo commit: `abc123`" in report
    assert "web-features commit: `wf-pin`" in report
    assert (
        "| corpus-example | `catalogs/corpus-example.yaml` | `catalog-hash` |"
        in report
    )


def test_build_report_markdown_uses_na_for_absent_values() -> None:
    report = build_report_markdown({"summary": {}})

    assert "Failures: n/a. These gate the run." in report
    assert "model: n/a" in report
    assert "provider: n/a" in report
    assert "Repo commit: `n/a`" in report
    assert "No catalog provenance recorded." in report


def test_build_report_markdown_renders_quality_gates() -> None:
    report = build_report_markdown(
        {
            "summary": {"mechanical_failures": 1},
            "quality_gates": {
                "thresholds": {
                    "min_gap_recall": 1.0,
                    "max_mechanical_issues": 0,
                },
                "failures": ["mechanical failures 1 > 0"],
            },
        }
    )

    assert "## Quality gates" in report
    assert "min_gap_recall: `1.0`" in report
    assert "- mechanical failures 1 > 0" in report


def test_absent_summary_defaults_are_reportable() -> None:
    assert _absent_summary().mechanical_failures is None


def _catalog_score() -> CatalogScore:
    return CatalogScore(
        gap=MatchCount(4, 4),
        partial=MatchCount(3, 6),
        covered=CoveredCount(20, 6, 6),
        untestable=TotalCount(1),
        validation_problems=["raw problem text"],
        gap_matched_ids={"gap-id"},
        partial_matched_ids={"partial-id"},
        covered_matched_ids={"covered-id"},
    )


def test_catalog_section_is_aggregate_only(tmp_path: Path) -> None:
    out = tmp_path / "out"
    artifact = out / "runs" / "foo" / "rep-0" / "catalog_matches.json"

    section = catalog_section(
        out,
        _catalog_score(),
        ["raw problem text"],
        [artifact],
        repeat_covered=[7, None, 13],
    )

    assert section == {
        "validation": {"ok": False, "failures": 1},
        "artifacts": ["runs/foo/rep-0/"],
        "gap": {"matched": 4, "total": 4},
        "partial": {"matched": 3, "total": 6},
        "covered": {
            "suggestions_per_repeat": [7, None, 13],
            "behaviors_matched": 6,
            "behaviors_total": 6,
        },
        "untestable": {"total": 1},
        "judge": {"reviewed": 0, "matched": 0, "failures": 0},
    }
    serialized = json.dumps(section)
    for sentinel in [
        "gap-id",
        "covered-id",
        "raw problem text",
        "catalog_matches.json",
        "judge_verdicts.json",
    ]:
        assert sentinel not in serialized


def test_catalog_section_includes_repeat_gap_counts(tmp_path: Path) -> None:
    out = tmp_path / "out"
    repeats = RepeatGapCounts(
        per_repeat=(11, None, 11), every_repeat=0, total=14
    )

    section = catalog_section(
        out, _catalog_score(), [], [], repeat_gaps=repeats
    )

    assert section["repeat_gaps"] == {
        "per_repeat": [11, None, 11],
        "every_repeat": 0,
        "total": 14,
    }
    assert "gap-id" not in json.dumps(section)


def test_build_report_markdown_omits_judge_evidence() -> None:
    report = _catalog_report()
    report["entries"][0]["catalog"]["judge"] = {
        "reviewed": 1,
        "matched": 1,
        "failures": 0,
        "evidence": "SENTINEL-EVIDENCE",
        "reason": "SENTINEL-REASON",
        "raw_prompt": "SENTINEL-PROMPT",
    }

    markdown = build_report_markdown(report)

    assert "1/1" in markdown
    for sentinel in [
        "SENTINEL-EVIDENCE",
        "SENTINEL-REASON",
        "SENTINEL-PROMPT",
        "catalog_matches.json",
        "judge_verdicts.json",
    ]:
        assert sentinel not in markdown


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
        "entries": [
            {
                "id": "audiolistener",
                "catalog": {
                    "gap": {"matched": 4, "total": 4},
                    "repeat_gaps": {
                        "per_repeat": [4, 3, 4],
                        "every_repeat": 3,
                        "total": 4,
                    },
                    "partial": {"matched": 3, "total": 6},
                    "covered": {
                        "suggestions_per_repeat": [7, None, 13],
                        "behaviors_matched": 6,
                        "behaviors_total": 6,
                    },
                    "untestable": {"total": 1},
                    "validation": {
                        "ok": validation_failures == 0,
                        "failures": validation_failures,
                    },
                    "artifacts": ["runs/audiolistener/rep-0/"],
                },
            }
        ],
    }


def test_build_report_markdown_renders_catalog_match() -> None:
    report = build_report_markdown(_catalog_report())

    assert "## Catalog match" in report
    assert (
        "| audiolistener | 4/4 | 4/4, 3/4, 4/4 | 3/4 "
        "| 3/6 | 7, failed, 13 | n/a | n/a | ok |"
    ) in report


def test_build_report_markdown_reports_catalog_validation_failures() -> None:
    report = build_report_markdown(_catalog_report(validation_failures=2))

    assert (
        "| audiolistener | 4/4 | 4/4, 3/4, 4/4 | 3/4 "
        "| 3/6 | 7, failed, 13 | n/a | n/a | failed (2) |"
    ) in report


def test_build_report_markdown_marks_errored_repeat_failed() -> None:
    report = _catalog_report()
    report["entries"][0]["catalog"]["repeat_gaps"] = {
        "per_repeat": [4, None, 4],
        "every_repeat": 0,
        "total": 4,
    }

    markdown = build_report_markdown(report)

    assert "| audiolistener | 4/4 | 4/4, failed, 4/4 | 0/4 |" in markdown
