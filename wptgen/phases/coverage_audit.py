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

"""Phase 3: Coverage Audit - Identifying gaps in existing WPT coverage."""

import asyncio
import math
import re

from jinja2 import Environment

from wptgen.config import Config
from wptgen.llm import LLMClient
from wptgen.models import WorkflowContext, WorkflowError, WorkflowPhase
from wptgen.phases.report_render import parse_audit_worksheet
from wptgen.phases.suggestions import audit_rows
from wptgen.phases.utils import confirm_prompts, generate_safe
from wptgen.ui import UIProvider
from wptgen.utils import extract_xml_tag, parse_suggestions

FILENAME_SANITIZATION_RE = re.compile(r"[^a-z0-9_\-]")


def partition_requirements_xml(
    xml_string: str, max_threshold: int = 40
) -> list[str]:
    """Splits a large requirements XML string into smaller partitions.

    Args:
      xml_string: The full XML string containing requirement tags.
      max_threshold: The maximum number of requirements per partition.

    Returns:
      A list of XML strings, each wrapped in <requirements_list> tags.
    """
    if not xml_string:
        return []
    matches = list(
        re.finditer(r"(?s)<requirement\b[^>]*>.*?</requirement>", xml_string)
    )
    if not matches:
        return [xml_string] if xml_string.strip() else []

    if len(matches) <= max_threshold:
        return [xml_string]

    num_chunks = math.ceil(len(matches) / max_threshold)
    chunk_size, remainder = divmod(len(matches), num_chunks)

    partitions = []
    start_idx = 0
    for i in range(num_chunks):
        end_idx = start_idx + chunk_size + (1 if i < remainder else 0)
        chunk_matches = matches[start_idx:end_idx]
        chunk_str = "\n".join(m.group(0) for m in chunk_matches)
        partitions.append(
            f"<requirements_list>\n{chunk_str}\n</requirements_list>"
        )
        start_idx = end_idx

    return partitions


def check_worksheet_rows(requirements_xml: str, audit_response: str) -> None:
    """Checks that the audit worksheet has one row per requirement.

    Raises:
      WorkflowError: If a requirement has no readable row, or more than one.
    """
    expected = re.findall(
        r'<requirement\b[^>]*\bid="([^"]+)"', requirements_xml or ""
    )
    worksheet = extract_xml_tag(audit_response, "audit_worksheet") or ""
    found = [row.id for row in parse_audit_worksheet(worksheet)]
    missing = [r for r in expected if r not in found]
    repeated = sorted({r for r in found if found.count(r) > 1})
    problems = []
    if missing:
        problems.append("no row for " + ", ".join(missing))
    if repeated:
        problems.append("more than one row for " + ", ".join(repeated))
    if problems:
        raise WorkflowError(
            "Audit worksheet has " + "; ".join(problems) + ". Re-run with "
            "--resume to repeat the audit."
        )


def combine_audit_responses(responses: list[str]) -> str:
    """Merges multiple audit partition responses into a single XML response.

    Args:
      responses: A list of raw LLM responses for each partition.

    Returns:
      A single XML string containing the merged status, worksheet, and
      suggestions.
    """
    combined_worksheets = []
    combined_suggestions = []

    for resp in responses:
        worksheet = extract_xml_tag(resp, "audit_worksheet")
        if worksheet:
            combined_worksheets.append(worksheet.strip())

        suggestions = parse_suggestions(resp)
        combined_suggestions.extend(suggestions)

    overall_status = "TESTS_NEEDED" if combined_suggestions else "SATISFIED"

    final_response = f"<status>{overall_status}</status>\n"
    final_response += (
        "<audit_worksheet>\n"
        + "\n".join(combined_worksheets)
        + "\n</audit_worksheet>\n"
    )
    if combined_suggestions:
        final_response += (
            "<test_suggestions>\n"
            + "\n".join(combined_suggestions)
            + "\n</test_suggestions>\n"
        )

    return final_response


