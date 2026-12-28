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

"""Tests for the gap benchmark mechanical checks."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchmark.gap_payload import GapPayload
from benchmark.gap_score_report import write_score
from benchmark.gap_scoring import (
    MECHANICAL_CHECKS,
    UNMAPPED_SUGGESTIONS_KEY,
    GapHarnessError,
    GapScoreSummary,
    assert_run_is_pinned,
    assert_run_not_errored,
    mechanical_issues,
)
from wptgen.config import Config
from wptgen.models import WorkflowError
from wptgen.phases.report_render import RequirementAudit
from wptgen.phases.utils import generate_safe

PIN = "ead4350d59e92c6b14484d910da87bc3096635b3"
CANARY = "test-canary-guid"
FEATURE = "capture-stream-canvas"


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _write_synthetic_run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "runs" / "gap" / "seed-x" / "rep-0"
    run_dir.mkdir(parents=True, exist_ok=True)

    _write_json(
        run_dir / "requirements.json",
        {
            "requirements_xml": "<requirements/>",
            "requirements": [
                {
                    "id": "R1",
                    "category": "C",
                    "description": "first requirement",
                    "spec_quote": "quote one",
                    "spec_url": "https://example.test/spec#c",
                    "anchors": ["c"],
                    "status": "uncovered",
                    "tests": [],
                },
                {
                    "id": "R2",
                    "category": "C",
                    "description": "second requirement",
                    "spec_quote": "quote two",
                    "spec_url": "https://example.test/spec#c",
                    "anchors": ["c"],
                    "status": "covered",
                    "tests": ["test.html"],
                },
            ],
        },
    )
    _write_json(
        run_dir / "test_suggestions.json",
        {
            "suggestions": [
                {
                    "requirement_id": "R1",
                    "category": "C",
                    "description": "add one test",
                    "spec_quote": "quote one",
                    "spec_url": "https://example.test/spec#c",
                    "anchors": ["c"],
                    "related_tests": ["test.html"],
                    "target_directory": "tests/",
                }
            ]
        },
    )
    _write_json(
        run_dir / "wpt_checkout.json",
        {
            "path": "/cache/manifest.json",
            "created_at": "2026-11-25T00:00:00+00:00",
            "checkout": {"root": "/wpt", "head": PIN, "dirty": False},
        },
    )
    _write_json(
        run_dir / "meta.json",
        {"feature": FEATURE, "canary": CANARY, "wpt_pin": PIN},
    )
    return run_dir


def _load_inputs(run_dir: Path) -> tuple[GapPayload, set[str]]:
    requirements: Any = json.loads(
        (run_dir / "requirements.json").read_text(encoding="utf-8")
    )["requirements"]
    suggestions: Any = json.loads(
        (run_dir / "test_suggestions.json").read_text(encoding="utf-8")
    )["suggestions"]

    rows = [
        RequirementAudit(
            id=str(requirement.get("id") or ""),
            category=requirement.get("category", ""),
            text=requirement.get("description", ""),
            status=str(requirement.get("status") or "").upper(),
            tests=requirement.get("tests", []),
        )
        for requirement in requirements
    ]
    suggestions_by_requirement: dict[str, list[str]] = {}
    for suggestion in suggestions:
        requirement_id = str(suggestion.get("requirement_id") or "")
        key = requirement_id or UNMAPPED_SUGGESTIONS_KEY
        suggestions_by_requirement.setdefault(key, []).append(
            suggestion["description"]
        )

    payload: GapPayload = {
        "rows": rows,
        "suggestions_by_requirement": suggestions_by_requirement,
        "spec_quotes": [
            requirement["spec_quote"]
            for requirement in requirements
            if requirement.get("spec_quote")
        ],
        "spec_quotes_by_requirement": {
            requirement["id"]: requirement["spec_quote"]
            for requirement in requirements
            if requirement.get("id") and requirement.get("spec_quote")
        },
        "spec_urls_by_requirement": {
            str(requirement["id"]): str(requirement.get("spec_url") or "")
            for requirement in requirements
            if requirement.get("id")
        },
    }
    return payload, {
        str(requirement["id"])
        for requirement in requirements
        if requirement.get("id")
    }


def _issues(run_dir: Path) -> list[str]:
    payload, input_ids = _load_inputs(run_dir)
    return mechanical_issues(payload, input_ids)


def test_mechanical_checks_are_the_six_supported_checks() -> None:
    assert MECHANICAL_CHECKS == (
        "errored_run_is_error",
        "wpt_checkout_head_equals_pin_and_clean",
        "every_requirement_has_id_and_status",
        "one_suggestion_per_uncovered",
        "every_requirement_has_spec_url",
        "catalog_matches_checkout",
    )


def test_clean_synthetic_run_has_no_mechanical_issues(tmp_path: Path) -> None:
    assert _issues(_write_synthetic_run_dir(tmp_path)) == []


def test_assert_run_not_errored_accepts_valid_run(tmp_path: Path) -> None:
    assert_run_not_errored(_write_synthetic_run_dir(tmp_path))


def test_assert_run_not_errored_rejects_error_marker(tmp_path: Path) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    _write_json(run_dir / "error.json", {"failed": True, "error": "boom"})

    with pytest.raises(GapHarnessError, match="errored_run_is_error"):
        assert_run_not_errored(run_dir)


@pytest.mark.asyncio
async def test_generate_safe_raises_on_failure(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock
) -> None:
    mock_llm.generate_content.side_effect = RuntimeError("boom")

    with pytest.raises(WorkflowError, match="coverage audit failed: boom"):
        await generate_safe(
            "prompt", "coverage audit", mock_llm, mock_ui, mock_config
        )

    mock_ui.error.assert_called_once()


def test_assert_run_is_pinned_valid_and_invalid(tmp_path: Path) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    assert_run_is_pinned(run_dir, PIN, CANARY)

    checkout_path = run_dir / "wpt_checkout.json"
    checkout: Any = json.loads(checkout_path.read_text(encoding="utf-8"))
    checkout["checkout"]["head"] = "wrong-pin"
    _write_json(checkout_path, checkout)
    with pytest.raises(
        GapHarnessError, match="wpt_checkout_head_equals_pin_and_clean"
    ):
        assert_run_is_pinned(run_dir, PIN, CANARY)

    checkout["checkout"]["head"] = PIN
    checkout["checkout"]["dirty"] = True
    _write_json(checkout_path, checkout)
    with pytest.raises(
        GapHarnessError, match="wpt_checkout_head_equals_pin_and_clean"
    ):
        assert_run_is_pinned(run_dir, PIN, CANARY)

    checkout["checkout"]["dirty"] = False
    _write_json(checkout_path, checkout)
    _write_json(run_dir / "meta.json", {"canary": "wrong-canary"})
    with pytest.raises(GapHarnessError, match="run canary"):
        assert_run_is_pinned(run_dir, PIN, CANARY)

    (run_dir / "meta.json").unlink()
    with pytest.raises(GapHarnessError, match="meta.json missing"):
        assert_run_is_pinned(run_dir, PIN, CANARY)


@pytest.mark.parametrize("blank_id", ["", None])
def test_mechanical_issues_flags_blank_requirement_id(
    tmp_path: Path, blank_id: str | None
) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    requirements_path = run_dir / "requirements.json"
    data: Any = json.loads(requirements_path.read_text(encoding="utf-8"))
    data["requirements"][1]["id"] = blank_id
    _write_json(requirements_path, data)

    assert "requirement 2 has no id" in _issues(run_dir)


def test_mechanical_issues_flags_missing_requirement_status(
    tmp_path: Path,
) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    requirements_path = run_dir / "requirements.json"
    data: Any = json.loads(requirements_path.read_text(encoding="utf-8"))
    data["requirements"][1].pop("status")
    _write_json(requirements_path, data)

    assert "R2 has no status" in _issues(run_dir)


def test_mechanical_issues_flags_duplicate_requirement_id(
    tmp_path: Path,
) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    requirements_path = run_dir / "requirements.json"
    data: Any = json.loads(requirements_path.read_text(encoding="utf-8"))
    data["requirements"][1]["id"] = "R1"
    _write_json(requirements_path, data)

    assert "R1 appears 2 times" in _issues(run_dir)


def test_mechanical_issues_flags_missing_suggestion(tmp_path: Path) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    _write_json(run_dir / "test_suggestions.json", {"suggestions": []})

    assert "no suggestion for R1" in _issues(run_dir)


def test_mechanical_issues_flags_multiple_suggestions(tmp_path: Path) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    suggestions_path = run_dir / "test_suggestions.json"
    data: Any = json.loads(suggestions_path.read_text(encoding="utf-8"))
    data["suggestions"].append(dict(data["suggestions"][0]))
    _write_json(suggestions_path, data)

    assert "R1 has 2 suggestions" in _issues(run_dir)


def test_mechanical_issues_flags_unknown_requirement_suggestion(
    tmp_path: Path,
) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    suggestions_path = run_dir / "test_suggestions.json"
    data: Any = json.loads(suggestions_path.read_text(encoding="utf-8"))
    data["suggestions"].append(
        {"requirement_id": "R9", "description": "stray suggestion"}
    )
    _write_json(suggestions_path, data)

    assert "suggestion for unknown requirement R9" in _issues(run_dir)


def test_mechanical_issues_flags_unmapped_suggestion(tmp_path: Path) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    suggestions_path = run_dir / "test_suggestions.json"
    data: Any = json.loads(suggestions_path.read_text(encoding="utf-8"))
    data["suggestions"].append(
        {"requirement_id": "", "description": "unmapped suggestion"}
    )
    _write_json(suggestions_path, data)

    assert "unmapped test suggestion: unmapped suggestion" in _issues(run_dir)


def test_mechanical_issues_flags_requirement_without_spec_url(
    tmp_path: Path,
) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    requirements_path = run_dir / "requirements.json"
    data: Any = json.loads(requirements_path.read_text(encoding="utf-8"))
    data["requirements"][1]["spec_url"] = None
    _write_json(requirements_path, data)

    assert "R2 has no spec_url" in _issues(run_dir)


def test_mechanical_issues_flags_requirement_without_quote_or_spec_url(
    tmp_path: Path,
) -> None:
    run_dir = _write_synthetic_run_dir(tmp_path)
    requirements_path = run_dir / "requirements.json"
    data: Any = json.loads(requirements_path.read_text(encoding="utf-8"))
    data["requirements"][1].pop("spec_quote")
    data["requirements"][1]["spec_url"] = None
    _write_json(requirements_path, data)

    assert "R2 has no spec_url" in _issues(run_dir)


def test_summary_records_model_and_provider(tmp_path: Path) -> None:
    summary = GapScoreSummary(
        mechanical_failures=0,
        model="test-model",
        provider="test-provider",
    )

    write_score(tmp_path / "score", summary)

    data: Any = json.loads(
        (tmp_path / "score" / "score.json").read_text(encoding="utf-8")
    )
    assert data["model"] == "test-model"
    assert data["provider"] == "test-provider"


def test_summarize_gap_recalls_uses_worst_entry_and_aggregate() -> None:
    from benchmark.gap_scoring import summarize_gap_recalls

    assert summarize_gap_recalls({"a": (1, 2), "b": (2, 2)}) == {
        "worst": 0.5,
        "aggregate": 0.75,
    }


def test_summarize_gap_recalls_without_entries_is_perfect() -> None:
    from benchmark.gap_scoring import summarize_gap_recalls

    assert summarize_gap_recalls({}) == {"worst": 1.0, "aggregate": 1.0}


def test_summarize_repeat_gaps_counts_every_repeat_and_failures() -> None:
    from benchmark.gap_scoring import summarize_repeat_gaps

    counts = summarize_repeat_gaps(
        {"rep-0": {"a", "b"}, "rep-1": {"b", "c"}, "rep-2": None}, 3
    )

    assert counts.per_repeat == (2, 2, None)
    assert counts.every_repeat == 0
    assert counts.total == 3


def test_summarize_repeat_gaps_intersects_all_repeats() -> None:
    from benchmark.gap_scoring import summarize_repeat_gaps

    counts = summarize_repeat_gaps(
        {"rep-0": {"a", "b"}, "rep-1": {"b", "c"}, "rep-2": {"b", "d"}}, 4
    )

    assert counts.per_repeat == (2, 2, 2)
    assert counts.every_repeat == 1
    assert counts.total == 4


def test_check_gap_quality_gates_passes_when_within_thresholds() -> None:
    from benchmark.gap_scoring import (
        GapQualityThresholds,
        check_gap_quality_gates,
    )

    failures = check_gap_quality_gates(
        mechanical_failures=0,
        gap_recalls={"a": (2, 2), "b": (1, 1)},
        thresholds=GapQualityThresholds(
            min_gap_recall=1.0, max_mechanical_issues=0
        ),
    )

    assert failures == []


def test_check_gap_quality_gates_fails_worst_entry_and_aggregate() -> None:
    from benchmark.gap_scoring import (
        GapQualityThresholds,
        check_gap_quality_gates,
    )

    failures = check_gap_quality_gates(
        mechanical_failures=0,
        gap_recalls={"a": (1, 2), "b": (2, 2)},
        thresholds=GapQualityThresholds(min_gap_recall=1.0),
    )

    assert failures == [
        "gap recall for a 0.5 (1/2) < 1.0",
        "aggregate gap recall 0.75 (3/4) < 1.0",
    ]


def test_check_gap_quality_gates_fails_lowest_repeat() -> None:
    from benchmark.gap_scoring import (
        GapQualityThresholds,
        RepeatGapCounts,
        check_gap_quality_gates,
    )

    failures = check_gap_quality_gates(
        mechanical_failures=0,
        gap_recalls={"a": (2, 2)},
        repeat_gaps={
            "a": RepeatGapCounts(per_repeat=(2, 1, 2), every_repeat=1, total=2)
        },
        thresholds=GapQualityThresholds(min_gap_recall=1.0),
    )

    assert failures == ["lowest repeat gap recall for a 0.5 (1/2) < 1.0"]


def test_check_gap_quality_gates_fails_errored_repeat() -> None:
    from benchmark.gap_scoring import (
        GapQualityThresholds,
        RepeatGapCounts,
        check_gap_quality_gates,
    )

    failures = check_gap_quality_gates(
        mechanical_failures=0,
        gap_recalls={"a": (2, 2)},
        repeat_gaps={
            "a": RepeatGapCounts(per_repeat=(2, None), every_repeat=0, total=2)
        },
        thresholds=GapQualityThresholds(min_gap_recall=1.0),
    )

    assert failures == ["lowest repeat gap recall for a 0 (0/2) < 1.0"]


def test_check_gap_quality_gates_reports_mechanical_failures() -> None:
    from benchmark.gap_scoring import (
        GapQualityThresholds,
        check_gap_quality_gates,
    )

    failures = check_gap_quality_gates(
        mechanical_failures=2,
        gap_recalls={"a": (1, 1)},
        thresholds=GapQualityThresholds(
            min_gap_recall=1.0, max_mechanical_issues=0
        ),
    )

    assert failures == ["mechanical failures 2 > 0"]


def test_check_gap_quality_gates_default_only_gates_mechanical_failures() -> (
    None
):
    from benchmark.gap_scoring import (
        GapQualityThresholds,
        check_gap_quality_gates,
    )

    failures = check_gap_quality_gates(
        mechanical_failures=3,
        gap_recalls={"a": (0, 2)},
        thresholds=GapQualityThresholds(),
    )

    assert failures == ["mechanical failures 3 > 0"]
