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

"""Tests for the generation phase."""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_mock import MockerFixture

from wptgen.config import Config
from wptgen.models import FeatureMetadata, WorkflowContext
from wptgen.phases.generation import (
    _generate_adk_loop,
    run_single_test_generation,
    run_test_generation,
)
from wptgen.web_features_manifest import ResolvedManifest, WPTCheckout

pytest.importorskip("google.adk")


REQUIREMENTS: list[dict[str, Any]] = [
    {
        "id": "R1",
        "category": "C",
        "description": "Throws",
        "status": "uncovered",
    },
    {
        "id": "R2",
        "category": "C",
        "description": "Exists",
        "status": "covered",
        "tests": ["a.html"],
    },
]
SUGGESTION: dict[str, Any] = {
    "requirement_id": "R1",
    "category": "Error Scenarios",
    "description": "go() throws a TypeError",
    "spec_quote": "throw a TypeError",
    "spec_url": "http://spec#go",
    "anchors": ["dom-go"],
}


def _plan(**entry: Any) -> dict[str, Any]:
    """A plan with one entry, for SUGGESTION's requirement."""
    return {
        "target_directory": "api",
        "entries": [
            {
                "file": "api/a.html",
                "covers": ["R1"],
                "approach": "Add a subtest.",
                "also_checks": [],
                "related_tests": [],
                **entry,
            }
        ],
        "skipped": [],
    }


@pytest.mark.asyncio
async def test_run_test_generation_satisfied(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock
) -> None:
    """No uncovered requirements means nothing to generate."""
    context = WorkflowContext(
        feature_id="feat",
        audit_response="audit",
        requirements=[dict(r, status="covered") for r in REQUIREMENTS],
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
    )
    jinja_env = MagicMock()

    res = await run_test_generation(
        context, mock_config, mock_llm, mock_ui, jinja_env
    )

    assert not res
    mock_ui.success.assert_called_once_with(
        "All identified test requirements have been satisfied."
    )
    mock_ui.info.assert_called_once()


@pytest.mark.asyncio
async def test_run_test_generation_no_suggestions(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock
) -> None:
    """Requirements without audit verdicts are reported, not treated as
    satisfied."""
    context = WorkflowContext(
        feature_id="feat",
        audit_response="no worksheet here",
        requirements=[{"id": "R1", "category": "C", "description": "D"}],
        test_suggestions=[SUGGESTION],
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
    )
    jinja_env = MagicMock()

    res = await run_test_generation(
        context, mock_config, mock_llm, mock_ui, jinja_env
    )

    assert not res
    mock_ui.warning.assert_called_once_with(
        "No audit verdicts found for the requirements."
    )


@pytest.mark.asyncio
async def test_run_test_generation_none_selected(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock
) -> None:
    """Test test generation when user rejects all suggestions."""
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        audit_response="audit",
        requirements=REQUIREMENTS,
        test_suggestions=[SUGGESTION],
        web_features_manifest=_manifest(Path(__file__)),
        test_plan=_plan(),
    )
    jinja_env = MagicMock()

    mock_ui.confirm.return_value = False

    res = await run_test_generation(
        context, mock_config, mock_llm, mock_ui, jinja_env
    )

    assert not res
    mock_ui.warning.assert_any_call("No tests selected. Exiting.")


