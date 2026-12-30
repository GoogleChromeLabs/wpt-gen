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

"""Tests for engine.py."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_mock import MockerFixture

from wptgen.config import Config
from wptgen.engine import WPTGenEngine
from wptgen.models import (
    FeatureMetadata,
    WorkflowContext,
    WorkflowError,
    WorkflowPhase,
    WPTContext,
)
from wptgen.phases.mapping import MappingReport
from wptgen.web_features_manifest import ResolvedManifest, WPTCheckout


@pytest.fixture
def mock_config(tmp_path: Path) -> Config:
    """Provides a basic Config object for testing."""
    return Config(
        provider="llmbargainbin",
        default_model="discountmodel",
        api_key="fake-key",
        categories={
            "lightweight": "fastmodel",
            "reasoning": "smartmodel",
        },
        phase_model_mapping={
            "requirements_extraction": "reasoning",
            "coverage_audit": "reasoning",
            "generation": "lightweight",
        },
        yes_tokens=False,
        wpt_path=str(tmp_path / "wpt"),
        cache_path=str(tmp_path / ".wpt-gen-cache"),
        output_dir=str(tmp_path / "output"),
    )


@pytest.fixture
def mock_llm() -> MagicMock:
    """Provides a mocked LLM client using AsyncMock for async methods."""
    # We use MagicMock for the container, but AsyncMock for the specific async
    # method
    llm = MagicMock()

    # generate_content is presumably awaited in the underlying phases
    llm.generate_content = AsyncMock(return_value="Mocked LLM Response")

    llm.count_tokens.return_value = 100
    llm.prompt_exceeds_input_token_limit.return_value = False
    return llm


@pytest.fixture
def mock_ui() -> MagicMock:
    """Provides a mocked UI provider."""
    return MagicMock()


@pytest.fixture
def engine(
    mock_config: Config, mock_llm: MagicMock, mock_ui: MagicMock
) -> WPTGenEngine:
    """Provides a WPTGenEngine instance with a mocked LLM client."""
    with patch("wptgen.engine.get_llm_client", return_value=mock_llm):
        return WPTGenEngine(mock_config, mock_ui)


@pytest.mark.asyncio
async def test_run_async_workflow_full_path(
    engine: WPTGenEngine, mocker: MockerFixture
) -> None:
    """Full asynchronous workflow orchestration.

    Ensures each phase is called.
    """
    context = WorkflowContext(feature_id="feat-id", agent_usage=[{"n": 1}])
    requirements = "reqs"
    audit = "audit"
    generated_tests = [("path", "content", "suggestion")]

    mock_assembly = mocker.patch(
        "wptgen.engine.run_context_assembly", return_value=context
    )
    mock_extraction = mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value=requirements,
    )
    mock_extraction_iterative = mocker.patch(
        "wptgen.engine.run_requirements_extraction_iterative",
        return_value=requirements,
    )
    mock_audit = mocker.patch(
        "wptgen.engine.run_coverage_audit", return_value=audit
    )
    mock_gen = mocker.patch(
        "wptgen.engine.run_test_generation", return_value=generated_tests
    )

    await engine._run_async_workflow("feat-id")

    mock_assembly.assert_called_once()
    mock_extraction.assert_called_once()
    mock_extraction_iterative.assert_not_called()
    mock_audit.assert_called_once()
    mock_gen.assert_called_once()
    usage_file = engine._state_dir() / "agent_usage.json"
    assert json.loads(usage_file.read_text()) == [{"n": 1}]


@pytest.mark.asyncio
async def test_run_async_workflow_phase_failures(
    engine: WPTGenEngine, mocker: MockerFixture
) -> None:
    """Test short-circuits when phases fail."""
    # Phase 1 failure
    mocker.patch("wptgen.engine.run_context_assembly", return_value=None)
    with pytest.raises(
        WorkflowError, match="Phase 1: Context Assembly failed."
    ):
        await engine._run_async_workflow("feat-id")

    # Phase 2 failure
    mocker.patch(
        "wptgen.engine.run_context_assembly",
        return_value=WorkflowContext(feature_id="f"),
    )
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value=None,
    )
    with pytest.raises(
        WorkflowError, match="Phase 2: Requirements Extraction failed."
    ):
        await engine._run_async_workflow("feat-id")

    # Phase 3 failure
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value=None)
    with pytest.raises(WorkflowError, match="Phase 3: Coverage Audit failed."):
        await engine._run_async_workflow("feat-id")


def test_run_workflow_sync(engine: WPTGenEngine, mocker: MockerFixture) -> None:
    """Tests the synchronous wrapper."""
    mock_async_workflow = mocker.patch.object(engine, "_run_async_workflow")
    engine.run_workflow("feat-id")
    mock_async_workflow.assert_called_once_with("feat-id", False)


@pytest.mark.asyncio
async def test_run_async_workflow_suggestions_only(
    engine: WPTGenEngine, mocker: MockerFixture
) -> None:
    """Verifies workflow short-circuits to provide_coverage_report.

    Called when config.suggestions_only is True.
    """
    engine.config.suggestions_only = True
    context = WorkflowContext(feature_id="test-feat", audit_response="audit")

    mocker.patch("wptgen.engine.run_context_assembly", return_value=context)
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")
    mock_provide = mocker.patch(
        "wptgen.engine.provide_coverage_report", return_value=None
    )
    mock_gen = mocker.patch(
        "wptgen.engine.run_test_generation", return_value=[]
    )
    mock_directory = mocker.patch("wptgen.utils.determine_output_directory")

    await engine._run_async_workflow(feature_id="test-feat")

    mock_provide.assert_called_once()
    mock_gen.assert_not_called()
    mock_directory.assert_not_called()


@pytest.mark.asyncio
async def test_run_async_workflow_detailed_requirements(
    engine: WPTGenEngine, mocker: MockerFixture
) -> None:
    """Verifies run_requirements_extraction_iterative is called.

    Called when config.detailed_requirements is True.
    """
    engine.config.detailed_requirements = True
    context = WorkflowContext(feature_id="feat-id")
    requirements = "reqs"

    mocker.patch("wptgen.engine.run_context_assembly", return_value=context)
    mock_extraction = mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value=requirements,
    )
    mock_extraction_iterative = mocker.patch(
        "wptgen.engine.run_requirements_extraction_iterative",
        return_value=requirements,
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")
    mocker.patch("wptgen.engine.run_test_generation", return_value=[])

    await engine._run_async_workflow("feat-id")

    mock_extraction.assert_not_called()
    mock_extraction_iterative.assert_called_once()


def test_engine_init(engine: WPTGenEngine, mock_config: Config) -> None:
    """Verifies engine initializes correctly with configuration."""
    assert engine.config == mock_config
    assert engine.llm is not None
    assert engine.jinja_env is not None


def test_engine_load_resume_state_invalid_json(
    mocker: MockerFixture, tmp_path: Path, mock_config: Config
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    engine = WPTGenEngine(mock_config, ui_mock)
    resume_file = tmp_path / "mock_feature_resume.json"
    resume_file.write_text("invalid json", encoding="utf-8")
    mocker.patch(
        "wptgen.engine.WPTGenEngine._get_resume_file_path",
        return_value=resume_file,
    )
    result = engine._load_resume_state("mock_feature")
    assert result is None


@pytest.mark.asyncio
async def test_engine_single_prompt_requirements(
    mocker: MockerFixture, mock_config: Config
) -> None:
    mock_config.single_prompt_requirements = True
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    engine = WPTGenEngine(mock_config, ui_mock)

    mock_context = WorkflowContext(feature_id="mock_feature")

    mocker.patch(
        "wptgen.engine.run_context_assembly",
        new_callable=AsyncMock,
        return_value=mock_context,
    )
    mocker.patch(
        "wptgen.engine.run_requirements_extraction",
        new_callable=AsyncMock,
        return_value="<xml></xml>",
    )
    mocker.patch(
        "wptgen.engine.run_coverage_audit",
        new_callable=AsyncMock,
        return_value="mock_audit_response",
    )
    mocker.patch(
        "wptgen.engine.run_test_generation",
        new_callable=AsyncMock,
        return_value=[(Path("mock_test.html"), "c", "s")],
    )
    mocker.patch("wptgen.engine.WPTGenEngine._save_resume_state")

    await engine._run_async_workflow("mock_feature")

    from typing import cast

    import wptgen.engine

    cast(
        AsyncMock, wptgen.engine.run_requirements_extraction
    ).assert_called_once()


@pytest.mark.asyncio
async def test_engine_skip_phase_4(
    mocker: MockerFixture, mock_config: Config
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    engine = WPTGenEngine(mock_config, ui_mock)

    mock_context = WorkflowContext(
        feature_id="mock_feature",
        requirements_xml="<xml></xml>",
        audit_response="mock_audit",
        generated_tests=[(Path("mock_test_1.html"), "content", "<xml>")],
    )

    mocker.patch(
        "wptgen.engine.run_context_assembly",
        new_callable=AsyncMock,
        return_value=mock_context,
    )
    mocker.patch(
        "wptgen.engine.run_coverage_audit",
        new_callable=AsyncMock,
        return_value="mock_audit",
    )
    mocker.patch(
        "wptgen.engine.run_test_generation",
        new_callable=AsyncMock,
        return_value=[],
    )
    mocker.patch("wptgen.engine.WPTGenEngine._save_resume_state")

    await engine._run_async_workflow("mock_feature")

    ui_mock.success.assert_any_call(
        "Skipping Phase 4: Tests already generated."
    )


def test_engine_load_resume_state_missing(
    mocker: MockerFixture, tmp_path: Path, mock_config: Config
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    engine = WPTGenEngine(mock_config, ui_mock)
    resume_file = tmp_path / "non_existent.json"
    mocker.patch(
        "wptgen.engine.WPTGenEngine._get_resume_file_path",
        return_value=resume_file,
    )
    result = engine._load_resume_state("mock_feature")
    assert result is None


@pytest.mark.asyncio
async def test_engine_resume_workflow_success(
    mocker: MockerFixture, mock_config: Config
) -> None:
    mock_config.resume = True
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    engine = WPTGenEngine(mock_config, ui_mock)

    mock_context = WorkflowContext(
        feature_id="mock_feature",
        requirements_xml="<xml>",
        audit_response="audit",
        generated_tests=[(Path("test.html"), "content", "<xml>")],
    )
    mocker.patch(
        "wptgen.engine.WPTGenEngine._load_resume_state",
        return_value=mock_context,
    )

    mocker.patch(
        "wptgen.engine.run_context_assembly",
        new_callable=AsyncMock,
        return_value=mock_context,
    )
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        new_callable=AsyncMock,
        return_value="<xml></xml>",
    )
    mocker.patch(
        "wptgen.engine.run_coverage_audit",
        new_callable=AsyncMock,
        return_value="mock_audit",
    )
    mocker.patch(
        "wptgen.engine.run_test_generation",
        new_callable=AsyncMock,
        return_value=[(Path("mock_test.html"), "c", "s")],
    )
    mocker.patch("wptgen.engine.WPTGenEngine._save_resume_state")

    await engine._run_async_workflow("mock_feature")

    ui_mock.success.assert_any_call("Resuming workflow for mock_feature")


def test_engine_load_resume_state_success(
    mocker: MockerFixture, tmp_path: Path, mock_config: Config
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    engine = WPTGenEngine(mock_config, ui_mock)
    resume_file = tmp_path / "mock_feature_resume.json"
    resume_json = (
        '{"feature_id": "mock_feature", "metadata": null, '
        '"spec_contents": null, "wpt_context": null, '
        '"requirements_xml": null, "audit_response": null, '
        '"suggestions": [], "approved_suggestions_xml": [], '
        '"mdn_contents": null, "generated_tests": null}'
    )
    resume_file.write_text(resume_json, encoding="utf-8")
    mocker.patch(
        "wptgen.engine.WPTGenEngine._get_resume_file_path",
        return_value=resume_file,
    )
    result = engine._load_resume_state("mock_feature")
    assert result is not None
    assert result.feature_id == "mock_feature"


def test_engine_hydrate_context(
    mocker: MockerFixture, tmp_path: Path, mock_config: Config
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    mock_config.state_dir = str(tmp_path / "state")
    Path(mock_config.state_dir).mkdir(parents=True, exist_ok=True)

    (Path(mock_config.state_dir) / "requirements.json").write_text(
        '{"requirements_xml": "<test-reqs/>"}', encoding="utf-8"
    )
    (Path(mock_config.state_dir) / "test_suggestions.json").write_text(
        '{"audit_response": "<test-audit/>"}', encoding="utf-8"
    )

    engine = WPTGenEngine(mock_config, ui_mock)
    context = engine._hydrate_context("mock_feature")

    assert context.requirements_xml == "<test-reqs/>"
    assert context.audit_response == "<test-audit/>"
    assert context.feature_id == "mock_feature"


def test_engine_hydrates_run_records(engine: WPTGenEngine) -> None:
    """generated_tests.json keeps each test's run record."""
    record = {"final": {"status": "fail"}}
    context = WorkflowContext(
        feature_id="f",
        generated_tests=[(Path("a.html"), "c", "s"), (Path("r.html"), "", "s")],
        run_records={"a.html": record},
    )
    engine._save_phase_artifacts(context, WorkflowPhase.GENERATION)
    assert engine._hydrate_context("f").run_records == {"a.html": record}


