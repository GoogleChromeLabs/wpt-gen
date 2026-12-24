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

"""Tests for the requirements extraction phase."""

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pytest_mock import MockerFixture

from wptgen.config import Config
from wptgen.models import (
    CSS_REQUIREMENT_CATEGORIES,
    REQUIREMENT_CATEGORIES,
    FeatureMetadata,
    WorkflowContext,
    WorkflowError,
)
from wptgen.phases.requirements_extraction import (
    requirement_categories,
    run_requirements_extraction,
    run_requirements_extraction_categorized,
)


@pytest.mark.asyncio
async def test_run_requirements_extraction_cached(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock, tmp_path: Path
) -> None:
    """Test requirements extraction when a valid cache exists."""
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        spec_contents={"http://spec": "Spec"},
    )
    cache_dir = tmp_path
    cache_file = cache_dir / "feat__requirements.xml"
    cache_file.write_text("<reqs>cached</reqs>", encoding="utf-8")

    mock_ui.confirm.return_value = True

    res = await run_requirements_extraction(
        context, mock_config, mock_llm, mock_ui, MagicMock(), cache_dir
    )

    assert res == "<reqs>cached</reqs>"
    mock_ui.info.assert_called_once()
    mock_ui.success.assert_any_call("Using cached requirements.")
    mock_ui.success.assert_any_call("Extracted 0 test requirements.")


@pytest.mark.asyncio
async def test_run_requirements_extraction_with_explainer(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock, tmp_path: Path
) -> None:
    """Test requirements extraction when explainer contents are present."""
    context = WorkflowContext(
        feature_id="feat-explainer",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        spec_contents={"http://spec": "Spec Content"},
        explainer_contents={
            "http://explainer1": "Explainer Content 1",
            "http://explainer2": "Explainer Content 2",
        },
    )
    jinja_env = MagicMock()
    template_mock = MagicMock()
    jinja_env.get_template.return_value = template_mock

    req_xml = (
        '<requirements_list><requirement id="R1">'
        "<category>Existence</category><description>D1</description>"
        "</requirement></requirements_list>"
    )
    with patch(
        "wptgen.phases.utils.generate_safe",
        return_value=req_xml,
    ):
        await run_requirements_extraction(
            context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
        )

    # Verify explainer_contents was passed to render
    template_mock.render.assert_any_call(
        feature_name="Feat",
        feature_description="Desc",
        specs={"http://spec": "Spec Content"},
        mdn_contents=None,
        explainer_contents={
            "http://explainer1": "Explainer Content 1",
            "http://explainer2": "Explainer Content 2",
        },
    )


@pytest.mark.asyncio
async def test_run_requirements_extraction_success(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock, tmp_path: Path
) -> None:
    """Test successful requirements extraction with mocked LLM response."""
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        spec_contents={"http://spec": "Spec Content"},
    )
    jinja_env = MagicMock()
    template_mock = MagicMock()
    jinja_env.get_template.return_value = template_mock

    req_xml = (
        '<requirements_list><requirement id="R1">'
        "<category>Existence</category><description>D1</description>"
        "</requirement></requirements_list>"
    )
    with patch(
        "wptgen.phases.utils.generate_safe",
        return_value=req_xml,
    ):
        await run_requirements_extraction(
            context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
        )

    mock_ui.on_phase_start.assert_called_once_with(2, "Requirements Extraction")
    mock_ui.success.assert_any_call("Extracted 1 test requirements.")


@pytest.mark.asyncio
async def test_run_requirements_extraction_spec_mode_caches_by_slug(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
) -> None:
    """Spec-mode (no feature_id) caches by a URL-derived slug and renders
    the prompt without a feature_definition block."""
    context = WorkflowContext(
        spec_contents={"https://example.com/spec/#video": "Spec Content"},
    )
    jinja_env = MagicMock()
    template_mock = MagicMock()
    jinja_env.get_template.return_value = template_mock

    req_xml = (
        '<requirements_list><requirement id="R1">'
        "<category>Existence</category><description>D1</description>"
        "</requirement></requirements_list>"
    )
    with patch(
        "wptgen.phases.utils.generate_safe",
        return_value=req_xml,
    ):
        result = await run_requirements_extraction(
            context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
        )

    assert result == req_xml
    # Cache file derived from the spec URL slug (with fragment).
    assert (
        tmp_path / "spec-example-com-spec-video__requirements.xml"
    ).is_file()
    # Prompt rendered with feature_name="" (no feature_definition block).
    template_mock.render.assert_any_call(
        feature_name="",
        feature_description="",
        specs={"https://example.com/spec/#video": "Spec Content"},
        mdn_contents=None,
        explainer_contents=None,
    )
    # System prompt told to skip feature scoping.
    template_mock.render.assert_any_call(
        has_feature_definition=False,
        has_mdn=False,
        has_explainer=False,
    )


