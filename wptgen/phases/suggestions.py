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

"""Test suggestions, built from the coverage audit's uncovered requirements.

wpt-gen builds them instead of using the copies the audit writes, so each one
keeps its requirement id, and approval, the generator and benchmarks all read
the same list from test_suggestions.json.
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
from wptgen.phases.report_render import parse_audit_worksheet
from wptgen.utils import extract_xml_tag

# Existing tests passed to each generator agent as examples to start from.
MAX_RELATED_TESTS = 3

# Leading characters of a spec quote that still locate it when the model
# changed its tail.
_QUOTE_PREFIX_LENGTH = 40

_REQUIREMENT_RE = re.compile(r"(?s)<requirement\b[^>]*>.*?</requirement>")
_REQUIREMENT_ID_RE = re.compile(r'\bid="([^"]+)"')


def _requirements(requirements_xml: str) -> dict[str, dict[str, str]]:
    """Category, description and spec quote of each requirement, by id."""
    requirements = {}
    for block in _REQUIREMENT_RE.findall(requirements_xml):
        req_id = _REQUIREMENT_ID_RE.search(block)
        if not req_id:
            continue
        requirements[req_id.group(1)] = {
            field: html.unescape(extract_xml_tag(block, field) or "")
            for field in ("category", "description", "spec_quote")
        }
    return requirements


def _positions(needle: str, text: str) -> list[int]:
    return [match.start() for match in re.finditer(re.escape(needle), text)]


def _locate_quote(
    quote: str, context: WorkflowContext
) -> tuple[str | None, list[str]]:
    """The spec URL a quote comes from, and the anchors it falls under."""
    needle = squash_spec_text(quote)
    if not needle:
        return None, []
    for url, markdown in (context.spec_contents or {}).items():
        text = squash_spec_text(markdown)
        hits = _positions(needle, text) or _positions(
            needle[:_QUOTE_PREFIX_LENGTH], text
        )
        if not hits:
            continue
        spec_anchors = context.spec_anchors.get(url, [])
        positions = [position for position, _ in spec_anchors]
        anchors: list[str] = []
        for hit in hits:
            index = bisect.bisect_right(positions, hit) - 1
            if index >= 0 and spec_anchors[index][1] not in anchors:
                anchors.append(spec_anchors[index][1])
        return url, anchors
    return None, []


def audit_hints(
    category: str | None, context: WorkflowContext, wpt_root: Path
) -> tuple[list[str], str | None]:
    """Picks existing tests and a directory from the audit for a suggestion.

    Args:
      category: The category of the suggestion's requirement.
      context: The workflow context, with the audit and the audited tests.
      wpt_root: The WPT checkout the audited test paths are under.

    Returns:
      Up to MAX_RELATED_TESTS repository paths of tests the audit cited as
      covering other requirements (those in the suggestion's category first,
      most cited first), and the directory that holds most of the audited
      tests, or None if no tests were audited.
    """
    tests = []
    for path in (
        context.wpt_context.test_contents if context.wpt_context else []
    ):
        try:
            tests.append(Path(path).relative_to(wpt_root).as_posix())
        except ValueError:
            tests.append(path.lstrip("/"))
    if not tests:
        return [], None
    directories = Counter(posixpath.dirname(test) for test in tests)
    target_directory = directories.most_common(1)[0][0]

    categories = {
        req_id: requirement["category"]
        for req_id, requirement in _requirements(
            context.requirements_xml or ""
        ).items()
    }

    def resolve(cited: str) -> str | None:
        cited = cited.strip().strip("`").lstrip("/")
        if cited in tests:
            return cited
        matches = [test for test in tests if test.endswith(f"/{cited}")]
        return matches[0] if len(matches) == 1 else None

    same_category: Counter[str] = Counter()
    other: Counter[str] = Counter()
    worksheet = extract_xml_tag(context.audit_response or "", "audit_worksheet")
    for row in parse_audit_worksheet(worksheet or ""):
        if row.status != "COVERED":
            continue
        row_category = categories.get(row.id, row.category)
        counts = (
            same_category if category and row_category == category else other
        )
        for cited in row.tests:
            test = resolve(cited)
            if test:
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
    """One suggestion per uncovered requirement, in worksheet order."""
    worksheet = extract_xml_tag(context.audit_response or "", "audit_worksheet")
    requirements = _requirements(context.requirements_xml or "")
    suggestions = []
    for row in parse_audit_worksheet(worksheet or ""):
        requirement = requirements.get(row.id)
        if row.status != "UNCOVERED" or requirement is None:
            continue
        spec_url, anchors = _locate_quote(requirement["spec_quote"], context)
        related_tests, target_directory = (
            audit_hints(requirement["category"], context, wpt_root)
            if wpt_root
            else ([], None)
        )
        suggestions.append(
            {
                "requirement_id": row.id,
                "category": requirement["category"],
                "description": requirement["description"],
                "spec_quote": requirement["spec_quote"],
                "spec_url": spec_url,
                "anchors": anchors,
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
