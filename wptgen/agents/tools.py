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

"""Tool suite for ADK agents to interact with the WPT repository."""

import itertools
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.adk.tools.function_tool import FunctionTool

from wptgen.config import WptCommands, expand_command
from wptgen.context import fetch_and_extract_text, find_feature_tests
from wptgen.lint_ext import check_file as run_lint_ext_checks
from wptgen.ui import UIProvider
from wptgen.web_features_manifest import WebFeaturesManifestError

BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".7z",
    ".pyc",
    ".pyo",
    ".wasm",
    ".so",
    ".dll",
    ".exe",
    ".bin",
    ".db",
    ".sqlite",
    ".sqlite3",
}

BANNED_PATH_COMPONENTS = {
    ".git",
    ".env",
    ".gemini",
    "__pycache__",
    ".pytest_cache",
}


def _parse_test_results(log_path: str) -> dict[str, str]:
    """Parses JSON log output to extract failing test IDs and error messages."""
    failing_tests: dict[str, str] = {}
    if not os.path.exists(log_path):
        return failing_tests

    test_messages: dict[str, list[str]] = {}
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                test_id = event.get("test")
                if not test_id:
                    continue

                if test_id not in test_messages:
                    test_messages[test_id] = []

                action = event.get("action")
                status = event.get("status")

                if action == "test_status":
                    if status in (
                        "FAIL",
                        "ERROR",
                        "TIMEOUT",
                        "CRASH",
                        "PRECONDITION_FAILED",
                        "NOTRUN",
                    ):
                        subtest_name = event.get("subtest", "unknown")
                        msg = event.get("message", "No message")
                        test_messages[test_id].append(
                            f"Subtest '{subtest_name}': {status} - {msg}"
                        )
                elif action == "test_end":
                    if status in (
                        "FAIL",
                        "ERROR",
                        "TIMEOUT",
                        "CRASH",
                        "PRECONDITION_FAILED",
                    ):
                        msg = (
                            event.get("message")
                            or event.get("expected")
                            or f"Overall test {status}"
                        )
                        test_messages[test_id].insert(
                            0, f"Test: {status} - {msg}"
                        )
            except json.JSONDecodeError:
                pass

    for test_id, messages in test_messages.items():
        if messages:
            failing_tests[test_id] = "\n".join(messages)

    return failing_tests


def _log_status(log_path: str) -> str | None:
    """Sums up a raw log: `pass`, `fail`, `error`, `skip` if every test was
    skipped, or None if it has no tests.

    Runners exit 0 when failures match their expected results, such as
    Chromium's `-expected.txt` baselines, so only the log says what failed.
    A test that ran more than once, as when a runner retries failures, is
    judged by its worst run.
    """
    # Each run of a test: its harness status, then its subtests' statuses.
    runs: dict[str, list[list[str | None]]] = {}
    if not os.path.exists(log_path):
        return None
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            test_id = event.get("test")
            action = event.get("action")
            if not test_id or action not in (
                "test_start",
                "test_status",
                "test_end",
            ):
                continue
            test_runs = runs.setdefault(test_id, [])
            if action == "test_start" or not test_runs:
                test_runs.append([None])
            if action == "test_status":
                test_runs[-1].append(event.get("status"))
            elif action == "test_end":
                test_runs[-1][0] = event.get("status")
    if not runs:
        return None
    all_runs = [run for test_runs in runs.values() for run in test_runs]
    if all(run[0] == "SKIP" for run in all_runs):
        return "skip"
    all_statuses = [s for run in all_runs for s in run]
    if any(
        s in ("ERROR", "TIMEOUT", "CRASH", "NOTRUN", None) for s in all_statuses
    ):
        return "error"
    if any(s in ("FAIL", "PRECONDITION_FAILED") for s in all_statuses):
        return "fail"
    return "pass"


WPT_GREP_TIMEOUT_SECONDS = 15
MAX_FILE_READ_BYTES = 5 * 1024 * 1024  # 5MB
MAX_FILE_WRITE_BYTES = 5 * 1024 * 1024  # 5MB


def _command_values(wpt_path: Path, rel_path: str) -> dict[str, str]:
    """The placeholders a configured test or lint command may use."""
    root = wpt_path.resolve()
    return {
        "wpt_path": str(root),
        "test_path": rel_path,
        "abs_test_path": str(root / rel_path),
    }


