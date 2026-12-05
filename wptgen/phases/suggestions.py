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

"""Requirements with their audit verdicts, and the test suggestions built
from them.

The coverage audit writes its verdicts as worksheet text. wpt-gen parses that
once, into each requirement's ``status`` and ``tests``, and builds one
suggestion per uncovered requirement from them, instead of using the copies the
audit writes. Everything after the audit reads these structures, saved in
requirements.json and test_suggestions.json.
"""

import bisect
import html
import posixpath
import re
from collections import Counter
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from wptgen.context import squash_spec_text
from wptgen.models import WorkflowContext
from wptgen.phases.report_render import RequirementAudit, parse_audit_worksheet
from wptgen.utils import extract_xml_tag

# Existing tests passed to each generator agent as examples to start from.
MAX_RELATED_TESTS = 3

# Leading characters of a spec quote that still locate it when the model
# changed its tail.
_QUOTE_PREFIX_LENGTH = 40

_REQUIREMENT_RE = re.compile(r"(?s)<requirement\b[^>]*>.*?</requirement>")
_REQUIREMENT_ID_RE = re.compile(r'\bid="([^"]+)"')


def _positions(needle: str, text: str) -> list[int]:
    return [match.start() for match in re.finditer(re.escape(needle), text)]


def _locate_quote(
    quote: str, context: WorkflowContext
) -> tuple[str | None, list[str]]:
    """The spec URL a quote comes from, and the anchors it falls under: those
    inside the quote, or else the nearest one before it."""
    needle = squash_spec_text(quote)
    if not needle:
        return None, []
    for url, markdown in (context.spec_contents or {}).items():
        text = squash_spec_text(markdown)
        found = needle
        hits = _positions(found, text)
        if not hits:
            found = needle[:_QUOTE_PREFIX_LENGTH]
            hits = _positions(found, text)
        if not hits:
            continue
        spec_anchors = context.spec_anchors.get(url, [])
        positions = [position for position, _ in spec_anchors]
        anchors: list[str] = []
        for hit in hits:
            # Anchors inside the quote, or else the nearest one before it.
            first = bisect.bisect_left(positions, hit)
            last = bisect.bisect_left(positions, hit + len(found))
            indexes = list(range(first, last)) or [
                bisect.bisect_right(positions, hit) - 1
            ]
            for index in indexes:
                if index >= 0 and spec_anchors[index][1] not in anchors:
                    anchors.append(spec_anchors[index][1])
        return url, anchors
    return None, []


def structured_requirements(context: WorkflowContext) -> list[dict[str, Any]]:
    """The extracted requirements, each with the spec URL and anchors its
    quote was found under."""
    requirements = []
    for block in _REQUIREMENT_RE.findall(context.requirements_xml or ""):
        req_id = _REQUIREMENT_ID_RE.search(block)
        if not req_id:
            continue
        fields = {
            field: html.unescape(extract_xml_tag(block, field) or "")
            for field in ("category", "description", "spec_quote")
        }
        spec_url, anchors = _locate_quote(fields["spec_quote"], context)
        requirements.append(
            {
                "id": req_id.group(1),
                **fields,
                "spec_url": spec_url,
                "anchors": anchors,
            }
        )
    return requirements


def _repository_paths(paths: list[str], wpt_root: Path | None) -> list[str]:
    tests = []
    for path in paths:
        if wpt_root is not None and Path(path).is_relative_to(wpt_root):
            tests.append(Path(path).relative_to(wpt_root).as_posix())
        else:
            tests.append(path.lstrip("/"))
    return tests


def _audited_tests(
    context: WorkflowContext, wpt_root: Path | None
) -> list[str]:
    """The audited tests, as paths from the WPT root."""
    return _repository_paths(
        list(context.wpt_context.test_contents) if context.wpt_context else [],
        wpt_root,
    )