@pytest.mark.asyncio
async def test_run_test_generation_adk(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    mocker: MockerFixture,
) -> None:
    """Each planned file is approved once, and reaches the generator with all
    its suggestions as XML built by wpt-gen, not the audit's own copies."""
    second = dict(SUGGESTION, requirement_id="R3", description="Also throws")
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "D", ["url"]),
        audit_response="<test_suggestions><test_suggestion><description>Copy"
        "</description></test_suggestion></test_suggestions>",
        requirements=REQUIREMENTS,
        test_suggestions=[SUGGESTION, second],
        web_features_manifest=_manifest(Path(__file__)),
        test_plan=_plan(
            covers=["R1", "R3"],
            also_checks=[{"feature": "other", "reason": "Why."}],
        ),
    )
    mock_ui.confirm.return_value = True

    mock_adk = mocker.patch("wptgen.phases.generation._generate_adk_loop")
    mock_adk.return_value = []

    jinja_env = MagicMock()

    results = await run_test_generation(
        context, mock_config, mock_llm, mock_ui, jinja_env
    )

    assert not results
    mock_ui.confirm.assert_called_once()
    shown = mock_ui.report_test_suggestion.call_args.args[2]
    assert "⚠ This test also checks a rule of other: Why." in shown
    approved = mock_adk.call_args.args[0]
    assert len(approved) == 1
    assert "<file>api/a.html</file>" in approved[0]
    assert approved[0].count("<test_suggestion>") == 2
    assert "go() throws a TypeError" in approved[0]
    assert "<spec_quote>throw a TypeError</spec_quote>" in approved[0]
    assert "Copy" not in approved[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "yes_tests", "expected"),
    [
        ("new", False, "<approach>Add a subtest. Write a new test file"),
        ("extend", False, "<extends>true</extends>"),
        ("skip", False, None),
        ("extend", True, "<approach>Add a subtest. Write a new test file"),
    ],
)
async def test_run_test_generation_extending_a_test_of_another_feature(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    mocker: MockerFixture,
    choice: str,
    yes_tests: bool,
    expected: str | None,
) -> None:
    """Extending a test mapped to another feature is offered as a new file,
    which --yes-tests picks."""
    mock_config.yes_tests = yes_tests
    mock_ui.prompt.return_value = choice
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "D", ["url"]),
        audit_response="audit",
        requirements=REQUIREMENTS,
        test_suggestions=[SUGGESTION],
        web_features_manifest=_manifest(Path(__file__)),
        test_plan=_plan(),
    )
    mocker.patch(
        "wptgen.phases.generation.with_existing_files",
        return_value=[
            {
                **context.test_plan["entries"][0],
                "extends": True,
                "mapped_to": ["other"],
            }
        ],
    )
    mock_adk = mocker.patch(
        "wptgen.phases.generation._generate_adk_loop", return_value=[]
    )

    await run_test_generation(
        context, mock_config, mock_llm, mock_ui, MagicMock()
    )

    shown = mock_ui.report_test_suggestion.call_args.args[2]
    assert "This test is mapped to other." in shown
    mock_ui.confirm.assert_not_called()
    if expected is None:
        mock_adk.assert_not_called()
    else:
        [approved] = mock_adk.call_args.args[0]
        assert expected in approved
        assert ("<file>" in approved) == ("<extends>" in approved)


@pytest.mark.asyncio
async def test_generate_adk_loop(
    mock_config: Config, mock_ui: MagicMock, mocker: MockerFixture
) -> None:
    """Test that _generate_adk_loop properly maps the suggestions and triggers
    tasks.
    """
    mock_config.output_dir = "test_dir"

    suggestion_xml = (
        "<test_suggestion><title>T1</title>"
        "<test_type>JavaScript Test</test_type>"
        "<description>D1</description></test_suggestion>"
    )
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "D", ["url"]),
    )

    mock_adk = mocker.patch(
        "wptgen.agents.adk_test_generator.generate_test_with_adk",
        new_callable=AsyncMock,
        create=True,
    )
    mock_adk.return_value = [
        (Path("test_dir/feat.html"), "content", suggestion_xml)
    ]

    jinja_env = MagicMock()
    mock_resolve = mocker.patch(
        "wptgen.phases.context_assembly.resolve_web_features_manifest",
        new_callable=AsyncMock,
        return_value=_manifest(Path("/cache/abc.json")),
    )

    results = await _generate_adk_loop(
        [suggestion_xml], context, mock_config, mock_ui, jinja_env
    )

    assert mock_adk.called
    assert len(results) == 1
    assert results[0][1] == "content"
    # No manifest yet, so one is resolved and stored on the context.
    mock_resolve.assert_awaited_once()
    assert context.web_features_manifest == _manifest(Path("/cache/abc.json"))
    assert context.unreported_tests == []

    # An agent that reports no files leaves its test for review.
    mock_adk.return_value = []
    await _generate_adk_loop(
        [suggestion_xml], context, mock_config, mock_ui, jinja_env
    )
    assert context.unreported_tests == ["D1"]
    mock_ui.report_generation_summary.assert_called_with([], {}, ["D1"])


def _manifest(path: Path) -> ResolvedManifest:
    return ResolvedManifest(
        path=str(path),
        created_at="2026-11-16T00:00:00+00:00",
        checkout=WPTCheckout(root="/wpt", head="abc", dirty=False),
    )


