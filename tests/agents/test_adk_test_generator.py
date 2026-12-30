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

"""Tests for adk_test_generator.py."""

import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

pytest.importorskip("google.adk")

from google.adk.events import Event
from google.genai import types
from jinja2 import Environment, FileSystemLoader

from wptgen.agents.adk_test_generator import (
    MAX_PROMPT_SPEC_CHARS,
    _record_final_runs,
    generate_test_with_adk,
)
from wptgen.agents.tools import RunLog
from wptgen.config import TEMPLATE_DIR, Config
from wptgen.metadata import WebFeaturesYmlError
from wptgen.models import TestType as WPTTestType
from wptgen.models import WorkflowContext


@pytest.fixture(autouse=True)
def mock_classify(mocker: MockerFixture) -> MagicMock:
    """Stands in for WPT's SourceFile, which needs a real checkout."""
    return mocker.patch(
        "wptgen.agents.adk_test_generator.classify_test_files",
        return_value={},
    )


@pytest.fixture
def mock_jinja_env() -> MagicMock:
    """Fixture to provide a mocked Jinja environment that returns simple text
    strings.
    """
    env = MagicMock()
    system_template = MagicMock()
    prompt_template = MagicMock()
    system_template.render.return_value = (
        "Mock System Instruction with {{host}} and {{ invalid var }}"
    )
    prompt_template.render.return_value = "Mock Prompt"

    def mock_get_template(name: str) -> MagicMock:
        if name == "adk_test_generator_system.jinja":
            return system_template
        return prompt_template

    env.get_template.side_effect = mock_get_template
    return env


@pytest.mark.asyncio
async def test_generate_test_with_adk(
    tmp_path: Path, mocker: MagicMock, mock_jinja_env: MagicMock
) -> None:
    wpt_root = tmp_path / "wpt"
    wpt_root.mkdir()

    # Create the file we pretend the agent generated
    output_dir = wpt_root / "output"
    output_dir.mkdir()
    test_file = output_dir / "my-feature-1.html"
    test_file.write_text(
        "<!DOCTYPE html>\n<title>Test</title>", encoding="utf-8"
    )

    # Mock the ADK Runner to simulate the agent calling the completion tool
    mock_runner_cls = mocker.patch("wptgen.agents.adk_test_generator.Runner")
    mock_runner_instance = mock_runner_cls.return_value
    mock_runner_instance.close = mocker.AsyncMock()

    async def mock_run_async(*args: Any, **kwargs: Any) -> Any:
        # In actual ADK, the tools are attached to the agent which is passed to
        # Runner
        agent = mock_runner_cls.call_args.kwargs["agent"]
        completion_tool = next(
            (
                t
                for t in agent.tools
                if t.func.__name__ == "report_generation_complete"
            ),
            None,
        )
        assert completion_tool is not None

        # Simulate the LLM calling the tool with the generated path and its
        # declared features. Entries outside the checkout or without IDs are
        # ignored.
        completion_tool.func(
            [str(test_file)],
            feature_mappings=[
                {
                    "path": str(test_file),
                    "feature_ids": ["my-feature", "other"],
                    "reason": "needs other to observe it",
                },
                {"path": "/elsewhere.html", "feature_ids": ["x"]},
                {"path": str(test_file)},
            ],
        )

        yield Event(
            author="agent",
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=100,
                cached_content_token_count=80,
                candidates_token_count=5,
                total_token_count=105,
            ),
        )

    mock_runner_instance.run_async = mock_run_async

    # Mock environment setup to avoid needing real API keys during tests
    # Use gemini-pro to ensure coverage of the native thought-blocks logic
    mock_setup = mocker.patch(
        "wptgen.agents.adk_test_generator.setup_adk_environment",
        return_value="gemini-pro",
    )
    mocker.patch.dict(os.environ, {"GOOGLE_API_KEY": "fake"}, clear=True)

    # Ensure skill directory doesn't exist to cover the "skill directory not
    # found" UI warning path
    mocker.patch(
        "wptgen.agents.adk_test_generator.Path.is_dir", return_value=False
    )

    config = Config(
        provider="gemini",
        default_model="gemini-pro",
        api_key="fake",
        wpt_path=str(wpt_root),
        output_dir=str(output_dir),
        categories={"lightweight": "gemini-light"},
        phase_model_mapping={"generation": "lightweight"},
    )

    context = WorkflowContext(
        feature_id="my-feature",
        spec_contents={"spec1": "fake spec"},
        metadata=None,
        audit_response="fake audit",
    )

    mock_ui = MagicMock()
    results = await generate_test_with_adk(
        suggestion_xml="<test_suggestion></test_suggestion>",
        root_name="my-feature-1",
        test_type_enum=WPTTestType.JAVASCRIPT,
        context=context,
        config=config,
        jinja_env=mock_jinja_env,
        ui=mock_ui,
    )

    mock_setup.assert_called_once_with(config, "gemini-light")
    assert len(results) == 1
    assert results[0][0] == test_file.resolve()
    assert "<!DOCTYPE html>" in results[0][1]
    assert context.feature_mappings == {
        str(test_file.resolve()): {
            "feature_ids": ["my-feature", "other"],
            "reason": "needs other to observe it",
        }
    }
    prompt_kwargs = mock_jinja_env.get_template(
        "adk_test_generator.jinja"
    ).render.call_args.kwargs
    assert prompt_kwargs["spec_contents"] == {"spec1": "fake spec"}
    [usage] = context.agent_usage
    assert usage.pop("seconds") >= 0
    assert usage == {
        "suggestion": None,
        "files": ["my-feature-1.html"],
        "model_calls": 1,
        "tool_calls": 0,
        "prompt_tokens": 100,
        "cached_tokens": 80,
        "output_tokens": 5,
        "total_tokens": 105,
    }
    msg = (
        "wpt-generator skill directory not found. Agent will generate tests "
        "without skill guidance."
    )
    mock_ui.warning.assert_called_with(msg)