def record_audit_verdicts(
    context: WorkflowContext, wpt_root: Path | None
) -> None:
    """Sets each requirement's ``status`` and cited ``tests`` from the audit
    worksheet, the only place wpt-gen reads it."""
    audited = _audited_tests(context, wpt_root)

    def resolve(cited: str) -> str:
        cited = cited.strip().strip("`").lstrip("/")
        # A bare file name, or the absolute path the audit was shown.
        matches = [
            test
            for test in audited
            if test.endswith(f"/{cited}") or cited.endswith(f"/{test}")
        ]
        if cited in audited or len(matches) != 1:
            return cited
        return matches[0]

    worksheet = extract_xml_tag(context.audit_response or "", "audit_worksheet")
    rows = {row.id: row for row in parse_audit_worksheet(worksheet or "")}
    for requirement in context.requirements:
        row = rows.get(requirement["id"])
        if row is None:
            requirement.pop("status", None)
            requirement.pop("tests", None)
            continue
        requirement["status"] = row.status.lower()
        requirement["tests"] = [resolve(test) for test in row.tests]


def audit_rows(context: WorkflowContext) -> list[RequirementAudit]:
    """The audit's verdicts, for display."""
    return [
        RequirementAudit(
            id=requirement["id"],
            category=requirement["category"],
            text=requirement["description"],
            status=requirement["status"].upper(),
            tests=requirement.get("tests", []),
        )
        for requirement in context.requirements
        if requirement.get("status")
    ]


def audit_hints(
    category: str | None, context: WorkflowContext, wpt_root: Path
) -> tuple[list[str], str | None]:
    """Picks existing tests and a directory from the audit for a suggestion.

    Args:
      category: The category of the suggestion's requirement.
      context: The workflow context, with the audit verdicts and the audited
        tests.
      wpt_root: The WPT checkout the audited test paths are under.

    Returns:
      Up to MAX_RELATED_TESTS repository paths of tests the audit cited as
      covering other requirements (those in the suggestion's category first,
      most cited first), and the directory that holds most of the audited
      tests mapped to the feature, or of the related tests if none are
      mapped. The directory is None if no tests were audited.
    """
    tests = _audited_tests(context, wpt_root)
    if not tests:
        return [], None
    assert context.wpt_context is not None
    unmapped = _repository_paths(context.wpt_context.related_tests, wpt_root)
    mapped = [test for test in tests if test not in unmapped]
    directories = Counter(posixpath.dirname(test) for test in mapped or tests)
    target_directory = directories.most_common(1)[0][0]

    same_category: Counter[str] = Counter()
    other: Counter[str] = Counter()
    for requirement in context.requirements:
        if requirement.get("status") != "covered":
            continue
        counts = (
            same_category
            if category and requirement["category"] == category
            else other
        )
        for test in requirement.get("tests", []):
            if test in tests:
                counts[test] += 1

    related: list[str] = []
    for counts in (same_category, other):
        for test, _ in counts.most_common():
            if test not in related and len(related) < MAX_RELATED_TESTS:
                related.append(test)
    return related, target_directory


def build_test_suggestions(
    context: WorkflowContext, wpt_root: Path | None
) -> list[dict[str, Any]]:
    """One suggestion per uncovered requirement, in requirement order."""
    suggestions = []
    for requirement in context.requirements:
        if requirement.get("status") != "uncovered":
            continue
        related_tests, target_directory = (
            audit_hints(requirement["category"], context, wpt_root)
            if wpt_root
            else ([], None)
        )
        suggestions.append(
            {
                "requirement_id": requirement["id"],
                "category": requirement["category"],
                "description": requirement["description"],
                "spec_quote": requirement["spec_quote"],
                "spec_url": requirement["spec_url"],
                "anchors": requirement["anchors"],
                "related_tests": related_tests,
                "target_directory": target_directory,
            }
        )
    return suggestions


def to_suggestion_xml(
    suggestion: dict[str, Any], feature_id: str | None, spec_urls: list[str]
) -> str:
    """The <test_suggestion> block a generator agent receives."""
    spec_url = suggestion.get("spec_url")
    tags = [
        ("requirement_id", suggestion["requirement_id"]),
        ("description", suggestion["description"]),
        ("spec_quote", suggestion.get("spec_quote")),
        *[("spec_url", url) for url in ([spec_url] if spec_url else spec_urls)],
        ("feature_id", feature_id),
        *[
            ("related_test", test)
            for test in suggestion.get("related_tests", [])
        ],
        ("target_directory", suggestion.get("target_directory")),
    ]
    lines = [
        f"  <{tag}>{escape(value)}</{tag}>" for tag, value in tags if value
    ]
    return "\n".join(["<test_suggestion>", *lines, "</test_suggestion>"])