@pytest.mark.asyncio
async def test_engine_resume_from_generation(
    mocker: MockerFixture, mock_config: Config, tmp_path: Path
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    mock_config.resume_from = WorkflowPhase.GENERATION
    mock_config.state_dir = str(tmp_path / "state")
    Path(mock_config.state_dir).mkdir(parents=True, exist_ok=True)

    # create dummy WPTGenEngine and mock out hydrate context
    engine = WPTGenEngine(mock_config, ui_mock)
    mock_context = WorkflowContext(
        feature_id="mock_feature",
        metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
        generated_tests=[],
    )

    mocker.patch.object(engine, "_hydrate_context", return_value=mock_context)

    mock_assembly = mocker.patch("wptgen.engine.run_context_assembly")
    mock_reqs = mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized"
    )
    mock_audit = mocker.patch("wptgen.engine.run_coverage_audit")
    mock_gen = mocker.patch(
        "wptgen.engine.run_test_generation",
        return_value=[(Path("test.html"), "content", "<xml>")],
    )

    await engine._run_async_workflow("mock_feature")

    # Assert prior phases were skipped
    mock_assembly.assert_not_called()
    mock_reqs.assert_not_called()
    mock_audit.assert_not_called()

    # Assert requested phase and subsequent phases were run
    mock_gen.assert_called_once()


