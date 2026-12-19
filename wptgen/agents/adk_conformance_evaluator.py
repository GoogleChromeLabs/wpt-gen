# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Agentic spec-conformance evaluation using the Google ADK framework."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from google.adk.agents import Agent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.skills import load_skill_from_dir
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.skill_toolset import SkillToolset
from google.genai import types
from jinja2 import Environment

from wptgen.agents.adk_evaluator import EVALUATOR_TOOL_ALLOWLIST
from wptgen.agents.provider import create_adk_model, setup_adk_environment
from wptgen.agents.streaming import ADKStreamManager, StreamConfig, TokenUsage
from wptgen.agents.tools import create_agent_tools
from wptgen.config import SKILLS_DIR, Config
from wptgen.models import WorkflowPhase
from wptgen.ui import UIProvider
from wptgen.utils import locate_snippet, read_test_source

# Re-exported so both evaluators share one read-only allowlist
__all__ = [
    "EVALUATOR_TOOL_ALLOWLIST",
    "SpecRequirements",
    "evaluate_conformance_with_adk",
]


@dataclass
class SpecRequirements:
    """One spec's extracted requirements, kept separate but attributed."""

    spec_url: str
    requirements_xml: str

    @property
    def requirements_xml_bytes(self) -> int:
        return len(self.requirements_xml.encode("utf-8"))