def _validate_safe_path(target_path: Path, wpt_root: Path) -> Path:
    """Validates that a target path resolves to within the WPT root directory.

    Args:
        target_path: The requested path to validate.
        wpt_root: The root WPT directory.

    Returns:
        The fully resolved path.

    Raises:
        ValueError: If the path attempts to break out of the WPT root.
    """
    if not target_path.is_absolute():
        target_path = wpt_root / target_path
    resolved_target = target_path.resolve()
    resolved_root = wpt_root.resolve()

    # Try to calculate relative path. If it raises ValueError, it's outside.
    try:
        rel_path = resolved_target.relative_to(resolved_root)
    except ValueError as e:
        raise ValueError(
            f"Path '{target_path}' is outside the designated WPT repository "
            "root."
        ) from e

    # Enforce explicit deny-list for internal/sensitive files
    if any(part in BANNED_PATH_COMPONENTS for part in rel_path.parts):
        raise ValueError(
            f"Access to internal or sensitive repository path '{target_path}' "
            "is strictly prohibited."
        )

    return resolved_target


@dataclass
class RunLog:
    """The test runs and lints started through the agent's tools.

    `changes` counts the file changes made through the tools so far. Each run
    and lint records the count when it started, so one is known to match the
    files on disk if nothing changed after it.
    """

    runs: list[dict[str, Any]] = field(default_factory=list)
    lints: list[dict[str, Any]] = field(default_factory=list)
    changes: int = 0


