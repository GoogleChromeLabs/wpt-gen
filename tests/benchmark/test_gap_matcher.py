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

"""Tests for matching gap suggestions against behavior catalogs."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from benchmark.gap_catalog import Catalog, load_catalog
from benchmark.gap_matcher import (
    SuggestionRecord,
    aggregate_catalog_scores,
    judge_only_ids,
    load_suggestions,
    match_catalog,
    match_suggestion,
    score_catalog,
    write_catalog_matches,
)
from benchmark.gap_scoring import GapHarnessError

_V2_CATALOG = (
    Path(__file__).resolve().parents[2]
    / "benchmarks"
    / "gap"
    / "catalogs"
    / "audiolistener.yaml"
)


def _catalog(
    tmp_path: Path,
    behaviors: list[dict[str, Any]],
    *,
    groups: dict[str, list[str]] | None = None,
) -> Catalog:
    data: dict[str, Any] = {
        "feature": "foo",
        "canary": "guid",
        "wpt_upstream_commit": "abc",
        "spec_urls": ["https://example.test/#foo"],
        "behaviors": behaviors,
    }
    if groups is not None:
        data["anchor_groups"] = groups
    path = tmp_path / "foo.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_catalog(path)


def _behavior(
    behavior_id: str,
    *,
    status: str = "gap",
    anchors: list[str] | None = None,
    terms: dict[str, list[str]] | None = None,
    tests: list[str] | None = None,
) -> dict[str, Any]:
    behavior: dict[str, Any] = {
        "id": behavior_id,
        "behavior": f"{behavior_id} sentence",
        "status": status,
        "anchors": ["a1"] if anchors is None else anchors,
        "terms": {"all": ["alpha"]} if terms is None else terms,
    }
    if tests is not None:
        behavior["tests"] = tests
    return behavior


def _judge(behavior_id: str, status: str = "untestable") -> dict[str, Any]:
    return {
        "id": behavior_id,
        "behavior": f"{behavior_id} sentence",
        "status": status,
        "match": "judge",
    }


def test_anchor_and_terms_both_match(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [_behavior("both", anchors=["a1"], terms={"all": ["alpha"]})],
    )

    result = match_suggestion(
        SuggestionRecord("R1", "Alpha value", ["a1"]), catalog
    )

    assert result.matched == ["both"]
    assert result.anchor_only == []
    assert result.terms_only == []
    assert result.outcome == "matched"


def test_anchor_only(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [_behavior("anchored", anchors=["a1"], terms={"all": ["alpha"]})],
    )

    result = match_suggestion(SuggestionRecord("R1", "beta", ["a1"]), catalog)

    assert result.matched == []
    assert result.anchor_only == ["anchored"]
    assert result.outcome == "anchors_only"


def test_terms_only(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [_behavior("termed", anchors=["a1"], terms={"all": ["alpha"]})],
    )

    result = match_suggestion(SuggestionRecord("R1", "alpha", ["a2"]), catalog)

    assert result.matched == []
    assert result.terms_only == ["termed"]
    assert result.outcome == "terms_only"


def test_neither(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [_behavior("neither", anchors=["a1"], terms={"all": ["alpha"]})],
    )

    result = match_suggestion(SuggestionRecord("R1", "nothing", []), catalog)

    assert result.matched == []
    assert result.anchor_only == []
    assert result.terms_only == []
    assert result.outcome == "neither"


def test_anchor_group_matches_any_expanded_member(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [_behavior("grouped", anchors=["params"], terms={"all": ["alpha"]})],
        groups={"params": ["a1", "a2"]},
    )

    assert catalog.behaviors[0].anchors == ["a1", "a2"]

    result = match_suggestion(SuggestionRecord("R1", "alpha", ["a2"]), catalog)

    assert result.matched == ["grouped"]


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("ALPHA GAMMA", "terms_only"),
        ("alpha beta", "terms_only"),
        ("ALPHA BETA GAMMA", "terms_only"),
        ("alpha", "neither"),
        ("alpha beta delta", "neither"),
    ],
)
def test_terms_are_case_insensitive_and_respect_all_any_none(
    tmp_path: Path, description: str, expected: str
) -> None:
    catalog = _catalog(
        tmp_path,
        [
            _behavior(
                "terms",
                anchors=["a1"],
                terms={
                    "all": ["alpha"],
                    "any": ["beta", "gamma"],
                    "none": ["delta"],
                },
            )
        ],
    )

    result = match_suggestion(SuggestionRecord("R1", description, []), catalog)

    assert result.outcome == expected


def test_judge_only_entries_are_never_auto_matched(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [
            _judge("judge-only"),
            _behavior("normal", anchors=["a1"], terms={"all": ["alpha"]}),
        ],
    )

    assert judge_only_ids(catalog) == ["judge-only"]

    result = match_suggestion(SuggestionRecord("R1", "alpha", ["a1"]), catalog)

    assert result.matched == ["normal"]
    assert "judge-only" not in (
        result.matched + result.anchor_only + result.terms_only
    )


def test_one_suggestion_matches_multiple_behaviors(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [
            _behavior("first", anchors=["a1"], terms={"all": ["alpha"]}),
            _behavior("second", anchors=["a1"], terms={"any": ["alpha"]}),
        ],
    )

    result = match_suggestion(SuggestionRecord("R1", "alpha", ["a1"]), catalog)

    assert result.matched == ["first", "second"]


def test_suggestion_without_anchors_or_with_empty_description(
    tmp_path: Path,
) -> None:
    catalog = _catalog(
        tmp_path,
        [_behavior("both", anchors=["a1"], terms={"all": ["alpha"]})],
    )

    no_anchors = match_suggestion(SuggestionRecord("R1", "alpha", []), catalog)
    empty_description = match_suggestion(
        SuggestionRecord("R2", "", ["a1"]), catalog
    )

    assert no_anchors.outcome == "terms_only"
    assert empty_description.outcome == "anchors_only"


def test_load_suggestions_keeps_description_and_anchors(tmp_path: Path) -> None:
    path = tmp_path / "test_suggestions.json"
    path.write_text(
        json.dumps(
            {
                "audit_response": "<audit_response/>",
                "suggestions": [
                    {
                        "requirement_id": "R1",
                        "description": "alpha",
                        "anchors": ["a1", "a1", "a2"],
                    },
                    {"requirement_id": "R2", "description": "   "},
                ],
            }
        ),
        encoding="utf-8",
    )

    records = load_suggestions(tmp_path)

    assert [record.requirement_id for record in records] == ["R1"]
    assert records[0].description == "alpha"
    assert records[0].anchors == ["a1", "a2"]


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        json.dumps({"audit_response": "<audit_response/>"}),
    ],
)
def test_load_suggestions_rejects_unusable_artifacts(
    tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        (tmp_path / "test_suggestions.json").write_text(
            content, encoding="utf-8"
        )

    with pytest.raises(GapHarnessError, match="regenerate the run"):
        load_suggestions(tmp_path)


def _reference_catalog(tmp_path: Path) -> Catalog:
    behaviors: list[dict[str, Any]] = []
    for index in range(1, 5):
        behaviors.append(
            _behavior(
                f"gap-{index}",
                anchors=[f"ga{index}"],
                terms={"all": [f"gap{index}"]},
            )
        )
    for index in range(1, 7):
        behaviors.append(
            _behavior(
                f"partial-{index}",
                status="partial",
                anchors=[f"pa{index}"],
                terms={"all": [f"partial{index}"]},
                tests=[f"foo/partial{index}.html"],
            )
        )
    for index in range(1, 7):
        behaviors.append(
            _behavior(
                f"covered-{index}",
                status="covered",
                anchors=[f"ca{index}"],
                terms={"all": [f"covered{index}"]},
                tests=[f"foo/covered{index}.html"],
            )
        )
    behaviors.append(_judge("judge-only"))
    return _catalog(tmp_path, behaviors)


def _reference_suggestions() -> list[SuggestionRecord]:
    records: list[SuggestionRecord] = []
    for index in range(1, 5):
        records.append(
            SuggestionRecord(f"G{index}", f"gap{index}", [f"ga{index}"])
        )
    for index in range(1, 6):
        records.append(
            SuggestionRecord(f"P{index}", f"partial{index}", [f"pa{index}"])
        )
    for index in range(20):
        covered = index % 6 + 1
        records.append(
            SuggestionRecord(f"C{index}", f"covered{covered}", [f"ca{covered}"])
        )
    records.append(SuggestionRecord("N1", "nothing", []))
    return records


def test_reference_score_aggregation(tmp_path: Path) -> None:
    catalog = _reference_catalog(tmp_path)
    matches = match_catalog(catalog, _reference_suggestions())

    score = score_catalog(catalog, matches)

    assert (score.gap.matched, score.gap.total) == (4, 4)
    assert score.partial.total == 6
    assert score.partial.matched >= 3
    assert score.covered.suggestions == 20
    assert (score.covered.behaviors_matched, score.covered.behaviors_total) == (
        6,
        6,
    )
    assert score.untestable.total == 1
    assert score.judge_only == ["judge-only"]

    aggregate = aggregate_catalog_scores(catalog, [score, score])

    assert (aggregate.gap.matched, aggregate.gap.total) == (4, 4)
    assert aggregate.partial.matched == score.partial.matched
    assert aggregate.covered.suggestions == 20


@pytest.mark.skipif(
    not _V2_CATALOG.is_file(),
    reason="private audiolistener v2 catalog is not present",
)
def test_v2_catalog_loads_with_six_partial_behaviors() -> None:
    catalog = load_catalog(_V2_CATALOG)

    partial = [b for b in catalog.behaviors if b.status == "partial"]
    gap = [b for b in catalog.behaviors if b.status == "gap"]
    covered = [b for b in catalog.behaviors if b.status == "covered"]
    untestable = [b for b in catalog.behaviors if b.status == "untestable"]

    assert len(catalog.behaviors) == 17
    assert (len(gap), len(partial), len(covered), len(untestable)) == (
        4,
        6,
        6,
        1,
    )
    assert judge_only_ids(catalog) == ["interface-members-exist"]


def test_write_catalog_matches_records_private_detail(tmp_path: Path) -> None:
    catalog = _catalog(
        tmp_path,
        [
            _behavior("both", anchors=["a1"], terms={"all": ["alpha"]}),
            _judge("judge-only"),
        ],
    )
    matches = match_catalog(catalog, [SuggestionRecord("R1", "alpha", ["a1"])])

    path = write_catalog_matches(
        tmp_path / "rep-0", catalog, matches, ["raw problem"]
    )
    data = json.loads(path.read_text(encoding="utf-8"))

    assert data["feature"] == "foo"
    assert data["wpt_upstream_commit"] == "abc"
    assert data["judge_only"] == ["judge-only"]
    assert data["validation_problems"] == ["raw problem"]
    assert data["suggestions"][0]["matched"] == ["both"]
    assert data["suggestions"][0]["anchors"] == ["a1"]
