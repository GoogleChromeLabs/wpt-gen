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

"""Tests for test planning."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from jinja2 import Environment, FileSystemLoader
from pytest_mock import MockerFixture

from wptgen.config import TEMPLATE_DIR, Config
from wptgen.models import (
    FeatureMetadata,
    WorkflowContext,
    WorkflowError,
    WorkflowPhase,
)
from wptgen.phases.planning import (
    parse_test_plan,
    plan_entry_xml,
    plan_matches,
    run_test_planning,
)
from wptgen.web_features_manifest import ResolvedManifest, WPTCheckout


def _suggestion(req_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "requirement_id": req_id,
        "category": "C",
        "description": f"{req_id} behavior",
        "spec_quote": f"{req_id} quote",
        "spec_url": "https://spec/#x",
        "anchors": [],
        "related_tests": [],
        "target_directory": "api",
        **extra,
    }


def test_parse_test_plan_places_every_requirement_once() -> None:
    """Unknown and repeated ids are dropped, left-out ones get their own
    entry, and each fix is reported. Other features an entry checks are
    kept."""
    response = (
        "<test_plan><entry><file>api/a.html</file><covers>R1, R2 R9</covers>"
        "<approach>Check &lt;both&gt;.</approach>"
        '<also_checks feature="float-clear">Clear &amp; floats.</also_checks>'
        "</entry>"
        "<entry><file>api/b.html</file><covers>R2</covers></entry>"
        '<skipped><requirement id="R3">Unobservable.</requirement></skipped>'
        "</test_plan>"
    )

    plan, problems = parse_test_plan(response, ["R1", "R2", "R3", "R4"])

    assert plan == {
        "entries": [
            {
                "file": "api/a.html",
                "covers": ["R1", "R2"],
                "approach": "Check <both>.",
                "also_checks": [
                    {"feature": "float-clear", "reason": "Clear & floats."}
                ],
            },
            {"file": "", "covers": ["R4"], "approach": ""},
        ],
        "skipped": [{"requirement_id": "R3", "reason": "Unobservable."}],
    }
    assert problems == [
        "The plan names an unknown requirement R9.",
        "The plan places R2 more than once.",
        "The plan left out R4; it gets its own test.",
    ]
    assert plan_matches(
        plan, [_suggestion(i) for i in ("R1", "R2", "R3", "R4")]
    )
    assert not plan_matches(plan, [_suggestion("R1")])


def test_parse_test_plan_without_a_plan_fails() -> None:
    with pytest.raises(WorkflowError, match="no <test_plan>"):
        parse_test_plan("No plan here.", ["R1"])


@pytest.mark.asyncio
async def test_run_test_planning_one_suggestion_needs_no_model_call(
    mock_config: Config, mock_ui: MagicMock, mocker: MockerFixture
) -> None:
    generate = mocker.patch("wptgen.phases.planning.generate_safe")
    context = WorkflowContext(test_suggestions=[_suggestion("R1")])

    plan = await run_test_planning(
        context, mock_config, MagicMock(), mock_ui, MagicMock()
    )

    assert plan == {
        "entries": [
            {"file": "", "covers": ["R1"], "approach": "", "extends": False}
        ],
        "skipped": [],
    }
    generate.assert_not_called()


@pytest.mark.asyncio
async def test_run_test_planning(
    mock_config: Config,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """The planner sees the suggestions, the target directory, the tests
    the audit found covering other requirements and the related tests, with
    their features, and runs on the planning phase's model. An entry whose
    file exists extends it."""
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "basic.html").write_text("")
    (tmp_path / "api" / "ctor.html").write_text("")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "data": {"other": ["/api/basic.html"]}})
    )
    mock_config.wpt_path = str(tmp_path)
    mocker.patch(
        "wptgen.phases.planning.confirm_prompts", new_callable=AsyncMock
    )
    generate = mocker.patch(
        "wptgen.phases.planning.generate_safe",
        new_callable=AsyncMock,
        return_value=(
            "<test_plan><entry><file>api/a.html</file><covers>R1</covers>"
            "<approach>A</approach></entry><entry><file>api/basic.html"
            "</file><covers>R2</covers></entry></test_plan>"
        ),
    )
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "D", ["https://spec/#x"]),
        requirements=[
            {
                "id": "R0",
                "description": "R0 behavior",
                "status": "covered",
                "tests": ["api/basic.html", "api/gone.html"],
            }
        ],
        related_test_search={
            "related": [
                {"path": "api/ctor.html", "covers": ["R1"], "reason": "<v>"}
            ]
        },
        test_suggestions=[_suggestion("R1"), _suggestion("R2")],
        web_features_manifest=ResolvedManifest(
            path=str(manifest),
            created_at="2026-12-05T00:00:00+00:00",
            checkout=WPTCheckout(root=str(tmp_path), head="abc", dirty=False),
        ),
    )

    plan = await run_test_planning(
        context,
        mock_config,
        MagicMock(),
        mock_ui,
        Environment(loader=FileSystemLoader(TEMPLATE_DIR)),
    )

    assert plan["entries"] == [
        {
            "file": "api/a.html",
            "covers": ["R1"],
            "approach": "A",
            "extends": False,
        },
        {
            "file": "api/basic.html",
            "covers": ["R2"],
            "approach": "",
            "extends": True,
            "mapped_to": ["other"],
        },
    ]
    prompt = generate.call_args.args[0]
    assert '<directory_listing path="api">\nbasic.html\n' in prompt
    assert (
        '<existing_test path="api/basic.html">\n'
        "    <mapped_to>other</mapped_to>\n"
        "    <covers>R0: R0 behavior</covers>\n"
        "  </existing_test>\n"
        '  <existing_test path="api/ctor.html">\n'
        "    <checks>&lt;v&gt;</checks>\n"
        "  </existing_test>\n</existing_tests>"
    ) in prompt
    assert "<requirement_id>R2</requirement_id>" in prompt
    assert generate.call_args.kwargs[
        "model"
    ] == mock_config.get_model_for_phase(WorkflowPhase.PLANNING)


def test_plan_entry_xml() -> None:
    """A writer gets the file, the approach and each covered suggestion,
    with the audit's hints once for the whole entry."""
    suggestions = {
        "R1": _suggestion("R1", related_tests=["api/x.html"]),
        "R2": _suggestion("R2", related_tests=["api/x.html", "api/y.html"]),
    }
    entry = {
        "file": "api/a.html",
        "covers": ["R1", "R2"],
        "approach": "A",
        "also_checks": [{"feature": "other", "reason": "Why."}],
    }

    xml = plan_entry_xml(entry, suggestions, "feat", ["https://spec/"])

    assert xml.startswith(
        "<test_plan_entry>\n"
        "  <file>api/a.html</file>\n"
        "  <approach>A</approach>\n"
        "  <feature_id>feat</feature_id>\n"
        "  <also_checks>other: Why.</also_checks>\n"
        "  <related_test>api/x.html</related_test>\n"
        "  <related_test>api/y.html</related_test>\n"
        "  <target_directory>api</target_directory>\n"
        "<test_suggestion>\n"
        "  <requirement_id>R1</requirement_id>\n"
    )
    assert xml.count("<test_suggestion>") == 2
    assert xml.count("<related_test>") == 2
    assert xml.endswith("</test_suggestion>\n</test_plan_entry>")