@pytest.mark.asyncio
async def test_generate_test_missing_output_dir_and_no_paths(
    tmp_path: Path, mocker: MagicMock, mock_jinja_env: MagicMock
) -> None:
    wpt_root = tmp_path / "wpt"
    wpt_root.mkdir()

    # Mock the ADK Runner to simulate an agent that finishes *without* calling
    # the completion tool
    mock_runner_cls = mocker.patch("wptgen.agents.adk_test_generator.Runner")
    mock_runner_instance = mock_runner_cls.return_value
    mock_runner_instance.close = mocker.AsyncMock()

    async def mock_run_async(*args: Any, **kwargs: Any) -> Any:
        # Do not call the completion tool at all, simulating a lazy/failed agent
        # execution
        yield MagicMock()

    mock_runner_instance.run_async = mock_run_async

    # Setup the mock environment
    mocker.patch(
        "wptgen.agents.adk_test_generator.setup_adk_environment",
        return_value="gemini-mock",
    )

    # Mock load_skill_from_dir to raise an exception, testing the error
    # handling for malformed skills
    mocker.patch(
        "wptgen.agents.adk_test_generator.Path.is_dir", return_value=True
    )
    mocker.patch(
        "wptgen.agents.adk_test_generator.load_skill_from_dir",
        side_effect=Exception("Test error"),
    )

    config = Config(
        provider="google",
        default_model="gemini",
        api_key="fake",
        wpt_path=str(wpt_root),
        output_dir="",  # Cover logic where output_dir falls back to wpt_root
        categories={},
        phase_model_mapping={},
    )

    context = WorkflowContext(
        feature_id="my-feature",
        spec_contents={"spec1": "fake spec"},
        metadata=None,
        audit_response="fake audit",
    )

    mock_ui = MagicMock()
    results = await generate_test_with_adk(
        suggestion_xml="<test_suggestion></test_suggestion>",
        root_name="my-feature-1",
        test_type_enum=WPTTestType.JAVASCRIPT,
        context=context,
        config=config,
        jinja_env=mock_jinja_env,
        ui=mock_ui,
    )

    assert len(results) == 0
    mock_ui.warning.assert_called_with(
        "Agent finished but did not report any generated paths."
    )
    mock_ui.error.assert_called_with(
        "Failed to load wpt-generator skill: Test error"
    )


