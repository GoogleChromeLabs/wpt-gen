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

"""Tests for the test suggestions built from the coverage audit."""

from pathlib import Path

from wptgen.context import squash_spec_text
from wptgen.models import WorkflowContext, WPTContext
from wptgen.phases.suggestions import (
    audit_hints,
    build_test_suggestions,
    to_suggestion_xml,
)

SPEC = (
    "## The API\n\n"
    "The `go()` method starts. If it is called again while it is still "
    "running, [throw](#throw) a `TypeError`.\n\n"
    "The `stop()` method ends."
)


def _anchors(markdown: str) -> list[tuple[int, str]]:
    text = squash_spec_text(markdown)
    return [
        (text.index("theapi"), "api"),
        (text.index("gomethod"), "dom-x-go"),
        (text.index("stopmethod"), "dom-x-stop"),
    ]


def _context(root: Path) -> WorkflowContext:
    return WorkflowContext(
        feature_id="feat",
        spec_contents={"https://spec/#api": SPEC},
        spec_anchors={"https://spec/#api": _anchors(SPEC)},
        requirements_xml=(
            '<requirement id="R1"><category>Existence</category>'
            "<description>go() exists</description>"
            "<spec_quote>The `go()` method starts.</spec_quote></requirement>"
            '<requirement id="R2"><category>Error Scenarios</category>'
            "<description>go() throws a &lt;TypeError&gt;</description>"
            "<spec_quote>If it is called again while it is still running, "
            "throw a TypeError, as the spec says</spec_quote></requirement>"
            '<requirement id="R3"><category>Error Scenarios</category>'
            "<description>stop() ends</description>"
            "<spec_quote>Not in the spec at all.</spec_quote></requirement>"
        ),
        audit_response=(
            "<audit_worksheet>\n"
            "R1: go() exists -> [COVERED by api/idlharness.window.js]\n"
            "R2: go() throws -> [UNCOVERED]\n"
            "R3: stop() ends -> [UNCOVERED]\n"
            "R9: Not a requirement -> [UNCOVERED]\n</audit_worksheet>"
        ),
        wpt_context=WPTContext(
            test_contents={str(root / "api/idlharness.window.js"): ""}
        ),
    )


def test_build_test_suggestions(tmp_path: Path) -> None:
    """One suggestion per uncovered requirement, with its spec anchors."""
    suggestions = build_test_suggestions(_context(tmp_path), tmp_path)

    assert suggestions == [
        {
            "requirement_id": "R2",
            "category": "Error Scenarios",
            "description": "go() throws a <TypeError>",
            "spec_quote": (
                "If it is called again while it is still running, "
                "throw a TypeError, as the spec says"
            ),
            "spec_url": "https://spec/#api",
            "anchors": ["dom-x-go"],
            "related_tests": ["api/idlharness.window.js"],
            "target_directory": "api",
        },
        {
            "requirement_id": "R3",
            "category": "Error Scenarios",
            "description": "stop() ends",
            "spec_quote": "Not in the spec at all.",
            "spec_url": None,
            "anchors": [],
            "related_tests": ["api/idlharness.window.js"],
            "target_directory": "api",
        },
    ]


def test_build_test_suggestions_without_a_checkout(tmp_path: Path) -> None:
    suggestions = build_test_suggestions(_context(tmp_path), None)

    assert [s["related_tests"] for s in suggestions] == [[], []]
    assert [s["target_directory"] for s in suggestions] == [None, None]


def test_audit_hints_prefer_tests_in_the_same_category(tmp_path: Path) -> None:
    """Related tests come from covered requirements, same category first."""
    root = tmp_path / "wpt"
    context = WorkflowContext(
        requirements_xml=(
            '<requirement id="R1"><category>Existence</category>'
            "<description>A</description></requirement>"
            '<requirement id="R2"><category>Error Scenarios</category>'
            "<description>B</description></requirement>"
        ),
        audit_response=(
            "<audit_worksheet>\n"
            "R1: A -> [COVERED by idlharness.window.js]\n"
            "R2: B -> [COVERED by foo/throws.html]\n</audit_worksheet>"
        ),
        wpt_context=WPTContext(
            test_contents={
                str(root / "api/idlharness.window.js"): "",
                str(root / "api/foo/throws.html"): "",
                str(root / "api/basic.html"): "",
            }
        ),
    )

    assert audit_hints("Error Scenarios", context, root) == (
        ["api/foo/throws.html", "api/idlharness.window.js"],
        "api",
    )
    assert audit_hints("Error Scenarios", WorkflowContext(), root) == (
        [],
        None,
    )


def test_to_suggestion_xml() -> None:
    """The generator's block carries the requirement id, escaped text and
    the audit's hints."""
    suggestion = {
        "requirement_id": "R2",
        "description": "go() throws a <TypeError>",
        "spec_quote": "",
        "spec_url": None,
        "related_tests": ["api/a.html"],
        "target_directory": "api",
    }

    assert to_suggestion_xml(suggestion, "feat", ["https://spec/"]) == (
        "<test_suggestion>\n"
        "  <requirement_id>R2</requirement_id>\n"
        "  <description>go() throws a &lt;TypeError&gt;</description>\n"
        "  <spec_url>https://spec/</spec_url>\n"
        "  <feature_id>feat</feature_id>\n"
        "  <related_test>api/a.html</related_test>\n"
        "  <target_directory>api</target_directory>\n"
        "</test_suggestion>"
    )