@pytest.mark.asyncio
async def test_run_async_workflow_brief_suggestions(
    engine: WPTGenEngine, mocker: MockerFixture
) -> None:
    engine.config.brief_suggestions = True
    context = WorkflowContext(feature_id="test-feat", audit_response="audit")

    mocker.patch("wptgen.engine.run_context_assembly", return_value=context)
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")
    mock_provide = mocker.patch(
        "wptgen.engine.provide_coverage_report", return_value=None
    )
    mock_gen = mocker.patch(
        "wptgen.engine.run_test_generation", return_value=[]
    )

    await engine._run_async_workflow(feature_id="test-feat")

    mock_provide.assert_called_once_with(context, engine.config, engine.ui)
    mock_gen.assert_not_called()


def test_engine_hydrate_context_exceptions(
    mocker: MockerFixture, tmp_path: Path, mock_config: Config
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    mock_config.state_dir = str(tmp_path / "state")
    state_dir = Path(mock_config.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    # Write valid JSON but wrong types to trigger exceptions after load
    (state_dir / "resume_mock_feature.json").write_text(
        "null", encoding="utf-8"
    )
    (state_dir / "requirements.json").write_text("null", encoding="utf-8")
    (state_dir / "test_suggestions.json").write_text("null", encoding="utf-8")

    # create generated_tests dir and tests json
    tests_dir = state_dir / "generated_tests"
    tests_dir.mkdir()
    (tests_dir / "generated_tests.json").write_text(
        '[{"invalid": "data"}]', encoding="utf-8"
    )

    engine = WPTGenEngine(mock_config, ui_mock)
    context = engine._hydrate_context("mock_feature")

    # Verify that the warnings were logged for resume file
    ui_mock.warning.assert_called_once()
    assert "Failed to load resume state" in ui_mock.warning.call_args[0][0]

    # the other files silently pass exceptions, context should not have these
    # fields populated
    assert context.requirements_xml is None
    assert context.audit_response is None
    assert context.generated_tests is None


def test_engine_hydrate_context_html_files(
    mocker: MockerFixture, tmp_path: Path, mock_config: Config
) -> None:
    ui_mock = MagicMock()
    mocker.patch("wptgen.engine.get_llm_client")
    mock_config.state_dir = str(tmp_path / "state")
    state_dir = Path(mock_config.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    # create generated_tests dir
    tests_dir = state_dir / "generated_tests"
    tests_dir.mkdir()

    # Create html files
    html_file_1 = tests_dir / "test1.html"
    html_file_1.write_text("<html>test1</html>", encoding="utf-8")
    html_file_2 = tests_dir / "test2.html"
    html_file_2.write_text("<html>test2</html>", encoding="utf-8")

    engine = WPTGenEngine(mock_config, ui_mock)
    context = engine._hydrate_context("mock_feature")

    # Verify html files were hydrated
    ui_mock.info.assert_called_once()
    assert "Hydrating 2 tests from" in ui_mock.info.call_args[0][0]

    assert context.generated_tests is not None
    assert len(context.generated_tests) == 2
    paths = [p for p, c, s in context.generated_tests]
    assert html_file_1 in paths
    assert html_file_2 in paths


def test_engine_isolated_import() -> None:
    """Verify that the engine can be imported without CLI dependencies."""
    import subprocess
    import sys

    # Run import in a separate process to avoid sys.modules pollution.
    result = subprocess.run(
        [sys.executable, "-c", "import wptgen.engine"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Import failed: {result.stderr}"


@pytest.mark.asyncio
async def test_run_async_workflow_records_wpt_checkout(
    engine: WPTGenEngine, mocker: MockerFixture, tmp_path: Path
) -> None:
    """Context assembly's manifest and checkout state are saved for provenance."""
    engine.config.state_dir = str(tmp_path / "state")
    engine.config.suggestions_only = True
    manifest = ResolvedManifest(
        path="/cache/abc.json",
        created_at="2026-11-16T00:00:00+00:00",
        checkout=WPTCheckout(root="/wpt", head="abc", dirty=False),
    )
    context = WorkflowContext(
        feature_id="feat-id", web_features_manifest=manifest
    )
    mocker.patch("wptgen.engine.run_context_assembly", return_value=context)
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")

    await engine._run_async_workflow("feat-id")

    saved = json.loads(
        (tmp_path / "state" / "wpt_checkout.json").read_text(encoding="utf-8")
    )
    assert ResolvedManifest.from_dict(saved) == manifest


@pytest.mark.asyncio
async def test_run_async_workflow_records_web_features_ref(
    engine: WPTGenEngine, mocker: MockerFixture, tmp_path: Path
) -> None:
    """The web-features ref the run read feature data from is saved."""
    engine.config.state_dir = str(tmp_path / "state")
    engine.config.suggestions_only = True
    engine.config.web_features_ref = "abc123"
    mocker.patch(
        "wptgen.engine.run_context_assembly",
        return_value=WorkflowContext(feature_id="feat-id"),
    )
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")

    await engine._run_async_workflow("feat-id")

    saved = json.loads(
        (tmp_path / "state" / "web_features_ref.json").read_text(
            encoding="utf-8"
        )
    )
    assert saved == {"ref": "abc123"}


@pytest.mark.asyncio
async def test_run_async_workflow_without_manifest_writes_no_checkout(
    engine: WPTGenEngine, mocker: MockerFixture, tmp_path: Path
) -> None:
    """Library mode has no local checkout, so there is nothing to record."""
    engine.config.state_dir = str(tmp_path / "state")
    engine.config.suggestions_only = True
    mocker.patch(
        "wptgen.engine.run_context_assembly",
        return_value=WorkflowContext(feature_id="feat-id"),
    )
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")

    await engine._run_async_workflow("feat-id")

    assert not (tmp_path / "state" / "wpt_checkout.json").exists()
    saved_ref = json.loads(
        (tmp_path / "state" / "web_features_ref.json").read_text(
            encoding="utf-8"
        )
    )
    assert saved_ref == {"ref": engine.config.web_features_ref}


@pytest.mark.asyncio
async def test_run_async_workflow_saves_built_suggestions(
    engine: WPTGenEngine,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """The audit's uncovered rows become the saved suggestions, and a
    different number of suggestions from the audit itself is reported."""
    engine.config.state_dir = str(tmp_path / "state")
    engine.config.suggestions_only = True
    mocker.patch(
        "wptgen.engine.run_context_assembly",
        return_value=WorkflowContext(feature_id="feat-id"),
    )
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value=(
            '<requirement id="R1"><category>C</category>'
            "<description>D1</description></requirement>"
            '<requirement id="R2"><category>C</category>'
            "<description>D2</description></requirement>"
        ),
    )
    mocker.patch(
        "wptgen.engine.run_coverage_audit",
        return_value=(
            "<audit_worksheet>\nR1: D1 -> [UNCOVERED]\n"
            "R2: D2 -> [UNCOVERED]\n</audit_worksheet>"
            "<test_suggestions><test_suggestion><description>D1"
            "</description></test_suggestion></test_suggestions>"
        ),
    )
    mocker.patch("wptgen.engine.provide_coverage_report", return_value=None)

    context = await engine._run_async_workflow("feat-id")

    saved = json.loads(
        (tmp_path / "state" / "test_suggestions.json").read_text()
    )
    assert [s["requirement_id"] for s in saved["suggestions"]] == ["R1", "R2"]
    assert saved["suggestions"] == context.test_suggestions
    requirements = json.loads(
        (tmp_path / "state" / "requirements.json").read_text()
    )["requirements"]
    assert [r["status"] for r in requirements] == ["uncovered", "uncovered"]
    assert "wrote 1 test suggestion(s) for 2 uncovered" in (
        mock_ui.warning.call_args.args[0]
    )
    hydrated = engine._hydrate_context("feat-id")
    assert hydrated.requirements == context.requirements
    assert hydrated.test_suggestions == context.test_suggestions


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_run_async_workflow_finds_related_tests_before_the_audit(
    engine: WPTGenEngine,
    mocker: MockerFixture,
    tmp_path: Path,
    enabled: bool,
) -> None:
    """The search runs only when asked for, and its result is saved."""
    engine.config.state_dir = str(tmp_path / "state")
    engine.config.suggestions_only = True
    engine.config.find_related_tests = enabled
    search = {"terms": ["popover"], "candidates": [], "related": []}
    calls: list[str] = []

    async def find(*_args: object) -> dict[str, list[str]]:
        calls.append("search")
        return search

    async def audit(*_args: object) -> str:
        calls.append("audit")
        return "<audit_worksheet>\nR1: D1 -> [UNCOVERED]\n</audit_worksheet>"

    mocker.patch(
        "wptgen.engine.run_context_assembly",
        return_value=WorkflowContext(feature_id="feat-id"),
    )
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value=(
            '<requirement id="R1"><category>C</category>'
            "<description>D1</description></requirement>"
        ),
    )
    mocker.patch("wptgen.engine.run_related_test_discovery", side_effect=find)
    mocker.patch("wptgen.engine.run_coverage_audit", side_effect=audit)
    mocker.patch("wptgen.engine.provide_coverage_report", return_value=None)

    await engine._run_async_workflow("feat-id")

    assert calls == (["search", "audit"] if enabled else ["audit"])
    saved = tmp_path / "state" / "related_tests.json"
    assert saved.exists() is enabled
    if enabled:
        assert json.loads(saved.read_text()) == search


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["related_tests", "coverage_audit"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_resume_gathers_missing_context(
    engine: WPTGenEngine, mocker: MockerFixture, enabled: bool, phase: str
) -> None:
    """Resuming from a finished run's state, which has no Phase 1 output,
    gathers the context again, keeps the requirements, and searches for the
    related tests again if asked to."""
    engine.config.resume_from = WorkflowPhase(phase)
    engine.config.suggestions_only = True
    engine.config.find_related_tests = enabled
    requirements = [{"id": "R1", "category": "C", "description": "D"}]
    mocker.patch.object(
        engine,
        "_hydrate_context",
        return_value=WorkflowContext(
            feature_id="feat-id", requirements=requirements
        ),
    )
    mocker.patch(
        "wptgen.engine.run_context_assembly",
        return_value=WorkflowContext(
            feature_id="feat-id",
            metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
            wpt_context=WPTContext(),
        ),
    )
    search = mocker.patch(
        "wptgen.engine.run_related_test_discovery", return_value={"terms": []}
    )
    audit = mocker.patch(
        "wptgen.engine.run_coverage_audit",
        return_value="<audit_worksheet>\nR1: D -> [COVERED by a.html]\n"
        "</audit_worksheet>",
    )
    mocker.patch("wptgen.engine.provide_coverage_report", return_value=None)

    await engine._run_async_workflow("feat-id")

    assert search.call_count == enabled
    context = audit.call_args.args[0]
    assert context.wpt_context is not None
    assert context.requirements == requirements


@pytest.mark.asyncio
async def test_audit_without_the_option_drops_related_tests(
    engine: WPTGenEngine, mocker: MockerFixture
) -> None:
    """An earlier run's related tests aren't audited without the option."""
    engine.config.resume_from = WorkflowPhase.COVERAGE_AUDIT
    engine.config.suggestions_only = True
    mocker.patch.object(
        engine,
        "_hydrate_context",
        return_value=WorkflowContext(
            feature_id="feat-id",
            metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
            wpt_context=WPTContext(
                test_contents={"a.html": "", "b.html": ""},
                related_tests=["b.html"],
            ),
            related_test_search={"terms": ["popover"]},
        ),
    )
    audit = mocker.patch(
        "wptgen.engine.run_coverage_audit",
        return_value="<audit_worksheet></audit_worksheet>",
    )
    mocker.patch("wptgen.engine.provide_coverage_report", return_value=None)

    await engine._run_async_workflow("feat-id")

    context = audit.call_args.args[0]
    assert context.wpt_context.test_contents == {"a.html": ""}
    assert context.related_test_search == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "planned_ids", "expect_call"),
    [
        ("generation", ["R1"], False),
        ("generation", ["R1", "R2"], True),
        ("planning", ["R1"], True),
        ("coverage_audit", ["R1"], True),
    ],
)
async def test_resumed_run_reuses_a_plan_of_the_same_suggestions(
    engine: WPTGenEngine,
    mocker: MockerFixture,
    tmp_path: Path,
    phase: str,
    planned_ids: list[str],
    expect_call: bool,
) -> None:
    """A finished run's saved plan is made again if the resumed run starts
    before generation, or if the suggestions aren't the ones it placed."""
    state = tmp_path / "state"
    state.mkdir()
    engine.config.state_dir = str(state)
    engine.config.resume_from = WorkflowPhase(phase)
    suggestion = {"requirement_id": "R1", "category": "C", "description": "D"}
    requirement: dict[str, Any] = {
        "id": "R1",
        "category": "C",
        "description": "D",
        "spec_quote": "",
        "spec_url": None,
        "anchors": [],
        "status": "uncovered",
    }
    related = {"related": [{"path": "a.html"}]}
    saved_plan = {
        "entries": [{"file": "old.html", "covers": planned_ids}],
        "skipped": [],
    }
    for name, data in (
        ("requirements", {"requirements": [requirement]}),
        (
            "test_suggestions",
            {"audit_response": "audit", "suggestions": [suggestion]},
        ),
        ("related_tests", related),
        ("test_plan", saved_plan),
    ):
        (state / f"{name}.json").write_text(json.dumps(data))
    mocker.patch(
        "wptgen.engine.run_context_assembly",
        return_value=WorkflowContext(
            feature_id="feat-id",
            metadata=FeatureMetadata("Feat", "Desc", ["http://spec"]),
            wpt_context=WPTContext(),
        ),
    )
    mocker.patch(
        "wptgen.engine.run_coverage_audit",
        return_value="<audit_worksheet>\nR1: D -> [UNCOVERED]\n"
        "</audit_worksheet>",
    )
    new_plan = {"entries": [{"file": "new.html", "covers": ["R1"]}]}
    planner = mocker.patch(
        "wptgen.engine.run_test_planning", return_value=new_plan
    )
    generation = mocker.patch(
        "wptgen.engine.run_test_generation", return_value=[]
    )

    await engine._run_async_workflow("feat-id")

    assert planner.called is expect_call
    context = generation.call_args.args[0]
    assert context.test_plan == (new_plan if expect_call else saved_plan)
    assert json.loads((state / "test_plan.json").read_text()) == (
        context.test_plan
    )
    # An audit without the option drops an earlier run's related tests.
    audited = phase == "coverage_audit"
    assert context.related_test_search == ({} if audited else related)
    assert (state / "related_tests.json").exists() is not audited


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("map_web_features", "chromestatus", "generated", "expect_call"),
    [
        (True, False, [("t.html", "c", "s")], True),
        (False, False, [("t.html", "c", "s")], False),
        (True, True, [("t.html", "c", "s")], False),
        (True, False, [], False),
    ],
)
async def test_phase_5_maps_generated_tests(
    engine: WPTGenEngine,
    mocker: MockerFixture,
    map_web_features: bool,
    chromestatus: bool,
    generated: list[tuple[str, str, str]],
    expect_call: bool,
) -> None:
    """Phase 5 runs after generation unless turned off or on ChromeStatus IDs."""
    engine.config.map_web_features = map_web_features
    engine.config.chromestatus = chromestatus
    context = WorkflowContext(feature_id="feat-id")
    mocker.patch("wptgen.engine.run_context_assembly", return_value=context)
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")
    mocker.patch("wptgen.engine.run_test_generation", return_value=generated)
    mapping = mocker.patch("wptgen.engine.run_web_features_mapping")

    await engine._run_async_workflow("feat-id")

    assert mapping.called is expect_call
    if expect_call:
        args = mapping.call_args.args
        assert args[0].generated_tests == generated
        assert args[3] == engine._state_dir()


@pytest.mark.asyncio
async def test_phase_5_problems_keep_resume_state(
    engine: WPTGenEngine, mocker: MockerFixture
) -> None:
    """Mapping problems don't fail the run, but --resume can retry them."""
    context = WorkflowContext(feature_id="feat-id")
    mocker.patch("wptgen.engine.run_context_assembly", return_value=context)
    mocker.patch(
        "wptgen.engine.run_requirements_extraction_categorized",
        return_value="reqs",
    )
    mocker.patch("wptgen.engine.run_coverage_audit", return_value="audit")
    mocker.patch(
        "wptgen.engine.run_test_generation",
        return_value=[("t.html", "c", "s")],
    )
    report = MappingReport(feature_id="feat-id", problems=["not mapped"])
    mocker.patch("wptgen.engine.run_web_features_mapping", return_value=report)

    result = await engine._run_async_workflow("feat-id")

    assert result.generated_tests
    assert engine.mapping_report is report
    assert engine._get_resume_file_path("feat-id").exists()
