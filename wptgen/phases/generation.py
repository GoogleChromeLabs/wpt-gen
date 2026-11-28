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

"""Phase 4: Generation - Interactive test selection and agentic generation."""

from pathlib import Path

from jinja2 import Environment
from rich.rule import Rule

from wptgen.config import Config
from wptgen.llm import LLMClient
from wptgen.models import (
    FeatureMetadata,
    TestType,
    WorkflowContext,
    WorkflowPhase,
)
from wptgen.phases.context_assembly import resolve_web_features_manifest
from wptgen.phases.report_render import parse_audit_worksheet
from wptgen.phases.suggestions import to_suggestion_xml
from wptgen.ui import UIProvider
from wptgen.utils import extract_xml_tag, get_next_available_root


async def run_test_generation(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
) -> list[tuple[Path, str, str]]:
    """Executes the Generation phase.

    Displays test suggestions to the user, gathers approvals, and launches
    the ADK generation agent for each selected test.

    Args:
      context: The current workflow context.
      config: The tool configuration.
      llm: The LLM client.
      ui: The UI provider.
      jinja_env: The Jinja2 environment.

    Returns:
      A list of (path, content, suggestion_xml) tuples for generated tests.
    """
    ui.on_phase_start(
        4,
        "User Selection & Generation",
        model_info=config.get_model_info_for_phase(WorkflowPhase.GENERATION),
    )

    assert context.audit_response is not None
    assert context.metadata is not None

    audit_worksheet = extract_xml_tag(context.audit_response, "audit_worksheet")
    if not parse_audit_worksheet(audit_worksheet or ""):
        ui.warning("No audit worksheet found in the coverage audit response.")
        return []

    if not context.test_suggestions:
        ui.success("All identified test requirements have been satisfied.")
        ui.info(
            "No new test suggestions were generated because existing coverage "
            "is sufficient."
        )
        return []

    # Display the audit worksheet in a formatted table
    ui.report_audit_worksheet(audit_worksheet or "")

    ui.success(f"{len(context.test_suggestions)} new test suggestions found!\n")

    spec_urls = context.metadata.specs or []
    approved_suggestions_xml = []
    for i, suggestion in enumerate(context.test_suggestions):
        ui.report_test_suggestion(
            i + 1,
            suggestion["requirement_id"],
            suggestion["description"],
            None,
        )
        if config.yes_tests or ui.confirm("Generate this test?"):
            approved_suggestions_xml.append(
                to_suggestion_xml(suggestion, context.feature_id, spec_urls)
            )

    if not approved_suggestions_xml:
        ui.warning("No tests selected. Exiting.")
        return []

    return await _generate_adk_loop(
        approved_suggestions_xml, context, config, ui, jinja_env
    )


async def run_single_test_generation(
    feature_id: str | None,
    spec_urls: list[str],
    description: str,
    title: str | None,
    test_type: str | None,
    config: Config,
    ui: UIProvider,
    jinja_env: Environment,
) -> list[tuple[Path, str, str]]:
    """Generates a single test directly from a user description."""
    ui.on_phase_start(4, "Single Test Generation")

    context = WorkflowContext(feature_id=feature_id)
    context.metadata = FeatureMetadata(
        name=feature_id or "custom_feature", description="", specs=spec_urls
    )

    title_xml = f"  <title>{title}</title>\n" if title else ""
    type_xml = f"  <test_type>{test_type}</test_type>\n" if test_type else ""

    single_suggestion_xml = f"""<test_suggestion>
{title_xml}  <description>{description}</description>
{type_xml}</test_suggestion>"""

    return await _generate_adk_loop(
        [_format_test_suggestion(single_suggestion_xml, feature_id, spec_urls)],
        context,
        config,
        ui,
        jinja_env,
    )


