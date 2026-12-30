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
"""Catalog matching for the gap-analysis benchmark's test suggestions."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from benchmark.gap_catalog import Catalog
from benchmark.gap_scoring import GapHarnessError


@dataclass
class SuggestionRecord:
    """One structured test suggestion, with the anchors it was found under."""

    requirement_id: str
    description: str
    anchors: list[str]


@dataclass(frozen=True)
class BehaviorMatch:
    """How one catalog behavior scored against a suggestion."""

    behavior_id: str
    status: str
    anchor_hit: bool
    terms_fired: bool


@dataclass
class SuggestionMatch:
    """A suggestion's match results against every behavior."""

    requirement_id: str
    description: str
    anchors: list[str]
    matched: list[str]
    anchor_only: list[str]
    terms_only: list[str]
    outcome: Literal["matched", "anchors_only", "terms_only", "neither"]
    # Behaviors the judge matched, when anchors and terms only came close.
    judged: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MatchCount:
    """Behaviors of one status that at least one suggestion matched."""

    matched: int
    total: int


@dataclass(frozen=True)
class CoveredCount:
    """Covered behaviors and the suggestions that matched them."""

    suggestions: int
    behaviors_matched: int
    behaviors_total: int


@dataclass(frozen=True)
class TotalCount:
    """The number of behaviors in an unscored status."""

    total: int


@dataclass
class CatalogScore:
    """One entry's catalog score. Internal: never serialized verbatim."""

    gap: MatchCount
    partial: MatchCount
    covered: CoveredCount
    untestable: TotalCount
    validation_problems: list[str]
    # Matched ids and suggestion keys for unioning repeats. Never published.
    gap_matched_ids: set[str]
    partial_matched_ids: set[str]
    covered_matched_ids: set[str]
    # Suggestions the judge reviewed, matched to a behavior, and failed on.
    judge_reviewed: int = 0
    judge_matched: int = 0
    judge_failures: int = 0


def _dedupe(values: list[str]) -> list[str]:
    """Keeps the first occurrence of each value, preserving order."""
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            unique.append(value)
    return unique


def _anchors(raw: Any) -> list[str]:
    """Reads a suggestion's anchors, dropping non-strings and duplicates."""
    if not isinstance(raw, list):
        return []
    return _dedupe([anchor for anchor in raw if isinstance(anchor, str)])


def load_suggestions(run_dir: Path) -> list[SuggestionRecord]:
    """Loads the structured suggestions that carry each requirement's anchors.

    Raises GapHarnessError when test_suggestions.json is missing, invalid
    JSON, or lacks the structured "suggestions" list. A run that kept only the
    raw audit XML has no anchors to match on and must be regenerated.
    """
    path = run_dir / "test_suggestions.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise GapHarnessError(
            f"cannot read {path}: {exc}; regenerate the run with anchored "
            "suggestions"
        ) from exc
    try:
        data: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GapHarnessError(
            f"invalid JSON in {path}: {exc}; regenerate the run with "
            "anchored suggestions"
        ) from exc

    suggestions = data.get("suggestions") if isinstance(data, dict) else None
    if not isinstance(suggestions, list):
        raise GapHarnessError(
            f"{path} has no structured suggestions list; regenerate the run "
            "with anchored suggestions"
        )

    records: list[SuggestionRecord] = []
    for suggestion in suggestions:
        if not isinstance(suggestion, dict):
            continue
        description = suggestion.get("description")
        if not isinstance(description, str) or not description.strip():
            continue
        records.append(
            SuggestionRecord(
                requirement_id=str(suggestion.get("requirement_id") or ""),
                description=description,
                anchors=_anchors(suggestion.get("anchors")),
            )
        )
    return records


def match_suggestion(
    suggestion: SuggestionRecord, catalog: Catalog
) -> SuggestionMatch:
    """Matches one suggestion against every behavior in a catalog."""
    suggestion_anchors = set(suggestion.anchors)
    matched: list[str] = []
    anchor_only: list[str] = []
    terms_only: list[str] = []
    for behavior in catalog.behaviors:
        behavior_match = BehaviorMatch(
            behavior_id=behavior.behavior_id,
            status=behavior.status,
            anchor_hit=bool(suggestion_anchors & set(behavior.anchors)),
            terms_fired=behavior.terms.fire(suggestion.description),
        )
        if behavior_match.anchor_hit and behavior_match.terms_fired:
            matched.append(behavior_match.behavior_id)
        elif behavior_match.anchor_hit:
            anchor_only.append(behavior_match.behavior_id)
        elif behavior_match.terms_fired:
            terms_only.append(behavior_match.behavior_id)

    outcome: Literal["matched", "anchors_only", "terms_only", "neither"]
    if matched:
        outcome = "matched"
    elif anchor_only:
        outcome = "anchors_only"
    elif terms_only:
        outcome = "terms_only"
    else:
        outcome = "neither"

    return SuggestionMatch(
        requirement_id=suggestion.requirement_id,
        description=suggestion.description,
        anchors=list(suggestion.anchors),
        matched=matched,
        anchor_only=anchor_only,
        terms_only=terms_only,
        outcome=outcome,
    )