@pytest.mark.asyncio
async def test_run_requirements_extraction_spec_mode_rejects_multi_spec(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
) -> None:
    """Spec-mode raises ValueError when more than one spec URL is provided."""
    context = WorkflowContext(
        spec_contents={
            "https://example.com/spec1/": "Spec 1",
            "https://example.com/spec2/": "Spec 2",
        },
    )
    with pytest.raises(ValueError, match="exactly one spec URL"):
        await run_requirements_extraction(
            context, mock_config, mock_llm, mock_ui, MagicMock(), tmp_path
        )


@pytest.mark.asyncio
async def test_run_requirements_extraction_rejects_empty_context(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
) -> None:
    """A context with neither feature_id nor spec_contents is a usage error."""
    context = WorkflowContext()
    with pytest.raises(ValueError, match="feature_id"):
        await run_requirements_extraction(
            context, mock_config, mock_llm, mock_ui, MagicMock(), tmp_path
        )


@pytest.mark.asyncio
async def test_run_requirements_extraction_feature_mode_renders_feature_definition(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
) -> None:
    """Feature-mode renders the feature_definition block in the prompts."""
    context = WorkflowContext(
        feature_id="my-feat",
        metadata=FeatureMetadata("My Feat", "A description", ["http://spec"]),
        spec_contents={"http://spec": "Spec Content"},
    )
    jinja_env = MagicMock()
    template_mock = MagicMock()
    jinja_env.get_template.return_value = template_mock

    with patch(
        "wptgen.phases.utils.generate_safe",
        return_value=(
            '<requirements_list><requirement id="R1">'
            "<category>Existence</category><description>D1</description>"
            "</requirement></requirements_list>"
        ),
    ):
        await run_requirements_extraction(
            context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
        )

    template_mock.render.assert_any_call(
        feature_name="My Feat",
        feature_description="A description",
        specs={"http://spec": "Spec Content"},
        mdn_contents=None,
        explainer_contents=None,
    )
    template_mock.render.assert_any_call(
        has_feature_definition=True,
        has_mdn=False,
        has_explainer=False,
    )


@pytest.mark.asyncio
async def test_run_requirements_extraction_categorized_with_explainer(
    mock_config: Config, mock_ui: MagicMock, mock_llm: MagicMock, tmp_path: Path
) -> None:
    """Test categorized requirements extraction when explainer contents are
    present.
    """
    context = WorkflowContext(
        feature_id="feat-explainer-cat",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        spec_contents={"http://spec": "Spec Content"},
        explainer_contents={"http://explainer1": "Explainer Content 1"},
    )
    jinja_env = MagicMock()
    template_mock = MagicMock()
    jinja_env.get_template.return_value = template_mock

    req_xml = (
        '<requirements_list><requirement id="R1">'
        "<category>Existence</category><description>D1</description>"
        "</requirement></requirements_list>"
    )
    with patch(
        "wptgen.phases.requirements_extraction.generate_safe",
        return_value=req_xml,
    ):
        await run_requirements_extraction_categorized(
            context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
        )

    # Verify explainer_contents was passed to render
    template_mock.render.assert_any_call(
        feature_name="Feat",
        feature_description="Desc",
        specs={"http://spec": "Spec Content"},
        mdn_contents=None,
        explainer_contents={"http://explainer1": "Explainer Content 1"},
    )


@pytest.mark.asyncio
async def test_run_requirements_extraction_categorized(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """One request extracts every category's requirements, numbered in
    category order, and two requirements sharing a spec quote are both
    kept."""
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        spec_contents={"http://spec": "Spec"},
    )
    jinja_env = MagicMock()
    render = jinja_env.get_template.return_value.render
    render.return_value = "Mock Template"

    def requirement(category: str, description: str) -> str:
        return (
            f'<requirement id="R9"><category>{category}</category>'
            f"<description>{description}</description>"
            "<spec_quote>Run the animation frame callbacks.</spec_quote>"
            "</requirement>"
        )

    generate = mocker.patch(
        "wptgen.phases.requirements_extraction.generate_safe",
        return_value="<requirements_list>"
        + requirement("Integration", "D3")
        + requirement("Existence", "D1")
        + requirement("Error Scenarios", "D2")
        + requirement("Existence", "D1b")
        + "</requirements_list>",
    )
    res = await run_requirements_extraction_categorized(
        context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
    )

    assert res is not None
    generate.assert_called_once()
    descriptions = re.findall(
        r'<requirement id="(R\d+)"><category>[^<]+</category>'
        r"<description>([^<]+)</description>",
        res,
    )
    assert descriptions == [
        ("R1", "D1"),
        ("R2", "D1b"),
        ("R3", "D2"),
        ("R4", "D3"),
    ]
    render.assert_any_call(
        categories=REQUIREMENT_CATEGORIES,
        has_mdn=False,
        has_explainer=False,
        check_description=True,
    )


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        (["css.properties.display.flow-root"], CSS_REQUIREMENT_CATEGORIES),
        (["api.AudioListener"], REQUIREMENT_CATEGORIES),
        (["css.properties.top", "api.CSSRule"], REQUIREMENT_CATEGORIES),
        (["css.selectors.has"], REQUIREMENT_CATEGORIES),
        ([], REQUIREMENT_CATEGORIES),
    ],
)
def test_requirement_categories(
    keys: list[str], expected: list[tuple[str, str]]
) -> None:
    """CSS categories only when every compat key is a CSS property or type."""
    context = WorkflowContext(
        metadata=FeatureMetadata("F", "D", [], compat_features=keys)
    )
    assert requirement_categories(context) == expected


