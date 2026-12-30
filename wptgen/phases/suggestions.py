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
import itertools
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from wptgen.context import squash_spec_text
from wptgen.models import WorkflowContext, WPTContext
from wptgen.phases.report_render import RequirementAudit, parse_audit_worksheet
from wptgen.utils import extract_xml_tag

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
    inside the quote, and the nearest one before it if its first paragraph has
    none."""
    needle = squash_spec_text(quote)
    if not needle:
        return None, []
    opening = squash_spec_text(quote.strip().split("\n\n")[0])
    texts = {
        url: squash_spec_text(markdown)
        for url, markdown in (context.spec_contents or {}).items()
    }
    # A start shared by several sections counts only if none has the whole.
    for found, url in itertools.product(
        (needle, needle[:_QUOTE_PREFIX_LENGTH]), texts
    ):
        hits = _positions(found, texts[url])
        if not hits:
            continue
        spec_anchors = context.spec_anchors.get(url, [])
        positions = [position for position, _ in spec_anchors]
        anchors: list[str] = []
        for hit in hits:
            first = bisect.bisect_left(positions, hit)
            last = bisect.bisect_left(positions, hit + len(found))
            indexes = list(range(first, last))
            if not indexes or positions[first] >= hit + len(opening):
                indexes.insert(0, first - 1)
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


def repository_paths(paths: Iterable[str], wpt_root: Path | None) -> list[str]:
    """The tests, as paths from the WPT root."""
    tests = []
    for path in paths:
        if wpt_root is not None and Path(path).is_relative_to(wpt_root):
            tests.append(Path(path).relative_to(wpt_root).as_posix())
        else:
            tests.append(path.lstrip("/"))
    return tests


def record_audit_verdicts(
    context: WorkflowContext, wpt_root: Path | None
) -> None:
    """Sets each requirement's ``status`` and cited ``tests`` from the audit
    worksheet, the only place wpt-gen reads it."""
    wpt_context = context.wpt_context or WPTContext()
    audited = repository_paths(wpt_context.test_contents, wpt_root)
    related = repository_paths(wpt_context.related_tests, wpt_root)

    def resolve(cited: str) -> str:
        cited = cited.strip().strip("`").lstrip("/")
        # A bare file name, or the absolute path the audit was shown.
        matches = [
            test
            for test in audited
            if test.endswith(f"/{cited}") or cited.endswith(f"/{test}")
        ]
        if len(matches) > 1:
            # A related test can share a mapped test's file name.
            matches = [test for test in matches if test not in related]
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


def build_test_suggestions(context: WorkflowContext) -> list[dict[str, Any]]:
    """One suggestion per uncovered requirement, in requirement order."""
    return [
        {
            "requirement_id": requirement["id"],
            **{
                field: requirement[field]
                for field in (
                    "category",
                    "description",
                    "spec_quote",
                    "spec_url",
                    "anchors",
                )
            },
        }
        for requirement in context.requirements
        if requirement.get("status") == "uncovered"
    ]


def to_suggestion_xml(
    suggestion: dict[str, Any], spec_urls: list[str] | None = None
) -> str:
    """The <test_suggestion> block the planner and a generator agent receive.

    It links to the spec section the requirement's quote is from, or to all
    of `spec_urls` if the quote wasn't found."""
    if spec_urls and suggestion.get("spec_url"):
        spec_urls = [suggestion["spec_url"]]
    tags = [
        ("requirement_id", suggestion["requirement_id"]),
        ("description", suggestion["description"]),
        ("spec_quote", suggestion.get("spec_quote")),
        *[("spec_url", url) for url in spec_urls or []],
    ]
    lines = [
        f"  <{tag}>{escape(value)}</{tag}>" for tag, value in tags if value
    ]
    return "\n".join(["<test_suggestion>", *lines, "</test_suggestion>"])