@pytest.mark.asyncio
async def test_generate_test_invalid_path(
    tmp_path: Path, mocker: MagicMock, mock_jinja_env: MagicMock
) -> None:
    wpt_root = tmp_path / "wpt"
    wpt_root.mkdir()

    # Mock the ADK Runner to simulate an agent that tries to write maliciously
    # outside the root
    mock_runner_cls = mocker.patch("wptgen.agents.adk_test_generator.Runner")
    mock_runner_instance = mock_runner_cls.return_value
    mock_runner_instance.close = mocker.AsyncMock()

    async def mock_run_async(*args: Any, **kwargs: Any) -> Any:
        agent = mock_runner_cls.call_args.kwargs["agent"]
        completion_tool = next(
            (
                t
                for t in agent.tools
                if t.func.__name__ == "report_generation_complete"
            ),
            None,
        )
        assert completion_tool is not None

        # Provide an invalid path outside wpt_root (simulating a path traversal
        # attack / mistake)
        completion_tool.func(["/etc/passwd"])
        yield MagicMock()

    mock_runner_instance.run_async = mock_run_async

    # Setup the mock environment
    mocker.patch(
        "wptgen.agents.adk_test_generator.setup_adk_environment",
        return_value="gemini-mock",
    )

    # Ensure the skill is loaded properly for coverage
    mocker.patch(
        "wptgen.agents.adk_test_generator.Path.is_dir", return_value=True
    )
    mocker.patch(
        "wptgen.agents.adk_test_generator.load_skill_from_dir",
        return_value=MagicMock(),
    )

    config = Config(
        provider="google",
        default_model="gemini",
        api_key="fake",
        wpt_path=str(wpt_root),
        output_dir=str(wpt_root),
        categories={},
        phase_model_mapping={},
    )

    context = WorkflowContext(
        feature_id="my-feature",
        spec_contents={"spec1": "fake spec"},
        metadata=None,
        audit_response="fake audit",
    )

    mock_ui = MagicMock()
    results = await generate_test_with_adk(
        suggestion_xml="<test_suggestion></test_suggestion>",
        root_name="my-feature-1",
        test_type_enum=WPTTestType.JAVASCRIPT,
        context=context,
        config=config,
        jinja_env=mock_jinja_env,
        ui=mock_ui,
    )

    assert len(results) == 0
    assert mock_ui.error.call_count == 1
    assert (
        "Failed to read securely generated file '/etc/passwd'"
        in mock_ui.error.call_args[0][0]
    )


@pytest.mark.asyncio
async def test_generate_test_with_anthropic_provider(
    tmp_path: Path, mocker: MagicMock, mock_jinja_env: MagicMock
) -> None:
    wpt_root = tmp_path / "wpt"
    wpt_root.mkdir()

    # Mock Runner to assert agent configuration
    mock_runner_cls = mocker.patch("wptgen.agents.adk_test_generator.Runner")
    mock_runner_instance = mock_runner_cls.return_value
    mock_runner_instance.close = mocker.AsyncMock()

    async def mock_run_async(*args: Any, **kwargs: Any) -> Any:
        yield MagicMock()

    mock_runner_instance.run_async = mock_run_async

    # Mock environment setup
    mocker.patch(
        "wptgen.agents.adk_test_generator.setup_adk_environment",
        return_value="claude-3-5-sonnet-20240620",
    )

    mocker.patch(
        "wptgen.agents.adk_test_generator.Path.is_dir", return_value=False
    )

    config = Config(
        provider="anthropic",
        default_model="claude-3-5-sonnet-20240620",
        api_key="fake",
        wpt_path=str(wpt_root),
        output_dir="",
        categories={},
        phase_model_mapping={},
    )

    context = WorkflowContext(
        feature_id="my-feature",
        spec_contents={"spec1": "fake spec"},
        metadata=None,
        audit_response="fake audit",
    )

    mock_ui = MagicMock()
    await generate_test_with_adk(
        suggestion_xml="<test_suggestion></test_suggestion>",
        root_name="my-feature-1",
        test_type_enum=WPTTestType.JAVASCRIPT,
        context=context,
        config=config,
        jinja_env=mock_jinja_env,
        ui=mock_ui,
    )

    # Assert that the 'anthropic/' prefix was added to the model string
    agent = mock_runner_cls.call_args.kwargs["agent"]
    assert agent.model == "anthropic/claude-3-5-sonnet-20240620"