def _read_run_results(
    log_path: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Reads the run info and each test's results from a raw log.

    A test that ran more than once has a result for each run.
    """
    run_info: dict[str, Any] = {}
    results: list[dict[str, Any]] = []
    latest: dict[str, dict[str, Any]] = {}
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            action = event.get("action")
            if action == "suite_start":
                run_info = event.get("run_info") or {}
            test_id = event.get("test")
            if not test_id or action not in (
                "test_start",
                "test_status",
                "test_end",
            ):
                continue
            if action == "test_start" or test_id not in latest:
                latest[test_id] = {
                    "test": test_id,
                    "status": None,
                    "message": None,
                    "subtests": [],
                }
                results.append(latest[test_id])
            outcome = {
                "status": event.get("status"),
                "message": event.get("message"),
            }
            if action == "test_status":
                latest[test_id]["subtests"].append(
                    {"name": event.get("subtest"), **outcome}
                )
            elif action == "test_end":
                latest[test_id].update(outcome)
    return run_info, results


def run_test_file(
    wpt_path: Path,
    rel_path: str,
    browser: str,
    channel: str,
    ui: UIProvider,
    commands: WptCommands,
    headless: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Runs one test file with `./wpt run` or the configured test command.

    Args:
        wpt_path: The root directory of the WPT repository.
        rel_path: The test's path from the repository root.
        browser: The browser to use for testing.
        channel: The browser channel.
        ui: The UIProvider instance for printing output to the terminal.
        commands: The configured test command and timeout, if any.
        headless: Set False to run tests with a visible browser UI.

    Returns:
        The result for the agent (`status`, failing tests and logs), and a
        record of the run: the browser and its version, the overall status
        (`pass`, `fail` for failed assertions, or `error`), each test's and
        subtest's result, and how long it took.
    """
    # A configured command picks its own browser, so only its log says which.
    record: dict[str, Any] = {
        "path": rel_path,
        "browser": None if commands.test_command else browser,
        "channel": None if commands.test_command else channel,
        "browser_version": None,
        "status": "error",
        "results": [],
    }
    start = time.monotonic()
    result = _run_test_command(
        wpt_path, rel_path, browser, channel, ui, commands, headless, record
    )
    record["duration"] = round(time.monotonic() - start, 1)
    if result["status"] == "error":
        record["error"] = result["error"]
    return result, record


def _run_test_command(
    wpt_path: Path,
    rel_path: str,
    browser: str,
    channel: str,
    ui: UIProvider,
    commands: WptCommands,
    headless: bool,
    record: dict[str, Any],
) -> dict[str, Any]:
    """Runs the test for `run_test_file`, and adds what its raw log says to
    `record`."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        log_path = f.name

    try:
        if commands.test_command:
            cmd = expand_command(
                commands.test_command,
                {
                    **_command_values(wpt_path, rel_path),
                    "log_path": log_path,
                },
            )
            cwd = commands.cwd
        else:
            # Nobody sees a prompt to install a missing WebDriver,
            # so --yes installs it.
            cmd = [
                "./wpt",
                "run",
                "--yes",
                "--channel",
                channel,
            ]
            if headless:
                cmd.append("--headless")
            cmd.extend(
                [
                    "--log-raw",
                    log_path,
                    browser,
                    f"./{rel_path}",
                ]
            )
            cwd = str(wpt_path)

        try:
            result = subprocess.run(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=commands.test_timeout,
            )
        except subprocess.TimeoutExpired as e:
            partial_stdout = (
                e.stdout.decode("utf-8")
                if isinstance(e.stdout, bytes)
                else (e.stdout or "")
            )
            partial_stderr = (
                e.stderr.decode("utf-8")
                if isinstance(e.stderr, bytes)
                else (e.stderr or "")
            )
            if partial_stdout:
                ui.stream_text(partial_stdout)
            if partial_stderr:
                ui.stream_text(partial_stderr)
            output_log = f"{partial_stdout}\n{partial_stderr}".strip()
            return {
                "status": "error",
                "error": f"Command timed out after {e.timeout} s.",
                "output": output_log,
            }

        if result.stdout:
            ui.stream_text(result.stdout)
        if result.stderr:
            ui.stream_text(result.stderr)

        output_log = f"{result.stdout}\n{result.stderr}".strip()

        # The exit code only shows whether the runner crashed.
        status = _log_status(log_path)
        run_info, record["results"] = _read_run_results(log_path)
        record["browser"] = record["browser"] or run_info.get("product")
        record["channel"] = record["channel"] or run_info.get("browser_channel")
        record["browser_version"] = run_info.get("browser_version")
        if status in ("pass", "fail"):
            record["status"] = status
        if status == "skip":
            return {
                "status": "error",
                "error": "The runner skipped the test, so it " "didn't run.",
                "output": output_log,
            }
        # Runners exit non-zero when no test ran, so a clean exit with
        # no results in the log means the log wasn't written.
        if status is None and result.returncode == 0:
            error = "The runner exited 0, but its raw log has no test "
            error += "results."
            if commands.test_command:
                error += (
                    " Check that test_command passes {log_path} to the "
                    "runner's raw-log option, such as "
                    "--log-raw={log_path}."
                )
            return {
                "status": "error",
                "error": error,
                "output": output_log,
            }
        if status == "pass":
            return {
                "status": "success",
                "message": "All assertions passed.",
                "output": output_log,
            }

        failing_tests = _parse_test_results(log_path)

        if not failing_tests:
            return {
                "status": "error",
                "error": "Test runner crashed or failed. See output.",
                "output": output_log,
            }

        return {
            "status": "failed",
            "failing_tests": failing_tests,
            "output": output_log,
        }
    finally:
        if os.path.exists(log_path):
            os.remove(log_path)


def lint_file(
    wpt_path: Path, rel_path: str, commands: WptCommands
) -> dict[str, Any]:
    """Runs `./wpt lint` or the configured lint command on one file.

    Returns:
        `status` `success`; `failed` with the linter's `lint_output`; or
        `error` if it timed out.
    """
    if commands.lint_command:
        cmd = expand_command(
            commands.lint_command, _command_values(wpt_path, rel_path)
        )
        cwd = commands.cwd
    else:
        cmd = ["./wpt", "lint", f"./{rel_path}"]
        cwd = str(wpt_path)

    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=commands.lint_timeout,
        )
    except subprocess.TimeoutExpired as e:
        return {
            "status": "error",
            "error": f"Command timed out after {e.timeout} seconds.",
        }

    if result.returncode == 0:
        return {"status": "success", "message": "No lint errors found."}
    else:
        # Provide raw output with linter error details
        return {
            "status": "failed",
            "lint_output": result.stdout.strip() + "\n" + result.stderr.strip(),
        }


def lint_ext_file(target: Path) -> dict[str, Any]:
    """Runs wpt-gen's linter extension on one file.

    Returns:
        `status` `success`, or `failed` with a `findings` list of
        `{rule_id, description, path, line}` objects.
    """
    errors = run_lint_ext_checks(str(target))
    if not errors:
        return {
            "status": "success",
            "message": "No linter-extension findings.",
        }
    return {
        "status": "failed",
        "findings": [
            {
                "rule_id": rule_id,
                "description": description,
                "path": path,
                "line": line_no,
            }
            for (rule_id, description, path, line_no) in errors
        ],
    }


def create_agent_tools(
    wpt_path: Path,
    ui: UIProvider,
    browser: str,
    channel: str,
    include_run_tool: bool = True,
    omit_search_feature_tests: bool = False,
    commands: WptCommands | None = None,
    web_features_manifest_path: str | Path | None = None,
    run_log: RunLog | None = None,
) -> list[FunctionTool]:
    """Creates a suite of strictly validated tools for the ADK agent.

    All file operations performed by these tools are guaranteed to be restricted
    to the designated `wpt_path` or its subdirectories. It also includes tools
    for linting, running tests, and searching feature metadata.

    Args:
        wpt_path: The root directory of the WPT repository.
        ui: The UIProvider instance for printing output to the terminal.
        browser: The browser to use for testing.
        channel: The browser channel.
        include_run_tool: Whether to include the run_wpt_test tool.
        omit_search_feature_tests: Whether to leave out search_feature_tests.
        commands: The configured test and lint commands and timeouts, if any.
        web_features_manifest_path: The manifest search_feature_tests reads.
        run_log: Where the tools record test runs, lints and file changes.

    Returns:
        A list of ADK `FunctionTool` objects.
    """
    # Tools compare resolved paths against the root, so it must be absolute
    # even when the config gives a relative `wpt_path`.
    wpt_path = wpt_path.resolve()
    commands = commands or WptCommands()
    if run_log is None:
        run_log = RunLog()

    def read_file(
        file_path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        """Reads the content of a file within the WPT repository.

        Use 'start_line' and 'end_line' for targeted, surgical reads of specific
        sections to maintain context efficiency.

        Args:
            file_path: The relative or absolute path to the file to read.
            start_line: Optional 1-based line number to start reading from.
            end_line: Optional 1-based line number to end reading at.

        Returns:
            A dictionary containing the 'status' and the file 'content', or an
            'error'.
        """
        try:
            target = _validate_safe_path(Path(file_path), wpt_path)
            if not target.is_file():
                return {
                    "status": "error",
                    "error": f"File not found: {file_path}",
                }

            if start_line is not None or end_line is not None:
                start = max(0, start_line - 1) if start_line is not None else 0
                stop = end_line if end_line is not None else None

                sliced_lines = []
                current_bytes = 0

                with open(target, encoding="utf-8") as f:
                    for line in itertools.islice(f, start, stop):
                        sliced_lines.append(line)
                        current_bytes += len(line.encode("utf-8"))
                        if current_bytes > MAX_FILE_READ_BYTES:
                            return {
                                "status": "error",
                                "error": "Requested slice exceeds maximum "
                                f"size of {MAX_FILE_READ_BYTES} bytes.",
                            }

                if not sliced_lines and start > 0:
                    return {
                        "status": "error",
                        "error": f"start_line ({start_line}) is beyond EOF.",
                    }
                return {
                    "status": "success",
                    "content": "".join(sliced_lines),
                }

            if target.stat().st_size > MAX_FILE_READ_BYTES:
                return {
                    "status": "error",
                    "error": "File exceeds maximum allowed read size of "
                    f"{MAX_FILE_READ_BYTES} bytes.",
                }

            content = target.read_text(encoding="utf-8")
            return {"status": "success", "content": content}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def write_file(file_path: str, content: str) -> dict[str, Any]:
        """Writes content to a file within the WPT repository.

        Args:
            file_path: The relative or absolute path where the file is written.
            content: The text content to write.

        Returns:
            A dictionary containing the 'status'.
        """
        try:
            target = _validate_safe_path(Path(file_path), wpt_path)

            if len(content.encode("utf-8")) > MAX_FILE_WRITE_BYTES:
                return {
                    "status": "error",
                    "error": "Content exceeds maximum allowed write size of "
                    f"{MAX_FILE_WRITE_BYTES} bytes.",
                }

            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            run_log.changes += 1
            return {"status": "success"}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def search_files(directory: str, pattern: str) -> dict[str, Any]:
        """Recursively searches for files matching a glob pattern.

        Args:
            directory: The directory to search within.
            pattern: The glob pattern to match (e.g., '*.html', '**/*.js').

        Returns:
            A dictionary containing the 'status' and a list of matching 'files'.
        """
        try:
            target_dir = _validate_safe_path(Path(directory), wpt_path)
            if not target_dir.is_dir():
                return {
                    "status": "error",
                    "error": f"Directory not found: {directory}",
                }

            max_results = 100
            iterator = (
                p.relative_to(wpt_path).as_posix()
                for p in target_dir.rglob(pattern)
                if p.is_file()
            )
            matches = list(itertools.islice(iterator, max_results + 1))
            if len(matches) > max_results:
                return {
                    "status": "success",
                    "files": matches[:max_results],
                    "warning": f"Results truncated to first {max_results} "
                    "matches. Please refine your search pattern.",
                }
            return {"status": "success", "files": matches}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def list_directory(directory: str) -> dict[str, Any]:
        """Lists the contents of a directory.

        Args:
            directory: The directory to list.

        Returns:
            A dictionary with 'status' and a list of 'entries'.
        """
        try:
            target_dir = _validate_safe_path(Path(directory), wpt_path)
            if not target_dir.is_dir():
                return {
                    "status": "error",
                    "error": f"Directory not found: {directory}",
                }

            max_results = 100
            iterator = (
                p.relative_to(wpt_path).as_posix() for p in target_dir.iterdir()
            )
            entries = list(itertools.islice(iterator, max_results + 1))
            if len(entries) > max_results:
                return {
                    "status": "success",
                    "entries": entries[:max_results],
                    "warning": f"Results truncated to first {max_results} "
                    "matches. Please use search_files if you are looking for "
                    "specific content.",
                }
            return {"status": "success", "entries": entries}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def create_directory(directory_path: str) -> dict[str, Any]:
        """Creates a directory within the WPT repository.

        Args:
            directory_path: The relative or absolute path of the directory.

        Returns:
            A dictionary containing the 'status'.
        """
        try:
            target = _validate_safe_path(Path(directory_path), wpt_path)
            target.mkdir(parents=True, exist_ok=True)
            return {"status": "success"}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def delete_directory(directory_path: str) -> dict[str, Any]:
        """Deletes a directory and all its contents within the WPT repository.

        Args:
            directory_path: The path to the directory to delete.

        Returns:
            A dictionary containing the 'status'.
        """
        try:
            target = _validate_safe_path(Path(directory_path), wpt_path)
            if not target.is_dir():
                return {
                    "status": "error",
                    "error": f"Directory not found: {directory_path}",
                }
            import shutil

            shutil.rmtree(target)
            run_log.changes += 1
            return {"status": "success"}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def delete_file(file_path: str) -> dict[str, Any]:
        """Deletes a specific file within the WPT repository.

        Args:
            file_path: The path to the file to delete.

        Returns:
            A dictionary containing the 'status'.
        """
        try:
            target = _validate_safe_path(Path(file_path), wpt_path)
            if not target.is_file():
                return {
                    "status": "error",
                    "error": f"File not found: {file_path}",
                }
            target.unlink()
            run_log.changes += 1
            return {"status": "success"}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def move_file(source_path: str, destination_path: str) -> dict[str, Any]:
        """Moves or renames a file within the WPT repository.

        Args:
            source_path: The path to the file to move or rename.
            destination_path: The new path for the file.

        Returns:
            A dictionary containing the 'status'.
        """
        try:
            source = _validate_safe_path(Path(source_path), wpt_path)
            if not source.is_file():
                return {
                    "status": "error",
                    "error": f"Source file not found: {source_path}",
                }

            destination = _validate_safe_path(Path(destination_path), wpt_path)
            destination.parent.mkdir(parents=True, exist_ok=True)

            import shutil

            shutil.move(source, destination)
            run_log.changes += 1
            return {"status": "success"}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def run_wpt_lint(file_path: str) -> dict[str, Any]:
        """Runs the WPT linter on a specific file and returns any errors.

        Args:
            file_path: The path to the file to lint.

        Returns:
            A dictionary containing the 'status' and the 'lint_output'.
        """
        try:
            target = _validate_safe_path(Path(file_path), wpt_path)
            if not target.is_file():
                return {
                    "status": "error",
                    "error": f"File not found: {file_path}",
                }

            rel_path = target.relative_to(wpt_path).as_posix()

            result = lint_file(wpt_path, rel_path, commands)
            run_log.lints.append(
                {
                    "path": rel_path,
                    "tool": "wpt_lint",
                    "result": result,
                    "changes": run_log.changes,
                }
            )
            return result
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return {"status": "error", "error": str(e)}

    def run_lint_ext(file_path: str) -> dict[str, Any]:
        """Runs wpt-gen's deterministic linter extension on a file.

        This covers the `layer: deterministic` rules from the evaluator
        rules corpus that upstream `wpt lint` does NOT already check.

        Args:
            file_path: The path to the file to lint.

        Returns:
            A dict with `status` and, if any, a `findings` list of
            `{rule_id, description, path, line}` objects.
        """
        try:
            target = _validate_safe_path(Path(file_path), wpt_path)
            if not target.is_file():
                return {
                    "status": "error",
                    "error": f"File not found: {file_path}",
                }

            result = lint_ext_file(target)
            run_log.lints.append(
                {
                    "path": target.relative_to(wpt_path).as_posix(),
                    "tool": "lint_ext",
                    "result": result,
                    "changes": run_log.changes,
                }
            )
            return result
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def run_wpt_test(file_path: str, headless: bool = True) -> dict[str, Any]:
        """Executes a test file using the local WPT test runner infrastructure.

        Args:
            file_path: The path to the test file to run.
            headless: Set False to run tests with a visible browser UI.

        Returns:
            A dictionary containing the 'status', failing tests, and logs.
        """
        try:
            target = _validate_safe_path(Path(file_path), wpt_path)
            if not target.is_file():
                return {
                    "status": "error",
                    "error": f"File not found: {file_path}",
                }

            rel_path = target.relative_to(wpt_path).as_posix()

            result, record = run_test_file(
                wpt_path, rel_path, browser, channel, ui, commands, headless
            )
            record["attempt"] = 1 + sum(
                run["path"] == rel_path for run in run_log.runs
            )
            record["changes"] = run_log.changes
            run_log.runs.append(record)
            return result
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return {"status": "error", "error": str(e)}

    def search_feature_tests(feature_id: str) -> dict[str, Any]:
        """Searches WPT for test files associated with a specific feature.

        Args:
            feature_id: The ID of the feature (e.g., 'popover').

        Returns:
            A dictionary with 'status' and matching 'test_files'.
        """
        if web_features_manifest_path is None:
            return {
                "status": "error",
                "error": "No web-features manifest is available for this run.",
            }
        try:
            matches = find_feature_tests(
                str(wpt_path), feature_id, web_features_manifest_path
            )
            if matches:
                # Clean up paths to be relative for the agent's consumption
                rel_matches = [
                    Path(p).resolve().relative_to(wpt_path.resolve()).as_posix()
                    for p in matches
                ]
                return {"status": "success", "test_files": rel_matches}
            return {
                "status": "success",
                "test_files": [],
                "message": f"No existing tests found for {feature_id}",
            }
        except (OSError, ValueError, WebFeaturesManifestError) as e:
            return {"status": "error", "error": str(e)}

    def fetch_spec_content(url: str) -> dict[str, Any]:
        """Fetches and extracts text content from a specification URL.

        Args:
            url: The URL of the specification to fetch.

        Returns:
            A dictionary containing the 'status' and 'content' of the spec,
            or an 'error' message if the fetch fails.
        """
        try:
            content = fetch_and_extract_text(url)
            if content:
                return {"status": "success", "content": content}
            return {
                "status": "error",
                "error": "Failed to extract content or page was empty.",
            }
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def search_file_contents(directory: str, pattern: str) -> dict[str, Any]:
        """Searches for regex patterns within files in a directory.

        Args:
            directory: The directory to search within.
            pattern: The regex to search for.

        Returns:
            A dictionary containing the 'status' and the 'search_output'.
        """
        try:
            target_dir = _validate_safe_path(Path(directory), wpt_path)
            if not target_dir.is_dir():
                return {
                    "status": "error",
                    "error": f"Directory not found: {directory}",
                }

            try:
                regex = re.compile(pattern)
            except re.error as e:
                return {
                    "status": "error",
                    "error": f"Invalid regular expression: {e}",
                }

            start_time = time.time()
            matches: list[str] = []
            max_matches = 100
            has_more_matches = False

            for root, dirs, files in os.walk(target_dir):
                if ".git" in dirs:
                    dirs.remove(".git")

                if time.time() - start_time > WPT_GREP_TIMEOUT_SECONDS:
                    return {
                        "status": "error",
                        "error": (
                            f"Command timed out after "
                            f"{WPT_GREP_TIMEOUT_SECONDS} seconds."
                        ),
                    }
                for file in files:
                    if time.time() - start_time > WPT_GREP_TIMEOUT_SECONDS:
                        return {
                            "status": "error",
                            "error": (
                                f"Command timed out after "
                                f"{WPT_GREP_TIMEOUT_SECONDS} seconds."
                            ),
                        }

                    file_path = Path(root) / file
                    if file_path.suffix.lower() in BINARY_EXTENSIONS:
                        continue

                    try:
                        with file_path.open("r", encoding="utf-8") as f:
                            for line_num, line in enumerate(f, start=1):
                                if (
                                    line_num % 10000 == 0
                                    and time.time() - start_time
                                    > WPT_GREP_TIMEOUT_SECONDS
                                ):
                                    return {
                                        "status": "error",
                                        "error": (
                                            f"Command timed out after "
                                            f"{WPT_GREP_TIMEOUT_SECONDS} "
                                            "seconds."
                                        ),
                                    }

                                if regex.search(line):
                                    if len(matches) < max_matches:
                                        # Return path relative to wpt_root
                                        rel_path_str = file_path.relative_to(
                                            wpt_path
                                        ).as_posix()
                                        matches.append(
                                            f"{rel_path_str}:{line_num}:"
                                            f"{line.rstrip(chr(10))}"
                                        )
                                    else:
                                        has_more_matches = True
                                        break
                    except (UnicodeDecodeError, OSError):
                        rel_path_str = file_path.relative_to(
                            wpt_path
                        ).as_posix()
                        matches = [
                            m
                            for m in matches
                            if not m.startswith(f"{rel_path_str}:")
                        ]
                        continue

                    if has_more_matches:
                        break
                if has_more_matches:
                    break

            if not matches:
                return {
                    "status": "success",
                    "search_output": "No matches found.",
                }

            output = "\n".join(matches)
            if has_more_matches:
                output += (
                    f"\n... (warning: more than {max_matches} matches found; "
                    "results truncated)"
                )
            return {"status": "success", "search_output": output}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    def replace_in_file(
        file_path: str, old_string: str, new_string: str
    ) -> dict[str, Any]:
        """Replaces one unique occurrence of a string in a file.

        Args:
            file_path: The path to the file to modify.
            old_string: The exact string to be replaced.
            new_string: The exact string to replace it with.

        Returns:
            A dictionary containing the 'status'.
        """
        try:
            target = _validate_safe_path(Path(file_path), wpt_path)
            if not target.is_file():
                return {
                    "status": "error",
                    "error": f"File not found: {file_path}",
                }
            content = target.read_text(encoding="utf-8")
            occurrences = content.count(old_string)
            if occurrences == 0:
                return {
                    "status": "error",
                    "error": "old_string not found in file.",
                }
            if occurrences > 1:
                return {
                    "status": "error",
                    "error": "old_string found multiple times. Please provide "
                    "more surrounding context to make it unique.",
                }
            new_content = content.replace(old_string, new_string)
            target.write_text(new_content, encoding="utf-8")
            run_log.changes += 1
            return {"status": "success"}
        except (OSError, ValueError) as e:
            return {"status": "error", "error": str(e)}

    tools = [
        FunctionTool(func=read_file),
        FunctionTool(func=write_file),
        FunctionTool(func=search_files),
        FunctionTool(func=list_directory),
        FunctionTool(func=create_directory),
        FunctionTool(func=delete_directory),
        FunctionTool(func=delete_file),
        FunctionTool(func=move_file),
        FunctionTool(func=run_wpt_lint),
        FunctionTool(func=run_lint_ext),
        FunctionTool(func=fetch_spec_content),
        FunctionTool(func=search_file_contents),
        FunctionTool(func=replace_in_file),
    ]
    if not omit_search_feature_tests:
        tools.append(FunctionTool(func=search_feature_tests))
    if include_run_tool:
        tools.append(FunctionTool(func=run_wpt_test))
    return tools