async def run_coverage_audit(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
) -> str | None:
    """Executes the Coverage Audit phase.

    Partitions the requirements, prompts the LLM to audit existing WPT coverage
    against them, and merges the results.

    Args:
      context: The current workflow context.
      config: The tool configuration.
      llm: The LLM client.
      ui: The UI provider.
      jinja_env: The Jinja2 environment.

    Returns:
      The combined audit response XML string, or None on failure.
    """
    ui.on_phase_start(
        3,
        "Coverage Audit",
        model_info=config.get_model_info_for_phase(
            WorkflowPhase.COVERAGE_AUDIT
        ),
    )

    req_partitions = partition_requirements_xml(
        context.requirements_xml or "",
        max_threshold=config.audit_partition_size,
    )

    prompts = []
    for i, req_xml in enumerate(req_partitions):
        prompt = jinja_env.get_template("coverage_audit.jinja").render(
            requirements_list_xml=req_xml,
            wpt_context=context.wpt_context,
        )

        if llm.prompt_exceeds_input_token_limit(
            prompt,
            model=config.get_model_for_phase(WorkflowPhase.COVERAGE_AUDIT),
        ):
            ui.error("This test suite to too large to audit.")
            return None

        req_count = len(re.findall(r"<requirement\b[^>]*>", req_xml))
        if len(req_partitions) > 1:
            task_name = (
                f"Coverage Audit (Partition {i + 1}/{len(req_partitions)}: "
                f"{req_count} requirements)"
            )
        else:
            task_name = f"Coverage Audit ({req_count} requirements)"

        prompts.append((prompt, task_name))

    spec_urls = (
        context.metadata.specs
        if context.metadata and context.metadata.specs
        else []
    )

    audit_system_prompt = jinja_env.get_template(
        "coverage_audit_system.jinja"
    ).render(
        brief_suggestions=True,
        spec_urls=spec_urls,
        related_tests=bool(
            context.wpt_context and context.wpt_context.related_tests
        ),
    )

    await confirm_prompts(
        prompts,
        "Coverage Audit",
        llm,
        ui,
        config,
        model=config.get_model_for_phase(WorkflowPhase.COVERAGE_AUDIT),
    )

    # Execute all partitions asynchronously
    tasks = []
    failed: list[str] = []
    for i, (prompt, task_name) in enumerate(prompts):

        async def _run_with_index(
            idx: int, p: str, t_name: str
        ) -> tuple[int, str]:
            try:
                res = await generate_safe(
                    p,
                    t_name,
                    llm,
                    ui,
                    config,
                    system_instruction=audit_system_prompt,
                    model=config.get_model_for_phase(
                        WorkflowPhase.COVERAGE_AUDIT
                    ),
                )
            except WorkflowError:
                failed.append(t_name)
                res = ""
            return idx, res

        tasks.append(asyncio.create_task(_run_with_index(i, prompt, task_name)))

    total_tasks = len(tasks)
    results_map = {}

    if total_tasks > 1:
        with ui.progress_indicator(
            f"Running coverage audit... ({total_tasks} outstanding)",
            total=total_tasks,
        ) as progress:
            for future in asyncio.as_completed(tasks):
                idx, result = await future
                results_map[idx] = result
                remaining = total_tasks - len(results_map)
                progress.update(
                    description="Running coverage audit...",
                    outstanding=remaining if remaining > 0 else None,
                )
                progress.advance()

        responses = [results_map[i] for i in range(total_tasks)]
        audit_response = combine_audit_responses(responses)
    else:
        idx, result = await tasks[0]
        audit_response = result

    if failed:
        raise WorkflowError(
            f"{len(failed)} of {total_tasks} coverage audit request(s) failed."
        )
    check_worksheet_rows(context.requirements_xml or "", audit_response)

    context.audit_response = audit_response
    return audit_response


async def provide_coverage_report(
    context: WorkflowContext, config: Config, ui: UIProvider
) -> None:
    """Prints the coverage audit report and optionally saves it to a file."""
    assert context.audit_response is not None

    if not (context.wpt_context and context.wpt_context.test_contents):
        ui.warning(
            "No existing tests were audited, so every requirement is "
            "reported as uncovered."
        )

    rows = audit_rows(context)

    if rows:
        ui.report_coverage_audit()
        ui.report_audit_worksheet(rows)

        if not context.test_suggestions:
            ui.success(
                "All requirements are SATISFIED. No new tests suggested."
            )
        for idx, suggestion in enumerate(context.test_suggestions, 1):
            ui.report_test_suggestion(
                idx,
                suggestion["requirement_id"],
                suggestion["description"],
                None,
            )
    else:
        ui.report_coverage_audit(context.audit_response)