@pytest.mark.asyncio
async def test_generate_test_with_openai_provider(
    tmp_path: Path, mocker: MagicMock, mock_jinja_env: MagicMock
) -> None:
    wpt_root = tmp_path / "wpt"
    wpt_root.mkdir()

    # Mock Runner to assert agent configuration
    mock_runner_cls = mocker.patch("wptgen.agents.adk_test_generator.Runner")
    mock_runner_instance = mock_runner_cls.return_value
    mock_runner_instance.close = mocker.AsyncMock()

    async def mock_run_async(*args: Any, **kwargs: Any) -> Any:
        yield MagicMock()

    mock_runner_instance.run_async = mock_run_async

    # Mock environment setup
    mocker.patch(
        "wptgen.agents.adk_test_generator.setup_adk_environment",
        return_value="gpt-4o",
    )

    mocker.patch(
        "wptgen.agents.adk_test_generator.Path.is_dir", return_value=False
    )

    config = Config(
        provider="openai",
        default_model="gpt-4o",
        api_key="fake",
        wpt_path=str(wpt_root),
        output_dir="",
        categories={},
        phase_model_mapping={},
    )

    context = WorkflowContext(
        feature_id="my-feature",
        spec_contents={"spec1": "fake spec"},
        metadata=None,
        audit_response="fake audit",
    )

    mock_ui = MagicMock()
    await generate_test_with_adk(
        suggestion_xml="<test_suggestion></test_suggestion>",
        root_name="my-feature-1",
        test_type_enum=WPTTestType.JAVASCRIPT,
        context=context,
        config=config,
        jinja_env=mock_jinja_env,
        ui=mock_ui,
    )

    # Assert that the 'openai/' prefix was added to the model string
    agent = mock_runner_cls.call_args.kwargs["agent"]
    assert agent.model == "openai/gpt-4o"


@pytest.mark.asyncio
@pytest.mark.parametrize("spec_length", [100, MAX_PROMPT_SPEC_CHARS + 1])
async def test_prompt_carries_what_agents_look_up(
    tmp_path: Path, mocker: MagicMock, spec_length: int
) -> None:
    """The prompt has the style guide, the target directory's files and the
    spec, unless it's too long, and no output directory of its own."""
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "existing.html").touch()
    runner = mocker.patch(
        "wptgen.agents.adk_test_generator.Runner"
    ).return_value
    runner.close = mocker.AsyncMock()
    prompts: list[str] = []

    async def mock_run_async(new_message: types.Content, **_: Any) -> Any:
        prompts.extend(part.text or "" for part in new_message.parts or [])
        yield Event(author="agent")

    runner.run_async = mock_run_async
    mocker.patch(
        "wptgen.agents.adk_test_generator.setup_adk_environment",
        return_value="gemini-mock",
    )

    await generate_test_with_adk(
        suggestion_xml="<test_plan_entry><target_directory>api"
        "</target_directory></test_plan_entry>",
        root_name="feat-1",
        test_type_enum=WPTTestType.JAVASCRIPT,
        context=WorkflowContext(spec_contents={"u": "s" * spec_length}),
        config=Config(
            provider="gemini",
            default_model="gemini-mock",
            api_key="fake",
            wpt_path=str(tmp_path),
            categories={},
            phase_model_mapping={},
        ),
        jinja_env=Environment(loader=FileSystemLoader(TEMPLATE_DIR)),
        ui=MagicMock(),
    )

    [prompt] = prompts
    assert "</wpt_style_guide>" in prompt
    assert '<directory_listing path="api">\nexisting.html\n' in prompt
    assert ('<spec_document url="u">' in prompt) is (spec_length == 100)
    assert "output directory" not in prompt.split("</wpt_style_guide>")[1]