@pytest.mark.asyncio
async def test_generate_adk_loop_reuses_run_manifest(
    mock_config: Config,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """The manifest resolved at the start of the run is never re-resolved."""
    manifest_file = tmp_path / "abc.json"
    manifest_file.write_text("{}")
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "D", ["url"]),
        web_features_manifest=_manifest(manifest_file),
    )
    mocker.patch(
        "wptgen.agents.adk_test_generator.generate_test_with_adk",
        new_callable=AsyncMock,
        create=True,
        return_value=[],
    )
    mock_resolve = mocker.patch(
        "wptgen.phases.context_assembly.resolve_web_features_manifest",
        new_callable=AsyncMock,
    )

    await _generate_adk_loop(
        ["<test_suggestion><description>D</description></test_suggestion>"],
        context,
        mock_config,
        mock_ui,
        MagicMock(),
    )

    mock_resolve.assert_not_awaited()
    assert context.web_features_manifest == _manifest(manifest_file)


@pytest.mark.asyncio
async def test_generate_adk_loop_re_resolves_missing_manifest(
    mock_config: Config,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """A recorded manifest that was cleared from the cache is resolved again."""
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "D", ["url"]),
        web_features_manifest=_manifest(tmp_path / "gone.json"),
    )
    mocker.patch(
        "wptgen.agents.adk_test_generator.generate_test_with_adk",
        new_callable=AsyncMock,
        create=True,
        return_value=[],
    )
    fresh = _manifest(tmp_path / "fresh.json")
    mock_resolve = mocker.patch(
        "wptgen.phases.context_assembly.resolve_web_features_manifest",
        new_callable=AsyncMock,
        return_value=fresh,
    )

    await _generate_adk_loop(
        ["<test_suggestion><description>D</description></test_suggestion>"],
        context,
        mock_config,
        mock_ui,
        MagicMock(),
    )

    mock_resolve.assert_awaited_once()
    assert context.web_features_manifest == fresh
    assert "no longer cached" in mock_ui.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_run_single_test_generation(
    mock_config: Config, mock_ui: MagicMock, mocker: MockerFixture
) -> None:
    """Test the run_single_test_generation function."""
    mock_generate_adk = mocker.patch(
        "wptgen.phases.generation._generate_adk_loop"
    )
    mock_generate_adk.return_value = [
        (Path("test.html"), "content", "suggestion")
    ]
    jinja_env = MagicMock()

    result = await run_single_test_generation(
        feature_id="custom-feat",
        spec_urls=["http://spec.com"],
        description="A cool feature",
        title="Cool Test",
        test_type="testharness",
        config=mock_config,
        ui=mock_ui,
        jinja_env=jinja_env,
    )

    assert len(result) == 1
    mock_generate_adk.assert_called_once()

    args, kwargs = mock_generate_adk.call_args
    suggestions_xml = args[0]
    context = args[1]

    assert len(suggestions_xml) == 1
    assert "A cool feature" in suggestions_xml[0]
    assert "<title>Cool Test</title>" in suggestions_xml[0]
    assert "<test_type>testharness</test_type>" in suggestions_xml[0]
    assert "<spec_url>http://spec.com</spec_url>" in suggestions_xml[0]
    assert "<feature_id>custom-feat</feature_id>" in suggestions_xml[0]

    assert context.feature_id == "custom-feat"
    assert context.metadata.specs == ["http://spec.com"]


@pytest.mark.asyncio
async def test_run_single_test_generation_no_feature_id(
    mock_config: Config, mock_ui: MagicMock, mocker: MockerFixture
) -> None:
    """Test run_single_test_generation when feature_id is None."""
    mock_generate_adk = mocker.patch(
        "wptgen.phases.generation._generate_adk_loop"
    )
    mock_generate_adk.return_value = []
    jinja_env = MagicMock()

    await run_single_test_generation(
        feature_id=None,
        spec_urls=["http://spec.com"],
        description="A cool feature",
        title=None,
        test_type=None,
        config=mock_config,
        ui=mock_ui,
        jinja_env=jinja_env,
    )

    mock_generate_adk.assert_called_once()

    args, kwargs = mock_generate_adk.call_args
    context = args[1]

    assert context.feature_id is None
    assert context.metadata.name == "custom_feature"
