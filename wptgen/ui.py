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

"""Semantic UI interface and implementations for the WPT workflow."""

from __future__ import annotations

import difflib
import logging
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm
from rich.syntax import Syntax
from rich.table import Table

from wptgen.models import FLAGGED_RUN_STATUSES, is_flagged
from wptgen.utils import parse_multi_file_response

if TYPE_CHECKING:
    from wptgen.models import FeatureMetadata
    from wptgen.phases.report_render import RequirementAudit


def _run_label(final: dict[str, Any]) -> str:
    """Describes a generated test's final local run."""
    status = final.get("status")
    if status == "pass":
        return "passed"
    if status == "fail":
        return "assertions failed"
    if status == "error":
        return "harness error"
    reason = final.get("reason", "")
    return f"not run ({reason})"


def _needs_review(
    run_records: dict[str, dict[str, Any]], unreported_suggestions: list[str]
) -> list[str]:
    """Lists generated tests flagged by their final run or lint, with the
    agent's stated reasons, and suggestions whose agent never reported its
    files."""
    lines = []
    for path, record in run_records.items():
        if not is_flagged(record):
            continue
        final = record["final"]
        problems = []
        if final.get("status") in FLAGGED_RUN_STATUSES:
            problems.append(_run_label(final))
        for tool, lint in (record.get("lint") or {}).items():
            if lint["status"] == "findings":
                count = len(lint["findings"])
                problems.append(f"{count} {tool} finding(s)")
            elif lint["status"] == "error":
                problems.append(f"{tool} failed")
        line = f"{Path(path).name}: " + ", ".join(problems)
        reasons = []
        for failure in record["known_failures"]:
            subtest, reason = failure["subtest"], failure["reason"]
            reasons.append(f"{subtest} ({reason})")
        if reasons:
            line += "; the agent says these are browser bugs: " + "; ".join(
                reasons
            )
        lines.append(line)
    for description in unreported_suggestions:
        lines.append(
            f"No files reported for the suggestion: {description[:80]}"
        )
    return lines


class ProgressIndicator(Protocol):
    """Interface for updating a progress indicator."""

    def advance(self, amount: float = 1) -> None: ...

    def update(
        self, description: str | None = None, outstanding: int | None = None
    ) -> None: ...


class UIProvider(Protocol):
    """Semantic UI interface for the WPT generation workflow."""

    # Core interaction
    def status(self, message: str) -> AbstractContextManager[Any]: ...

    def progress_indicator(
        self, description: str, total: int
    ) -> AbstractContextManager[ProgressIndicator]: ...

    def confirm(self, question: str, default: bool = True) -> bool: ...

    def prompt(
        self,
        question: str,
        default: str = "",
        choices: list[str] | None = None,
    ) -> str: ...

    # Generic semantic messaging
    def print(self, message: Any = "", style: str | None = None) -> None: ...

    def stream_text(self, text: str) -> None: ...

    def info(self, message: str) -> None: ...

    def success(self, message: str) -> None: ...

    def warning(self, message: str) -> None: ...

    def error(self, message: str) -> None: ...

    def print_diff(
        self, old_text: str, new_text: str, file_path: str
    ) -> None: ...

    # Phase and lifecycle events
    def on_phase_start(
        self, phase_num: int, phase_name: str, model_info: str | None = None
    ) -> None: ...

    def on_phase_complete(self, phase_name: str) -> None: ...

    # Domain-specific reporting
    def report_metadata(self, metadata: FeatureMetadata) -> None: ...

    def report_configuration(self, config_data: dict[str, str]) -> None: ...

    def report_context_summary(
        self,
        spec_len: int,
        explainer_count: int | None = None,
        mdn_count: int | None = None,
        test_count: int | None = None,
        dep_count: int | None = None,
    ) -> None: ...

    def report_token_usage(
        self,
        phase_name: str,
        model: str,
        results: list[tuple[int, bool, str]],
        total_tokens: int,
        auto_confirmed: bool = False,
    ) -> None: ...

    def report_llm_response(self, response: str, task_name: str) -> None: ...

    def report_coverage_audit(
        self, audit_response: str | None = None
    ) -> None: ...

    def report_audit_worksheet(self, rows: list[RequirementAudit]) -> None: ...

    def report_test_suggestion(
        self,
        suggestion_index: int,
        title: str,
        description: str,
        test_type: str | None = None,
    ) -> None: ...

    def report_generation_start(self, count: int) -> None: ...

    def report_test_generated(
        self,
        root_name: str,
        success: bool,
        path: Path | None = None,
        fallback: bool = False,
    ) -> None: ...

    def report_generation_summary(
        self,
        generated_tests: list[tuple[Path, str, str]],
        run_records: dict[str, dict[str, Any]] | None = None,
        unreported_suggestions: list[str] | None = None,
    ) -> None: ...

    def report_findings_summary(
        self,
        doc_inputs_counts: dict[str, int],
        conformance_counts: dict[str, int] | None = None,
    ) -> None: ...

    def report_input_scope_summary(
        self,
        label: str,
        files_by_role: dict[str, int],
        total_bytes: int,
        approximate_tokens: int,
    ) -> None: ...

    def report_token_usage_actual(
        self,
        label: str,
        prompt_tokens: int,
        candidates_tokens: int,
        total_tokens: int,
    ) -> None: ...