def _format_test_suggestion(
    suggestion_xml: str, feature_id: str | None, spec_urls: list[str]
) -> str:
    """Adds the spec URLs and feature ID to a test suggestion XML block."""
    lines = [f"  <spec_url>{url}</spec_url>" for url in spec_urls]
    if feature_id:
        lines.append(f"  <feature_id>{feature_id}</feature_id>")
    if not lines:
        return suggestion_xml
    additions = "\n".join(lines)
    return suggestion_xml.replace(
        "</test_suggestion>", f"{additions}\n</test_suggestion>"
    )


async def _generate_adk_loop(
    approved_suggestions_xml: list[str],
    context: WorkflowContext,
    config: Config,
    ui: UIProvider,
    jinja_env: Environment,
) -> list[tuple[Path, str, str]]:
    """Internal loop that launches ADK agents sequentially for each test.

    Args:
      approved_suggestions_xml: The approved suggestions, as the XML blocks
        the generator agents receive.
      context: The current workflow context.
      config: The tool configuration.
      ui: The UI provider.
      jinja_env: The Jinja2 environment.

    Returns:
      A flat list of all generated test files.
    """
    from wptgen.agents.adk_test_generator import generate_test_with_adk

    # Runs that skipped context assembly resolve the manifest here, before
    # any agent writes to the checkout.
    if context.feature_id and config.wpt_path:
        manifest = context.web_features_manifest
        if manifest is None or not Path(manifest.path).is_file():
            if manifest is not None:
                ui.warning(
                    "The web-features manifest recorded for this run is no "
                    "longer cached; resolving it again."
                )
            context.web_features_manifest = await resolve_web_features_manifest(
                config, ui
            )

    ui.report_generation_start(len(approved_suggestions_xml))

    output_dir = Path(config.output_dir or ".")
    used_names: set[str] = set()

    tasks = []

    for approved_xml in approved_suggestions_xml:
        raw_test_type = (
            extract_xml_tag(approved_xml, "test_type") or "JavaScript Test"
        )
        test_type_enum = TestType.JAVASCRIPT
        for member in TestType:
            if member.value.lower() == raw_test_type.lower():
                test_type_enum = member
                break

        root_name = get_next_available_root(
            context.feature_id or "custom_feature", output_dir, used_names
        )
        used_names.add(root_name)

        tasks.append(
            generate_test_with_adk(
                approved_xml,
                root_name,
                test_type_enum,
                context,
                config,
                jinja_env,
                ui,
            )
        )

    results = []

    # ADK streams events to the UI directly. We await sequentially to avoid
    # output corruption.
    ui.print("\n[bold cyan]Starting ADK Test Generation...[/bold cyan]")

    for i, (task, suggestion_xml) in enumerate(
        zip(tasks, approved_suggestions_xml, strict=True)
    ):
        msg = f"\n[bold yellow]--- Generating Test {i+1} of {len(tasks)} ---"
        ui.print(f"{msg}[/bold yellow]")
        ui.print(
            Rule(
                "[bold cyan]🤖 WPT-Gen Agent[/bold cyan]",
                style="cyan",
                align="left",
            )
        )
        result = await task
        ui.print()
        ui.print(Rule(style="cyan"))
        results.append(result)
        if not result:
            context.unreported_suggestions.append(
                extract_xml_tag(suggestion_xml, "description")
                or f"Suggestion #{i + 1}"
            )

    final_results = [r for sublist in results for r in sublist]

    ui.report_generation_summary(
        final_results, context.run_records, context.unreported_suggestions
    )
    if context.agent_usage:
        agents = context.agent_usage
        minutes = sum(agent["seconds"] for agent in agents) / 60
        model_calls = sum(agent["model_calls"] for agent in agents)
        tool_calls = sum(agent["tool_calls"] for agent in agents)
        tokens = sum(agent["total_tokens"] for agent in agents)
        ui.info(
            f"{len(agents)} generator agents took {minutes:.1f} min: "
            f"{model_calls} model calls, {tool_calls} tool calls, "
            f"{tokens:,} tokens."
        )

    return final_results