@pytest.mark.asyncio
async def test_run_requirements_extraction_categorized_description_conflicts(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """The request checks the description against the spec, and a conflict
    is kept only if its whole quote is in the spec. A cached run reports it
    too."""
    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "Margins never collapse.", ["u"]),
        spec_contents={
            "u": "Sibling margins collapse. Sibling margins of flow-root "
            "elements always collapse."
        },
    )
    jinja_env = MagicMock()
    jinja_env.get_template.return_value.render.return_value = "Mock Template"
    mocker.patch(
        "wptgen.phases.requirements_extraction.generate_safe",
        return_value='<requirements_list><requirement id="R1">'
        "<category>Existence</category><description>D1</description>"
        "</requirement><description_conflict>"
        "<claim>Margins never collapse.</claim>"
        "<spec_quote>Sibling margins collapse.</spec_quote>"
        "</description_conflict><description_conflict>"
        "<claim>Never.</claim>"
        "<spec_quote>Sibling margins of flow-root elements never collapse."
        "</spec_quote>"
        "</description_conflict></requirements_list>",
    )

    mock_config.yes_cache = True

    for _ in ("extracted", "cached"):
        context.description_conflicts = []
        mock_ui.warning.reset_mock()
        result = await run_requirements_extraction_categorized(
            context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
        )

        assert result is not None
        assert "description_conflict" not in result
        assert context.description_conflicts == [
            {
                "claim": "Margins never collapse.",
                "spec_quote": "Sibling margins collapse.",
                "spec_url": "u",
            }
        ]
        mock_ui.warning.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "error"),
    [
        (WorkflowError("timeout"), "timeout"),
        (
            [
                '<requirements_list><requirement id="R1">'
                "<category>Existence</category></requirement><requirement"
            ],
            "cut off",
        ),
    ],
)
async def test_run_requirements_extraction_categorized_failed_request(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
    mocker: MockerFixture,
    result: WorkflowError | list[str],
    error: str,
) -> None:
    """A failed or cut-off request fails the phase and caches nothing."""
    context = WorkflowContext(
        feature_id="feat-failed",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        spec_contents={"http://spec": "Spec"},
    )
    jinja_env = MagicMock()
    jinja_env.get_template.return_value.render.return_value = "Mock Template"
    mocker.patch(
        "wptgen.phases.requirements_extraction.generate_safe",
        side_effect=result,
    )
    with pytest.raises(WorkflowError, match=error):
        await run_requirements_extraction_categorized(
            context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_run_requirements_extraction_categorized_with_rationale(
    mock_config: Config,
    mock_ui: MagicMock,
    mock_llm: MagicMock,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """The rationale for categories without requirements is shown, not
    kept."""
    context = WorkflowContext(
        feature_id="feat-rationale",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        spec_contents={"http://spec": "Spec"},
    )
    jinja_env = MagicMock()
    jinja_env.get_template.return_value.render.return_value = "Mock Template"
    mocker.patch(
        "wptgen.phases.requirements_extraction.generate_safe",
        return_value='<requirements_list><requirement id="R1">'
        "<category>Existence</category><description>D1</description>"
        "</requirement><rationale>Invalidation: the feature has no "
        "state to invalidate.</rationale></requirements_list>",
    )
    res = await run_requirements_extraction_categorized(
        context, mock_config, mock_llm, mock_ui, jinja_env, tmp_path
    )

    assert res is not None
    assert '<requirement id="R1">' in res
    assert "rationale" not in res
    mock_ui.info.assert_any_call(
        "Categories without requirements: Invalidation: the feature has no "
        "state to invalidate."
    )