def test_record_final_runs(
    tmp_path: Path, mocker: MockerFixture, mock_classify: MagicMock
) -> None:
    """The agent's last run and lint are reused unless a file changed."""
    root = tmp_path.resolve()
    mock_classify.return_value = {
        "a.html": "testharness",
        "b.html": "testharness",
        "m.html": "manual",
        "r.html": "support",
    }

    def run(path: str, status: str, changes: int) -> dict[str, Any]:
        return {
            "path": path,
            "attempt": 1,
            "status": status,
            "changes": changes,
            "duration": 1.0,
            "results": [
                {
                    "test": f"/{path}",
                    "status": "OK",
                    "subtests": [{"name": "s1", "status": status.upper()}],
                }
            ],
        }

    run_log = RunLog(
        runs=[
            run("a.html", "fail", 0),
            run("a.html", "pass", 1),
            run("b.html", "pass", 0),
        ],
        lints=[
            {
                "path": "a.html",
                "tool": "wpt_lint",
                "result": {"status": "success"},
                "changes": 1,
            }
        ],
        changes=1,
    )
    final_run = mocker.patch(
        "wptgen.agents.adk_test_generator.run_test_file",
        side_effect=OSError("no ./wpt"),
    )
    mocker.patch(
        "wptgen.agents.adk_test_generator.lint_file",
        return_value={"status": "failed", "lint_output": "b.html:3: tabs\n"},
    )
    mocker.patch(
        "wptgen.agents.adk_test_generator.lint_ext_file",
        return_value={"status": "success"},
    )
    context = WorkflowContext()

    _record_final_runs(
        [root / name for name in ("a.html", "b.html", "m.html", "r.html")],
        run_log,
        [{"path": "b.html", "subtest": "s1", "reason": "no support"}],
        context,
        MagicMock(skip_run=False),
        root,
        MagicMock(),
    )

    records = {Path(p).name: r for p, r in context.run_records.items()}
    assert set(records) == {"a.html", "b.html", "m.html"}
    assert records["a.html"]["final"]["started_by"] == "agent"
    assert records["a.html"]["final"]["status"] == "pass"
    assert [r["failing"] for r in records["a.html"]["agent_runs"]] == [
        ["s1: FAIL"],
        [],
    ]
    assert records["a.html"]["known_failures"] == []
    assert records["a.html"]["lint"]["wpt_lint"]["status"] == "clean"
    # b.html changed after its run, and its final run can't start.
    final_run.assert_called_once()
    assert records["b.html"]["final"] == {
        "status": "error",
        "error": "no ./wpt",
        "started_by": "wpt-gen",
    }
    assert records["b.html"]["known_failures"] == [
        {"subtest": "s1", "reason": "no support"}
    ]
    assert records["b.html"]["lint"]["wpt_lint"] == {
        "status": "findings",
        "output": ["b.html:3: tabs"],
        "started_by": "wpt-gen",
    }
    assert records["m.html"]["final"] == {
        "status": "not_run",
        "reason": "manual test",
    }


def test_record_final_runs_flags_unclassified_files(
    tmp_path: Path, mock_classify: MagicMock
) -> None:
    mock_classify.side_effect = WebFeaturesYmlError("no tools")
    context = WorkflowContext()
    path = tmp_path.resolve() / "a.html"
    ui = MagicMock()
    _record_final_runs(
        [path], RunLog(), [], context, MagicMock(), tmp_path.resolve(), ui
    )
    assert context.run_records[str(path)]["final"]["status"] == "error"
    ui.warning.assert_called_once()