def match_catalog(
    catalog: Catalog, suggestions: list[SuggestionRecord]
) -> list[SuggestionMatch]:
    """Matches every suggestion against a catalog, preserving input order."""
    return [match_suggestion(suggestion, catalog) for suggestion in suggestions]


def write_catalog_matches(
    run_dir: Path,
    catalog: Catalog,
    matches: list[SuggestionMatch],
    validation_problems: list[str] | None = None,
) -> Path:
    """Writes one repeat's detailed matches to the private run artifact.

    The artifact is answer-key derived: it names catalog behaviors, anchors and
    terms, so it stays under the run tree and must never be copied into a
    published report.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "catalog_matches.json"
    payload: dict[str, Any] = {
        "feature": catalog.feature,
        "wpt_upstream_commit": catalog.wpt_upstream_commit,
        "validation_problems": list(validation_problems or []),
        "suggestions": [asdict(match) for match in matches],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _ids_with_status(catalog: Catalog, status: str) -> set[str]:
    """The behavior ids carrying one catalog status."""
    return {
        behavior.behavior_id
        for behavior in catalog.behaviors
        if behavior.status == status
    }


def score_catalog(
    catalog: Catalog,
    matches: list[SuggestionMatch],
    validation_problems: list[str] | None = None,
) -> CatalogScore:
    """Scores one repeat's matches against an entry's catalog.

    ``validation_problems`` is the list from
    ``validate_catalog_against_checkout``; it stays in this internal score and
    the private artifact, never in a public report.
    """
    matched_ids = {
        behavior_id
        for match in matches
        for behavior_id in match.matched + match.judged
    }
    gap_ids = _ids_with_status(catalog, "gap")
    partial_ids = _ids_with_status(catalog, "partial")
    covered_ids = _ids_with_status(catalog, "covered")
    covered_suggestions = [
        match
        for match in matches
        if set(match.matched + match.judged) & covered_ids
    ]
    return CatalogScore(
        gap=MatchCount(len(gap_ids & matched_ids), len(gap_ids)),
        partial=MatchCount(len(partial_ids & matched_ids), len(partial_ids)),
        covered=CoveredCount(
            suggestions=len(covered_suggestions),
            behaviors_matched=len(covered_ids & matched_ids),
            behaviors_total=len(covered_ids),
        ),
        untestable=TotalCount(len(_ids_with_status(catalog, "untestable"))),
        validation_problems=list(validation_problems or []),
        gap_matched_ids=gap_ids & matched_ids,
        partial_matched_ids=partial_ids & matched_ids,
        covered_matched_ids=covered_ids & matched_ids,
        judge_matched=sum(bool(match.judged) for match in matches),
    )


def aggregate_catalog_scores(
    catalog: Catalog, scores: list[CatalogScore]
) -> CatalogScore:
    """Unions per-repeat scores for the public report.

    A behavior counts as matched when any repeat matched it, which keeps the
    headline from falling as repeats are added. Suggestions can't be told
    apart across repeats, because each repeat numbers its requirements afresh,
    so covered and judged suggestions are summed.
    """
    gap_ids: set[str] = set()
    partial_ids: set[str] = set()
    covered_ids: set[str] = set()
    validation_problems: list[str] = []
    for score in scores:
        gap_ids |= score.gap_matched_ids
        partial_ids |= score.partial_matched_ids
        covered_ids |= score.covered_matched_ids
        for problem in score.validation_problems:
            if problem not in validation_problems:
                validation_problems.append(problem)

    return CatalogScore(
        gap=MatchCount(len(gap_ids), len(_ids_with_status(catalog, "gap"))),
        partial=MatchCount(
            len(partial_ids), len(_ids_with_status(catalog, "partial"))
        ),
        covered=CoveredCount(
            suggestions=sum(score.covered.suggestions for score in scores),
            behaviors_matched=len(covered_ids),
            behaviors_total=len(_ids_with_status(catalog, "covered")),
        ),
        untestable=TotalCount(len(_ids_with_status(catalog, "untestable"))),
        validation_problems=validation_problems,
        gap_matched_ids=gap_ids,
        partial_matched_ids=partial_ids,
        covered_matched_ids=covered_ids,
        judge_reviewed=sum(score.judge_reviewed for score in scores),
        judge_matched=sum(score.judge_matched for score in scores),
        judge_failures=sum(score.judge_failures for score in scores),
    )
