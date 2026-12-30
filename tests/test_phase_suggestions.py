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


def test_quote_that_starts_under_an_earlier_anchor() -> None:
    """A quote that runs on from one definition into the next falls under
    both; one whose first paragraph holds a definition, only under that."""
    spec = (
        "A target is the document.\n\nFor workers, it is the worker."
        "\n\nEach has a map of callbacks."
    )
    quotes = [spec[spec.index("For") :], "Each has a map of callbacks."]
    context = WorkflowContext(
        spec_contents={"s": spec},
        spec_anchors={
            "s": [
                (len(squash_spec_text(spec[: spec.index(word)])), word)
                for word in ("target", "map")
            ]
        },
        requirements_xml="".join(
            f'<requirement id="R{n}"><description>D</description>'
            f"<spec_quote>{quote}</spec_quote></requirement>"
            for n, quote in enumerate(quotes)
        ),
    )

    assert [r["anchors"] for r in structured_requirements(context)] == [
        ["target", "map"],
        ["map"],
    ]


def test_exact_quote_wins_over_a_shared_start() -> None:
    """A section that only shares a quote's start isn't its source."""
    start = "This method performs the following steps when it is called: "
    context = WorkflowContext(
        spec_contents={"s#a": start + "do A.", "s#b": start + "do B."},
        requirements_xml='<requirement id="R1"><description>D</description>'
        f"<spec_quote>{start}do B.</spec_quote></requirement>",
    )

    assert structured_requirements(context)[0]["spec_url"] == "s#b"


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


def test_record_audit_verdicts_prefers_mapped_tests(tmp_path: Path) -> None:
    """A cited name that a related test shares is the mapped test."""
    context = _context(tmp_path)
    assert context.wpt_context is not None
    related = str(tmp_path / "other" / "idlharness.window.js")
    context.wpt_context.test_contents[related] = ""
    context.wpt_context.related_tests = [related]

    record_audit_verdicts(context, tmp_path)

    assert context.requirements[0]["tests"] == ["api/idlharness.window.js"]


def test_build_test_suggestions(tmp_path: Path) -> None:
    """One suggestion per uncovered requirement, with its spec anchors."""
    context = _context(tmp_path)
    record_audit_verdicts(context, tmp_path)

    assert build_test_suggestions(context) == [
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
        },
        {
            "requirement_id": "R3",
            "category": "Error Scenarios",
            "description": "stop() ends",
            "spec_quote": "Not in the spec at all.",
            "spec_url": None,
            "anchors": [],
        },
    ]


def test_to_suggestion_xml() -> None:
    """The block has escaped text and no empty spec quote, and links to the
    quote's section, or to every spec if the quote wasn't found."""
    suggestion = {
        "requirement_id": "R2",
        "description": "go() throws a <TypeError>",
        "spec_quote": "",
    }

    assert to_suggestion_xml(suggestion) == (
        "<test_suggestion>\n"
        "  <requirement_id>R2</requirement_id>\n"
        "  <description>go() throws a &lt;TypeError&gt;</description>\n"
        "</test_suggestion>"
    )
    urls = ["https://spec/#a", "https://spec/#b"]
    assert to_suggestion_xml(suggestion, urls).count("<spec_url>") == 2
    suggestion["spec_url"] = urls[1]
    assert "\n  <spec_url>https://spec/#b</spec_url>\n</" in to_suggestion_xml(
        suggestion, urls
    )