class RichUIProvider:
    """Rich-based implementation of the UIProvider protocol."""

    def __init__(self, console: Console | None = None):
        self.console = console or Console()

    def status(self, message: str) -> AbstractContextManager[Any]:
        return self.console.status(message)

    def report_configuration(self, config_data: dict[str, str]) -> None:
        from rich.table import Table
        from rich.panel import Panel

        table = Table.grid(padding=(0, 2))  # Headless table for alignment
        table.add_column(style="bold")
        table.add_column(style="green")

        for key, val in config_data.items():
            table.add_row(f"{key}:", val)

        self.console.print(
            Panel(
                table,
                title="[bold]Configuration[/bold]",
                title_align="left",
                expand=False,
                border_style="bright_black",
            )
        )

    @contextmanager
    def progress_indicator(
        self, description: str, total: int
    ) -> Generator[ProgressIndicator, None, None]:
        """Provides a context manager for a progress indicator."""
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=self.console,
            transient=True,
        ) as progress:
            task_id = progress.add_task(description, total=total)

            class _Indicator:
                """Inner helper to advance and update the progress task."""

                def advance(self, amount: float = 1) -> None:
                    progress.advance(task_id, advance=amount)

                def update(
                    self,
                    description: str | None = None,
                    outstanding: int | None = None,
                ) -> None:
                    """Updates the description and outstanding count."""
                    kwargs: dict[str, Any] = {}
                    if description is not None:
                        if outstanding is not None:
                            kwargs["description"] = (
                                f"{description} ({outstanding} outstanding)"
                            )
                        else:
                            kwargs["description"] = description
                    progress.update(task_id, **kwargs)

            yield _Indicator()

    def confirm(self, question: str, default: bool = True) -> bool:
        return Confirm.ask(question, default=default)

    def prompt(
        self,
        question: str,
        default: str = "",
        choices: list[str] | None = None,
    ) -> str:
        from rich.prompt import Prompt

        return Prompt.ask(question, default=default, choices=choices)

    def print(self, message: Any = "", style: str | None = None) -> None:
        self.console.print(message, style=style)

    def stream_text(self, text: str) -> None:
        self.console.out(text, end="")

    def info(self, message: str) -> None:
        self.console.print(f"[blue]ℹ[/blue] {message}")

    def success(self, message: str) -> None:
        self.console.print(f"[bold green]✔[/bold green] {message}")

    def warning(self, message: str) -> None:
        self.console.print(f"[yellow]⚠[/yellow] {message}")

    def error(self, message: str) -> None:
        self.console.print(f"[bold red]✘[/bold red] {message}")

    def print_diff(self, old_text: str, new_text: str, file_path: str) -> None:
        """Displays a unified diff between two strings."""
        diff = list(
            difflib.unified_diff(
                old_text.splitlines(),
                new_text.splitlines(),
                fromfile=f"a/{file_path}",
                tofile=f"b/{file_path}",
                lineterm="",
            )
        )
        if diff:
            diff_text = "\n".join(diff)
            self.console.print(
                Syntax(diff_text, "diff", theme="monokai", line_numbers=False)
            )

    def on_phase_start(
        self, phase_num: int, phase_name: str, model_info: str | None = None
    ) -> None:
        self.console.print()
        self.console.rule(f"[bold cyan]Phase {phase_num}: {phase_name}")
        if model_info:
            self.console.print(f"[dim]Using model: {model_info}[/dim]")
        self.console.print()

    def on_phase_complete(self, phase_name: str) -> None:
        self.success(f"{phase_name} complete.")

    def report_metadata(self, metadata: FeatureMetadata) -> None:
        """Displays a panel with feature metadata."""
        metadata_table = Table(show_header=False, box=None, padding=(0, 2))
        metadata_table.add_row(
            "[bold]Web Feature Name:[/bold]", f"[cyan]{metadata.name}[/cyan]"
        )
        metadata_table.add_row(
            "[bold]Description:[/bold]", metadata.description
        )
        metadata_table.add_row(
            "[bold]Spec URL:[/bold]", f"[blue]{metadata.specs[0]}[/blue]"
        )

        if metadata.explainer_links:
            explainer_links = "\n".join(metadata.explainer_links)
            metadata_table.add_row(
                "[bold]Explainer URLs:[/bold]",
                f"[blue]{explainer_links}[/blue]",
            )

        self.console.print(
            Panel(
                metadata_table,
                title="[bold]Feature Metadata[/bold]",
                border_style="blue",
                expand=False,
            )
        )

    def report_context_summary(
        self,
        spec_len: int,
        explainer_count: int | None = None,
        mdn_count: int | None = None,
        test_count: int | None = None,
        dep_count: int | None = None,
    ) -> None:
        """Displays a summary of the gathered context."""
        parts = [f"{spec_len} chars of spec"]
        if explainer_count is not None:
            parts.append(f"{explainer_count} explainers")
        if mdn_count is not None:
            parts.append(f"{mdn_count} MDN pages")
        if test_count is not None:
            parts.append(f"{test_count} tests")
        if dep_count is not None:
            parts.append(f"{dep_count} dependency files")

        self.success(f'Context gathered: {", ".join(parts)}.')

    def report_token_usage(
        self,
        phase_name: str,
        model: str,
        results: list[tuple[int, bool, str]],
        total_tokens: int,
        auto_confirmed: bool = False,
    ) -> None:
        """Displays a summary of token usage for a phase."""
        table = Table(
            title=f"Token Usage Summary ({phase_name})",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("Task", style="dim")
        table.add_column("Model", style="blue")
        table.add_column("Tokens", justify="right", style="cyan")
        table.add_column("Status", justify="center")

        for tokens, limit_exceeded, name in results:
            status = (
                "[bold red]EXCEEDED[/bold red]"
                if limit_exceeded
                else "[bold green]OK[/bold green]"
            )
            table.add_row(name, model, str(tokens), status)

        self.console.print(table)
        if len(results) > 1:
            self.console.print(
                f"[bold]Total Estimated Tokens:[/bold] "
                f"[cyan]{total_tokens}[/cyan]"
            )

        if any(limit_exceeded for _, limit_exceeded, _ in results):
            self.console.print(
                "\n[bold red]Warning:[/bold red] One or more prompts exceed "
                "the model context limit!"
            )

        if auto_confirmed:
            self.console.print(
                "\n[yellow]Auto-confirming token usage (--yes-tokens).[/yellow]"
            )

    def report_llm_response(self, response: str, task_name: str) -> None:
        """Displays the raw LLM response with syntax highlighting."""
        # Determine syntax highlighting based on content (defaulting to xml).
        syntax_lexer = "xml"
        parsed_files = parse_multi_file_response(response)

        if parsed_files:
            suffix = parsed_files[0][0].lower()
            if suffix.endswith(".js"):
                syntax_lexer = "javascript"
            elif suffix.endswith(".html"):
                syntax_lexer = "html"
        else:
            # Fallback to current logic if no file tags found
            if "gen:" in task_name.lower() or "eval:" in task_name.lower():
                syntax_lexer = "html"

        syntax = Syntax(
            response,
            syntax_lexer,
            theme="monokai",
            line_numbers=True,
            word_wrap=True,
        )
        self.console.print(
            Panel(
                syntax,
                title=f"[bold]LLM Response: {task_name}[/bold]",
                border_style="cyan",
                expand=False,
            )
        )

    def report_coverage_audit(self, audit_response: str | None = None) -> None:
        """Displays the coverage audit report."""
        self.console.print()
        self.console.rule("[bold cyan]Coverage Audit Report")
        self.console.print()
        if audit_response:
            self.console.print(Markdown(audit_response))
            self.console.print()

    def report_audit_worksheet(self, rows: list[RequirementAudit]) -> None:
        """Displays a table of the coverage audit's verdicts."""
        table = Table(
            title="Coverage Audit Worksheet",
            show_header=True,
            header_style="bold cyan",
        )
        table.add_column("ID", style="dim")
        table.add_column("Requirement")
        table.add_column("Status", justify="center")

        for row in rows:
            if row.status == "UNCOVERED":
                status_display = "[bold red]✘ UNCOVERED[/bold red]"
            else:
                cited = " by " + ", ".join(row.tests) if row.tests else ""
                status_display = f"[green]✔ COVERED{cited}[/green]"
            table.add_row(row.id, row.text, status_display)

        self.console.print(table)
        self.console.print()

    def report_test_suggestion(
        self,
        suggestion_index: int,
        title: str,
        description: str,
        test_type: str | None = None,
    ) -> None:
        """Displays a panel with a single test suggestion."""
        # The text is spec and plan prose, which can contain brackets, such as
        # "[0, 1, -1]" or a suggested mapping, that rich reads as markup.
        content = f"[bold cyan]Description:[/bold cyan] {escape(description)}"
        if test_type:
            content += f"\n[bold cyan]Test Type:[/bold cyan] {test_type}"

        title_str = (
            f"[bold cyan] Test Suggestion #{suggestion_index}:[/bold cyan] "
            f"[white]{escape(title)}[/white]"
        )
        self.console.print(
            Panel(
                content,
                title=title_str,
                border_style="blue",
                expand=False,
            )
        )

    def report_generation_start(self, count: int) -> None:
        """Displays the start of the test generation phase."""
        self.console.print(f"\nGenerating [bold]{count}[/bold] tests...")

    def report_test_generated(
        self,
        root_name: str,
        success: bool,
        path: Path | None = None,
        fallback: bool = False,
    ) -> None:
        """Reports the successful or failed generation of a single test."""
        if success:
            path_str = str(path.absolute()) if path else ""
            if fallback:
                self.console.print(
                    f"[green]✔ Saved (fallback):[/green] {path_str}"
                )
            else:
                self.console.print(f"[green]✔ Saved:[/green] {path_str}")
        else:
            self.error(f"Failed to generate: {root_name}")

    def report_generation_summary(
        self,
        generated_tests: list[tuple[Path, str, str]],
        run_records: dict[str, dict[str, Any]] | None = None,
        unreported_suggestions: list[str] | None = None,
    ) -> None:
        """Displays a summary table of all generated tests and support files,
        each test's final local run, and what needs review."""
        run_records = run_records or {}
        if generated_tests:
            summary_table = Table(
                title="Generated Files Summary",
                show_header=True,
                header_style="bold green",
            )
            summary_table.add_column("File Name", style="cyan")
            summary_table.add_column("Full Path", style="dim")
            summary_table.add_column("Type", style="magenta")
            summary_table.add_column("Local Run")

            breakdown: dict[str, int] = {}
            for p, _content, _s_xml in generated_tests:
                file_type = "Core Test"
                if p.name == "WEB_FEATURES.yml":
                    file_type = "Config File"
                elif p.name.endswith(
                    ("-ref.html", "-ref.js", "-ref.any.js", "-ref.sub.html")
                ):
                    file_type = "Reference File"
                elif p.name.endswith((".headers", ".txt")):
                    file_type = "Support File"

                breakdown[file_type] = breakdown.get(file_type, 0) + 1
                record = run_records.get(str(p))
                summary_table.add_row(
                    p.name,
                    str(p.absolute()),
                    file_type,
                    _run_label(record["final"]) if record else "",
                )

            self.console.print()
            self.console.print(summary_table)

            self.console.print("[bold cyan]Breakdown:[/bold cyan]")
            for category, count in breakdown.items():
                self.console.print(f"  - {category}: {count}")

            self.success(
                f"{len(generated_tests)} files created or updated successfully."
            )
        else:
            self.error("No files were successfully created.")

        review = _needs_review(run_records, unreported_suggestions or [])
        if review:
            self.console.print("[bold yellow]Needs review:[/bold yellow]")
            for line in review:
                self.console.print(f"  - {line}")

    def report_findings_summary(
        self,
        doc_inputs_counts: dict[str, int],
        conformance_counts: dict[str, int] | None = None,
    ) -> None:
        """Displays a summary count of evaluator findings by severity."""

        all_rows = [
            ("error", "✘", "bold red"),
            ("warn", "⚠", "yellow"),
            ("info", "ℹ", "blue"),
            ("nit", "•", "dim"),
        ]

        def _print_section(
            label: str,
            counts: dict[str, int],
            severities: tuple[str, ...],
        ) -> None:
            self.console.print(f"[bold]{label}:[/bold]")
            if sum(counts.get(s, 0) for s in severities) == 0:
                self.console.print("  [blue]ℹ No findings raised.[/blue]")
                return
            for key, glyph, style in all_rows:
                if key not in severities:
                    continue
                n = counts.get(key, 0)
                plural = "s" if n != 1 else ""
                self.console.print(
                    f"  [{style}]{glyph} {n} {key}{plural}[/{style}]"
                )

        self.console.print()
        _print_section(
            "WPT Documentation Findings",
            doc_inputs_counts,
            ("error", "warn", "info", "nit"),
        )
        if conformance_counts is not None:
            self.console.print()
            _print_section(
                "Spec Conformance Findings",
                conformance_counts,
                ("error", "warn"),
            )

    def report_input_scope_summary(
        self,
        label: str,
        files_by_role: dict[str, int],
        total_bytes: int,
        approximate_tokens: int,
    ) -> None:
        """Displays a one-line summary of what the agent read for a pass."""
        role_parts = [
            f'{count} {role}{"s" if count != 1 else ""}'
            for role, count in files_by_role.items()
            if count > 0
        ]
        size_part = f"{total_bytes:,} bytes, ~{approximate_tokens:,} tokens"
        body = ", ".join(role_parts) if role_parts else "no files read"
        self.success(f"{label} input scope: {body} ({size_part}).")

    def report_token_usage_actual(
        self,
        label: str,
        prompt_tokens: int,
        candidates_tokens: int,
        total_tokens: int,
    ) -> None:
        """Displays a one-line summary of actual token spend for a pass."""
        self.success(
            f"{label} token usage: "
            f"{prompt_tokens:,} input + {candidates_tokens:,} output "
            f"= {total_tokens:,} total."
        )


logger = logging.getLogger("wptgen")


class LoggingUIProvider:
    """Non-interactive implementation of the UIProvider protocol that pipes
    semantic UI events to standard Python logs.
    """

    @contextmanager
    def status(self, message: str) -> Generator[Any, None, None]:
        """Provides a context manager for a status message."""
        logger.info(f"Starting: {message}")
        try:
            yield
        finally:
            logger.info(f"Completed: {message}")

    @contextmanager
    def progress_indicator(
        self, description: str, total: int
    ) -> Generator[ProgressIndicator, None, None]:
        """Provides a context manager for a progress indicator."""
        logger.info(f"Progress Track started: {description} (Total: {total})")

        class PassiveIndicator:

            def advance(self, amount: float = 1) -> None:
                pass

            def update(
                self,
                description: str | None = None,
                outstanding: int | None = None,
            ) -> None:
                pass

        yield PassiveIndicator()

    def confirm(self, question: str, default: bool = True) -> bool:
        """Prompts the user for confirmation."""
        logger.info(f"Auto-confirming: {question} -> {default}")
        return default

    def prompt(
        self,
        question: str,
        default: str = "",
        choices: list[str] | None = None,
    ) -> str:
        """Prompts the user for a string input."""
        logger.info(f"Auto-prompting: {question} -> {default}")
        return default

    def print(self, message: Any = "", style: str | None = None) -> None:
        """Prints a message."""
        logger.info(str(message))

    def stream_text(self, text: str) -> None:
        """Streams text."""
        logger.info(text)

    def info(self, message: str) -> None:
        """Logs an info message."""
        logger.info(message)

    def success(self, message: str) -> None:
        """Logs a success message."""
        logger.info(f"SUCCESS: {message}")

    def warning(self, message: str) -> None:
        """Logs a warning message."""
        logger.warning(message)

    def error(self, message: str) -> None:
        """Logs an error message."""
        logger.error(message)

    def print_diff(self, old_text: str, new_text: str, file_path: str) -> None:
        """Displays a unified diff between two strings."""
        logger.info(f"Diff for {file_path}")

    def on_phase_start(
        self, phase_num: int, phase_name: str, model_info: str | None = None
    ) -> None:
        """Logs the start of a phase."""
        logger.info(f"--- Phase {phase_num}: {phase_name} ---")
        if model_info:
            logger.info(f"Using model: {model_info}")

    def on_phase_complete(self, phase_name: str) -> None:
        """Logs the completion of a phase."""
        logger.info(f"Phase complete: {phase_name}")

    def report_metadata(self, metadata: FeatureMetadata) -> None:
        """Displays a panel with feature metadata."""
        logger.info(f"Feature Metadata: {metadata.name}")
        logger.info(f"Description: {metadata.description}")
        if metadata.specs:
            logger.info(f"Spec URL: {metadata.specs[0]}")

    def report_configuration(self, config_data: dict[str, str]) -> None:
        """Displays the currently resolved configuration."""
        logger.info("Configuration:")
        for k, v in config_data.items():
            logger.info(f"  {k}: {v}")

    def report_context_summary(
        self,
        spec_len: int,
        explainer_count: int | None = None,
        mdn_count: int | None = None,
        test_count: int | None = None,
        dep_count: int | None = None,
    ) -> None:
        """Displays a summary of the gathered context."""
        parts = [f"{spec_len} chars of spec"]
        if explainer_count is not None:
            parts.append(f"{explainer_count} explainers")
        if mdn_count is not None:
            parts.append(f"{mdn_count} MDN pages")
        if test_count is not None:
            parts.append(f"{test_count} tests")
        if dep_count is not None:
            parts.append(f"{dep_count} dependency files")
        logger.info(f'Context gathered: {", ".join(parts)}.')

    def report_token_usage(
        self,
        phase_name: str,
        model: str,
        results: list[tuple[int, bool, str]],
        total_tokens: int,
        auto_confirmed: bool = False,
    ) -> None:
        """Displays a summary of token usage for a phase."""
        logger.info(f"Token Usage Summary ({phase_name}) - Model: {model}")
        for tokens, limit_exceeded, name in results:
            status = "EXCEEDED" if limit_exceeded else "OK"
            logger.info(f"  Task: {name} | Tokens: {tokens} | Status: {status}")
        logger.info(f"Total Estimated Tokens: {total_tokens}")

    def report_llm_response(self, response: str, task_name: str) -> None:
        """Displays the raw LLM response."""
        logger.info(f"LLM Response for {task_name}")

    def report_coverage_audit(self, audit_response: str | None = None) -> None:
        """Displays the coverage audit report."""
        logger.info("Coverage Audit Report")
        if audit_response:
            logger.info(audit_response)

    def report_audit_worksheet(self, rows: list[RequirementAudit]) -> None:
        """Logs the coverage audit's verdicts."""
        logger.info("Coverage Audit Worksheet:")
        for row in rows:
            cited = " by " + ", ".join(row.tests) if row.tests else ""
            logger.info(f"{row.id}: {row.text} -> {row.status}{cited}")

    def report_test_suggestion(
        self,
        suggestion_index: int,
        title: str,
        description: str,
        test_type: str | None = None,
    ) -> None:
        """Displays a panel with a single test suggestion."""
        logger.info(f"Test Suggestion #{suggestion_index}: {title}")
        logger.info(f"  Description: {description}")
        if test_type:
            logger.info(f"  Test Type: {test_type}")

    def report_generation_start(self, count: int) -> None:
        """Displays the start of the test generation phase."""
        logger.info(f"Generating {count} tests...")

    def report_test_generated(
        self,
        root_name: str,
        success: bool,
        path: Path | None = None,
        fallback: bool = False,
    ) -> None:
        """Reports the successful or failed generation of a single test."""
        if success:
            path_str = str(path) if path else ""
            logger.info(f"SUCCESS: Generated test saved to {path_str}")
        else:
            logger.error(f"FAILED: Test generation failed for {root_name}")

    def report_generation_summary(
        self,
        generated_tests: list[tuple[Path, str, str]],
        run_records: dict[str, dict[str, Any]] | None = None,
        unreported_suggestions: list[str] | None = None,
    ) -> None:
        """Logs the number of generated files and what needs review."""
        logger.info(f"Generated {len(generated_tests)} tests.")
        for line in _needs_review(
            run_records or {}, unreported_suggestions or []
        ):
            logger.warning(f"Needs review: {line}")

    def report_findings_summary(
        self,
        doc_inputs_counts: dict[str, int],
        conformance_counts: dict[str, int] | None = None,
    ) -> None:
        """Logs a summary count of evaluator findings by severity."""

        def _log_section(
            label: str,
            counts: dict[str, int],
            severities: tuple[str, ...],
        ) -> None:
            if sum(counts.get(s, 0) for s in severities) == 0:
                logger.info(f"{label}: no findings raised.")
                return
            parts = [f"{counts.get(k, 0)} {k}" for k in severities]
            logger.info(f'{label}: {", ".join(parts)}.')

        _log_section(
            "WPT Documentation Findings",
            doc_inputs_counts,
            ("error", "warn", "info", "nit"),
        )
        if conformance_counts is not None:
            _log_section(
                "Spec Conformance Findings",
                conformance_counts,
                ("error", "warn"),
            )

    def report_input_scope_summary(
        self,
        label: str,
        files_by_role: dict[str, int],
        total_bytes: int,
        approximate_tokens: int,
    ) -> None:
        """Logs a one-line summary of what the agent read for a pass."""
        role_parts = [
            f"{count} {role}"
            for role, count in files_by_role.items()
            if count > 0
        ]
        body = ", ".join(role_parts) if role_parts else "no files read"
        logger.info(
            f"{label} input scope: {body} "
            f"({total_bytes} bytes, ~{approximate_tokens} tokens)."
        )

    def report_token_usage_actual(
        self,
        label: str,
        prompt_tokens: int,
        candidates_tokens: int,
        total_tokens: int,
    ) -> None:
        """Logs a one-line summary of actual token spend for a pass."""
        logger.info(
            f"{label} token usage: "
            f"{prompt_tokens} input + {candidates_tokens} output "
            f"= {total_tokens} total."
        )
