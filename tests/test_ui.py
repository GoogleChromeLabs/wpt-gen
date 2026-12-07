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

"""Tests for ui.py."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

from wptgen.models import FeatureMetadata
from wptgen.phases.report_render import RequirementAudit
from wptgen.ui import RichUIProvider


@pytest.fixture
def mock_console() -> MagicMock:
    """Fixture that provides a mocked rich console."""
    return MagicMock()


@pytest.fixture
def ui(mock_console: MagicMock) -> RichUIProvider:
    """Fixture that provides a RichUIProvider initialized with a mocked
    console.
    """
    return RichUIProvider(console=mock_console)


def test_print(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test that the print method correctly delegates to the rich console."""
    ui.print("test message", style="bold red")
    mock_console.print.assert_called_once_with("test message", style="bold red")


def test_status(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test that the status method correctly delegates to the rich console."""
    ui.status("loading...")
    mock_console.status.assert_called_once_with("loading...")


def test_confirm(mocker: MockerFixture, ui: RichUIProvider) -> None:
    """Test that the confirm method correctly uses rich.prompt.Confirm.ask."""
    mock_ask = mocker.patch("wptgen.ui.Confirm.ask")
    mock_ask.return_value = True
    result = ui.confirm("Are you sure?")
    assert result is True
    mock_ask.assert_called_once_with("Are you sure?", default=True)


def test_prompt_with_choices(mocker: MockerFixture, ui: RichUIProvider) -> None:
    """Test that the prompt method forwards choices correctly."""
    mock_ask = mocker.patch("rich.prompt.Prompt.ask")
    mock_ask.return_value = "gemini"
    result = ui.prompt(
        "Preferred LLM Provider", default="gemini", choices=["gemini", "openai"]
    )
    assert result == "gemini"
    mock_ask.assert_called_once_with(
        "Preferred LLM Provider", default="gemini", choices=["gemini", "openai"]
    )


def test_info(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test the info semantic method."""
    ui.info("info message")
    mock_console.print.assert_called_once_with("[blue]ℹ[/blue] info message")


def test_success(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test the success semantic method."""
    ui.success("success message")
    mock_console.print.assert_called_once_with(
        "[bold green]✔[/bold green] success message"
    )


def test_warning(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test the warning semantic method."""
    ui.warning("warning message")
    mock_console.print.assert_called_once_with(
        "[yellow]⚠[/yellow] warning message"
    )


def test_error(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test the error semantic method."""
    ui.error("error message")
    mock_console.print.assert_called_once_with(
        "[bold red]✘[/bold red] error message"
    )


def test_on_phase_start(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test on_phase_start semantic method."""
    ui.on_phase_start(1, "Test Phase")
    mock_console.rule.assert_called_once_with("[bold cyan]Phase 1: Test Phase")


def test_report_metadata(ui: RichUIProvider, mock_console: MagicMock) -> None:
    """Test report_metadata semantic method."""
    metadata = FeatureMetadata(
        "Feat", "Desc", ["http://spec"], explainer_links=["http://explainer"]
    )
    ui.report_metadata(metadata)
    mock_console.print.assert_called_once()
    args, _ = mock_console.print.call_args
    panel = args[0]
    assert panel.title == "[bold]Feature Metadata[/bold]"


def test_report_token_usage(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_token_usage semantic method."""
    ui.report_token_usage("Phase", "Model", [(100, False, "Task")], 100)
    mock_console.print.assert_called_once()


def test_report_llm_response_js_suffix(
    mocker: MockerFixture, ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_llm_response uses 'javascript' lexer when a .js file is
    generated.
    """
    mock_syntax = mocker.patch("wptgen.ui.Syntax")
    response = "[FILE_1: test.any.js]\nconsole.log('test');\n[/FILE_1]"
    ui.report_llm_response(response, "Task")
    mock_syntax.assert_called_once()
    args, kwargs = mock_syntax.call_args
    assert args[0] == response
    assert args[1] == "javascript"
    mock_console.print.assert_called_once()


def test_report_llm_response_html_suffix(
    mocker: MockerFixture, ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_llm_response uses 'html' lexer when a .html file is
    generated.
    """
    mock_syntax = mocker.patch("wptgen.ui.Syntax")
    response = "[FILE_1: test.html]\n<div></div>\n[/FILE_1]"
    ui.report_llm_response(response, "Task")
    mock_syntax.assert_called_once()
    assert mock_syntax.call_args[0][1] == "html"
    mock_console.print.assert_called_once()


def test_report_llm_response_fallback_gen(
    mocker: MockerFixture, ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_llm_response falls back to 'html' if task_name contains
    'gen:' and no files are found.
    """
    mock_syntax = mocker.patch("wptgen.ui.Syntax")
    response = "Some standard markdown response"
    ui.report_llm_response(response, "Gen: phase")
    mock_syntax.assert_called_once()
    assert mock_syntax.call_args[0][1] == "html"


def test_report_llm_response_fallback_eval(
    mocker: MockerFixture, ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_llm_response falls back to 'html' if task_name contains
    'eval:' and no files are found.
    """
    mock_syntax = mocker.patch("wptgen.ui.Syntax")
    response = "Some standard markdown response"
    ui.report_llm_response(response, "Eval: phase")
    mock_syntax.assert_called_once()
    assert mock_syntax.call_args[0][1] == "html"


def test_report_llm_response_fallback_default(
    mocker: MockerFixture, ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_llm_response falls back to 'xml' default if no files and
    not gen/eval task.
    """
    mock_syntax = mocker.patch("wptgen.ui.Syntax")
    response = "Some standard markdown response"
    ui.report_llm_response(response, "Audit Phase")
    mock_syntax.assert_called_once()
    assert mock_syntax.call_args[0][1] == "xml"


def test_report_coverage_audit(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_coverage_audit semantic method."""
    ui.report_coverage_audit("audit response")
    # Rule + Print
    assert mock_console.rule.call_count == 1


def test_report_audit_worksheet(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_audit_worksheet semantic method."""
    ui.report_audit_worksheet([RequirementAudit("R1", "C", "Req", "UNCOVERED")])
    # Table + Print newline
    assert mock_console.print.call_count == 2


def test_report_test_suggestion(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_test_suggestion semantic method. Brackets in the text are
    shown, not read as markup."""
    ui.report_test_suggestion(1, "Title", "Mapping: [feat, other].", "Type")
    mock_console.print.assert_called_once()
    panel = mock_console.print.call_args.args[0]
    assert "\\[feat, other]" in panel.renderable


def test_report_generation_summary(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_generation_summary semantic method."""
    ui.report_generation_summary([(Path("p"), "c", "s")])
    # Newline + Table + Breakdown Title + Breakdown Item + Success message
    assert mock_console.print.call_count == 5


def test_report_generation_summary_needs_review(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Flagged runs and silent agents are listed with the agent's reasons."""
    ui.report_generation_summary(
        [(Path("/wpt/a.html"), "c", "s"), (Path("/wpt/b.html"), "c", "s")],
        {
            "/wpt/a.html": {"final": {"status": "pass"}, "known_failures": []},
            "/wpt/c.html": {
                "final": {"status": "pass"},
                "known_failures": [],
                "lint": {"wpt_lint": {"status": "findings", "findings": ["x"]}},
            },
            "/wpt/b.html": {
                "final": {"status": "fail"},
                "known_failures": [{"subtest": "s1", "reason": "no support"}],
            },
        },
        ["D2"],
    )
    printed = [
        str(c.args[0]) for c in mock_console.print.call_args_list if c.args
    ]
    assert (
        "  - b.html: assertions failed; the agent says these are browser "
        "bugs: s1 (no support)"
    ) in printed
    assert "  - c.html: 1 wpt_lint finding(s)" in printed
    assert "  - No files reported for the suggestion: D2" in printed
    assert not any(
        "a.html" in line for line in printed if line.startswith("  -")
    )


def test_report_findings_summary(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_findings_summary semantic method."""
    ui.report_findings_summary(
        doc_inputs_counts={"error": 1, "warn": 2, "info": 0, "nit": 0},
        conformance_counts={"error": 0, "warn": 1, "info": 0, "nit": 0},
    )
    # 2 blank-line separators + 2 section headers
    # + 4 severity rows (documentation) + 2 severity rows (conformance)
    assert mock_console.print.call_count == 10


def test_report_input_scope_summary(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_input_scope_summary semantic method."""
    ui.report_input_scope_summary(
        label="Documentation",
        files_by_role={"skill": 1, "rules": 1, "test": 1},
        total_bytes=28_413,
        approximate_tokens=7_103,
    )
    mock_console.print.assert_called_once()


def test_report_token_usage_actual(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_token_usage_actual semantic method."""
    ui.report_token_usage_actual(
        label="Documentation",
        prompt_tokens=12_345,
        candidates_tokens=2_108,
        total_tokens=14_453,
    )
    mock_console.print.assert_called_once()


def test_progress_indicator(mocker: MockerFixture, ui: RichUIProvider) -> None:
    """Test that progress_indicator correctly uses rich.progress.Progress."""
    mock_progress_class = mocker.patch("wptgen.ui.Progress")
    mock_progress = mock_progress_class.return_value.__enter__.return_value
    mock_progress.add_task.return_value = "task_1"

    with ui.progress_indicator("Testing...", total=10) as indicator:
        indicator.advance(2)
        indicator.update(description="Updated", outstanding=8)

    mock_progress_class.assert_called_once()
    mock_progress.add_task.assert_called_once_with("Testing...", total=10)
    mock_progress.advance.assert_called_once_with("task_1", advance=2)
    mock_progress.update.assert_called_once_with(
        "task_1", description="Updated (8 outstanding)"
    )


def test_stream_text(ui: RichUIProvider, mock_console: MagicMock) -> None:
    ui.stream_text("test")
    mock_console.out.assert_called_once_with("test", end="")


def test_print_diff(
    ui: RichUIProvider, mock_console: MagicMock, mocker: MockerFixture
) -> None:
    mock_syntax = mocker.patch("wptgen.ui.Syntax")
    ui.print_diff("old\n", "new\n", "file.txt")
    mock_syntax.assert_called_once()
    mock_console.print.assert_called_once()


def test_print_diff_empty(
    ui: RichUIProvider, mock_console: MagicMock, mocker: MockerFixture
) -> None:
    mock_syntax = mocker.patch("wptgen.ui.Syntax")
    ui.print_diff("same\n", "same\n", "file.txt")
    mock_syntax.assert_not_called()
    mock_console.print.assert_not_called()


def test_on_phase_complete(ui: RichUIProvider, mock_console: MagicMock) -> None:
    ui.on_phase_complete("Phase 1")
    mock_console.print.assert_called_once_with(
        "[bold green]✔[/bold green] Phase 1 complete."
    )


def test_report_context_summary_chromestatus(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_context_summary with arguments for ChromeStatus."""
    ui.report_context_summary(spec_len=1000, explainer_count=1, test_count=5)
    msg = (
        "[bold green]✔[/bold green] Context gathered: 1000 chars of spec, "
        "1 explainers, 5 tests."
    )
    mock_console.print.assert_called_once_with(msg)


def test_report_context_summary_generate(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    """Test report_context_summary with arguments for web feature command."""
    ui.report_context_summary(
        spec_len=5000, mdn_count=2, test_count=10, dep_count=3
    )
    msg = (
        "[bold green]✔[/bold green] Context gathered: 5000 chars of spec, "
        "2 MDN pages, 10 tests, 3 dependency files."
    )
    mock_console.print.assert_called_once_with(msg)


def test_report_token_usage_warnings(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_token_usage("Phase", "Model", [(100, True, "Task")], 100)
    assert mock_console.print.call_count == 2


def test_report_token_usage_auto_confirm(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_token_usage(
        "Phase", "Model", [(100, False, "Task")], 100, auto_confirmed=True
    )
    assert mock_console.print.call_count == 2


def test_report_audit_worksheet_covered(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_audit_worksheet(
        [RequirementAudit("R1", "C", "Req", "COVERED", ["file.html"])]
    )
    assert mock_console.print.call_count == 2


def test_report_generation_start(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_generation_start(5)
    mock_console.print.assert_called_once_with(
        "\nGenerating [bold]5[/bold] tests..."
    )


def test_report_test_generated_success(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_test_generated("test", True, Path("/tmp/test.html"))
    mock_console.print.assert_called_once()


def test_report_test_generated_success_fallback(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_test_generated(
        "test", True, Path("/tmp/test.html"), fallback=True
    )
    mock_console.print.assert_called_once()


def test_report_test_generated_fail(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_test_generated("test", False)
    mock_console.print.assert_called_once_with(
        "[bold red]✘[/bold red] Failed to generate: test"
    )


def test_report_generation_summary_empty(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_generation_summary([])
    mock_console.print.assert_called_once_with(
        "[bold red]✘[/bold red] No files were successfully created."
    )


def test_progress_indicator_no_outstanding(
    mocker: MockerFixture, ui: RichUIProvider
) -> None:
    mock_progress_class = mocker.patch("wptgen.ui.Progress")
    mock_progress = mock_progress_class.return_value.__enter__.return_value
    mock_progress.add_task.return_value = "task_1"

    with ui.progress_indicator("Testing...", total=10) as indicator:
        indicator.update(description="Updated")

    mock_progress.update.assert_called_once_with(
        "task_1", description="Updated"
    )


def test_report_token_usage_multiple(
    ui: RichUIProvider, mock_console: MagicMock
) -> None:
    ui.report_token_usage(
        "Phase", "Model", [(100, False, "Task"), (200, False, "Task2")], 300
    )
    assert mock_console.print.call_count == 2
