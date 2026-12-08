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

"""Tests for the audit verdicts and the test suggestions built from them."""

from pathlib import Path

from wptgen.context import squash_spec_text
from wptgen.models import WorkflowContext, WPTContext
from wptgen.phases.suggestions import (
    audit_hints,
    audit_rows,
    build_test_suggestions,
    record_audit_verdicts,
    structured_requirements,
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
    context = WorkflowContext(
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
            "<audit_worksheet>\nExistence\n"
            "R1: go() exists -> [COVERED by idlharness.window.js]\n"
            "R2: go() throws -> [UNCOVERED]\n"
            "R3: stop() ends -> [UNCOVERED]\n"
            "R9: Not a requirement -> [UNCOVERED]\n</audit_worksheet>"
        ),
        wpt_context=WPTContext(
            test_contents={str(root / "api/idlharness.window.js"): ""}
        ),
    )
    context.requirements = structured_requirements(context)
    return context


def test_structured_requirements_locate_their_quotes(tmp_path: Path) -> None:
    """Each requirement keeps the spec URL and anchors its quote falls
    under; a quote whose tail was changed is found by its start."""
    requirements = _context(tmp_path).requirements

    assert [(r["id"], r["spec_url"], r["anchors"]) for r in requirements] == [
        ("R1", "https://spec/#api", ["dom-x-go"]),
        ("R2", "https://spec/#api", ["dom-x-go"]),
        ("R3", None, []),
    ]
    assert requirements[1]["description"] == "go() throws a <TypeError>"


def test_record_audit_verdicts(tmp_path: Path) -> None:
    """Verdicts and cited tests are read from the worksheet once, with
    cited names resolved to audited test paths."""
    context = _context(tmp_path)
    context.requirements.append(
        {"id": "R4", "category": "C", "description": "D", "status": "covered"}
    )

    record_audit_verdicts(context, tmp_path)

    assert [
        (r["id"], r.get("status"), r.get("tests")) for r in context.requirements
    ] == [
        ("R1", "covered", ["api/idlharness.window.js"]),
        ("R2", "uncovered", []),
        ("R3", "uncovered", []),
        ("R4", None, None),
    ]
    assert [
        (row.id, row.category, row.status) for row in audit_rows(context)
    ] == [
        ("R1", "Existence", "COVERED"),
        ("R2", "Error Scenarios", "UNCOVERED"),
        ("R3", "Error Scenarios", "UNCOVERED"),
    ]

    assert context.audit_response is not None
    context.audit_response = context.audit_response.replace(
        "by idlharness", f"by {tmp_path}/api/idlharness"
    )
    record_audit_verdicts(context, tmp_path)
    assert context.requirements[0]["tests"] == ["api/idlharness.window.js"]


def test_build_test_suggestions(tmp_path: Path) -> None:
    """One suggestion per uncovered requirement, with its spec anchors."""
    context = _context(tmp_path)
    record_audit_verdicts(context, tmp_path)

    assert build_test_suggestions(context, tmp_path) == [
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
    context = _context(tmp_path)
    record_audit_verdicts(context, None)
    suggestions = build_test_suggestions(context, None)

    assert [s["related_tests"] for s in suggestions] == [[], []]
    assert [s["target_directory"] for s in suggestions] == [None, None]


def test_audit_hints_prefer_tests_in_the_same_category(tmp_path: Path) -> None:
    """Related tests come from covered requirements, same category first."""
    root = tmp_path / "wpt"
    context = WorkflowContext(
        requirements=[
            {
                "id": "R1",
                "category": "Existence",
                "status": "covered",
                "tests": ["api/idlharness.window.js"],
            },
            {
                "id": "R2",
                "category": "Error Scenarios",
                "status": "covered",
                "tests": ["api/foo/throws.html", "elsewhere.html"],
            },
        ],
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


def test_audit_hints_target_directory_prefers_mapped_tests(
    tmp_path: Path,
) -> None:
    """Related tests not mapped to the feature give the directory only when
    no audited test is mapped."""
    root = tmp_path / "wpt"
    related = [str(root / "b/one.html"), str(root / "b/two.html")]
    wpt_context = WPTContext(
        test_contents={
            str(root / "a/mapped.html"): "",
            **dict.fromkeys(related, ""),
        },
        related_tests=related,
    )
    context = WorkflowContext(wpt_context=wpt_context)

    assert audit_hints(None, context, root) == ([], "a")
    del wpt_context.test_contents[str(root / "a/mapped.html")]
    assert audit_hints(None, context, root) == ([], "b")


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