async def evaluate_conformance_with_adk(
    test_path: Path,
    specs: list[SpecRequirements],
    config: Config,
    jinja_env: Environment,
    ui: UIProvider,
) -> tuple[dict[str, Any], TokenUsage] | None:
    """Runs the ADK Agent to judge a test file against one or more specs.

    Args:
        test_path: Path to the test file under evaluation.
        specs: The governing specs to judge against, each carrying its own
            <requirements_list> XML (produced by the requirements
            extraction phase) and its source URL.
        config: The configuration object.
        jinja_env: The Jinja2 environment for loading templates.
        ui: The UI provider for logging output.

    Returns:
        A `(payload, token_usage)` tuple, or None if the agent did not
        submit a report. The payload dict has two keys, `findings` (a
        list of per-finding dicts) and `input_scope` (a dict describing
        what was read). The phase wrapper is responsible for rendering
        the report Markdown.
    """
    model_string = setup_adk_environment(
        config,
        config.get_model_for_phase(WorkflowPhase.CONFORMANCE_EVALUATION),
    )
    if config.provider.lower() == "anthropic" and not model_string.startswith(
        "anthropic/"
    ):
        model_string = f"anthropic/{model_string}"
    elif config.provider.lower() == "openai" and not model_string.startswith(
        "openai/"
    ):
        model_string = f"openai/{model_string}"
    if not config.wpt_path:
        raise ValueError("WPT path is required to evaluate tests.")
    wpt_root = Path(config.wpt_path)

    reported_payload: list[dict[str, Any]] = []

    def report_conformance_complete(
        findings: list[dict[str, Any]],
        input_scope: dict[str, Any],
    ) -> dict[str, Any]:
        """Tool to call ONLY when the conformance evaluation is fully composed.

        Submit the structured findings and the input scope. The wpt-gen
        CLI renders the Markdown report and writes it to disk. Do NOT
        attempt to format the report yourself; do NOT write any file.

        Args:
            findings: Finding objects with fields `title`, `severity`
                ("error"/"warn"), `citation` (verbatim snippet from `locate`,
                "" if none), `source` (the concerned spec's URL + requirement
                id, e.g. `https://drafts.csswg.org/css-flexbox/#R3`), and
                `summary` (the requirement and how this test contradicts or
                gaps it). No `test_line` — it derives from `citation`.
            input_scope: An object describing what was loaded, with the
                fields `files` (a list of `{path, bytes, role}` rows
                where `role` is one of "skill", "test", "requirements",
                or "dependency"), `dependencies_not_read` (a list of
                framework/external dependency paths that were detected
                but not read), and `strategy` (set to "distilled" —
                conformance judges against the distilled requirements).

        Returns:
            A dictionary confirming receipt.
        """
        reported_payload.append(
            {"findings": findings, "input_scope": input_scope}
        )
        return {"status": "success", "message": "Evaluation recorded."}

    def locate(snippet: str) -> dict[str, Any]:
        """Find where a snippet appears in the test file under evaluation.

        Use this to obtain a finding's `citation`: pass the assertion or code
        you are flagging and record a returned match's `text` (verbatim file
        content) and `line`. Never write a line number or citation from memory.

        Args:
            snippet: The code/assertion you are flagging, roughly as recalled.
                Whitespace differences are tolerated.

        Returns:
            A dict with `matches`: a list of `{line, text}` objects, one per
            place the snippet occurs (empty when not in the file).
        """
        matches = [
            {"line": line, "text": text}
            for line, text in locate_snippet(snippet, test_source or "")
        ]
        return {"matches": matches}

    test_source = read_test_source(test_path)

    all_tools = list(
        create_agent_tools(
            wpt_root,
            ui,
            config.run_on_browser,
            config.run_on_channel,
            include_run_tool=False,
            omit_search_feature_tests=True,
            commands=config.commands,
        )
    )
    tools: list[Any] = [
        t for t in all_tools if t.func.__name__ in EVALUATOR_TOOL_ALLOWLIST
    ]
    tools.append(FunctionTool(func=report_conformance_complete))
    tools.append(FunctionTool(func=locate))

    skill_dir = SKILLS_DIR / "wpt-evaluator-conformance"
    if skill_dir.is_dir():
        try:
            conformance_skill = load_skill_from_dir(skill_dir)
            skill_toolset = SkillToolset(skills=[conformance_skill])
            tools.append(skill_toolset)
        except Exception as e:
            ui.error(f"Failed to load wpt-evaluator-conformance skill: {e}")
    else:
        ui.warning(
            "wpt-evaluator-conformance skill directory not found. Agent "
            "will evaluate without skill guidance."
        )

    system_template = jinja_env.get_template(
        "adk_conformance_evaluator_system.jinja"
    )
    instruction = system_template.render()

    adk_state: dict[str, Any] = {}
    for match in re.finditer(r"\{+([^{}]+)\}+", instruction):
        var_name = match.group(1).strip()
        if var_name.isidentifier():
            adk_state[var_name] = match.group(0)

    safe_name = re.sub(r"[^A-Za-z0-9_]", "_", test_path.stem)
    agent_kwargs: dict[str, Any] = {
        "name": f"wpt_conformance_{safe_name}",
        "model": create_adk_model(config, model_string),
        "instruction": instruction,
        "tools": list(tools),
    }

    if config.provider.lower() == "gemini":
        model_lower = model_string.lower()
        if "pro" in model_lower or "thinking" in model_lower:
            agent_kwargs["generate_content_config"] = (
                types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(include_thoughts=True)
                )
            )

    agent = Agent(**agent_kwargs)

    session_service = InMemorySessionService()
    session = await session_service.create_session(
        app_name="wpt-gen",
        user_id="cli_user",
        session_id=f"conformance_{safe_name}",
        state=adk_state,
    )
    runner = Runner(
        agent=agent, app_name="wpt-gen", session_service=session_service
    )

    prompt_template = jinja_env.get_template("adk_conformance_evaluator.jinja")
    prompt = prompt_template.render(
        test_path=str(test_path),
        specs=specs,
    )
    content = types.Content(role="user", parts=[types.Part(text=prompt)])

    try:
        events = runner.run_async(
            session_id=session.id, user_id="cli_user", new_message=content
        )

        with ADKStreamManager(
            ui, config=StreamConfig(include_thoughts=config.include_thoughts)
        ) as stream_manager:
            async for event in events:
                stream_manager.process_event(event)

        if not reported_payload:
            ui.warning(
                "Conformance agent finished but did not submit a findings "
                "report."
            )
            return None

        return reported_payload[-1], stream_manager.token_usage

    finally:
        await runner.close()
        await session_service.delete_session(
            app_name="wpt-gen", user_id="cli_user", session_id=session.id
        )
