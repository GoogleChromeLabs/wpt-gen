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

"""Phase 2: Requirements Extraction - Identifying normative requirements."""

import html
import re
from pathlib import Path

from jinja2 import Environment

from wptgen.config import Config
from wptgen.context import slug_for_spec_url, squash_spec_text
from wptgen.llm import LLMClient
from wptgen.models import (
    CSS_REQUIREMENT_CATEGORIES,
    REQUIREMENT_CATEGORIES,
    WorkflowContext,
    WorkflowError,
    WorkflowPhase,
)
from wptgen.phases.utils import (
    confirm_prompts,
    generate_safe,
    invoke_extractor,
    load_cached_requirements,
)
from wptgen.ui import UIProvider
from wptgen.utils import extract_xml_tag

# Kept for backwards compatibility with any external callers; new code
# should use `load_cached_requirements` from the shared module directly.
_load_cached_requirements = load_cached_requirements


async def run_requirements_extraction(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
    cache_dir: Path,
) -> str | None:
    """Executes the standard Requirements Extraction phase.

    Operates in one of two modes based on `context` shape:

    - Feature-mode: `context.feature_id` and `context.metadata` are set.
      Cache key is `feature_id`; the prompt is scoped to the feature
      definition.
    - Spec-mode: `context.feature_id` is None and `context.spec_contents`
      has exactly one entry. Cache key is derived from the spec URL; the
      prompt has no feature scope (the full spec is in scope).

    Args:
      context: The current workflow context.
      config: The tool configuration.
      llm: The LLM client.
      ui: The UI provider.
      jinja_env: The Jinja2 environment.
      cache_dir: The directory for requirement caches.

    Returns:
      The extracted requirements XML string, or None on failure.

    Raises:
      ValueError: If `context` has neither a feature_id nor a usable
        `spec_contents` for spec-mode, or if spec-mode is selected with
        more than one spec URL.
    """
    ui.on_phase_start(2, "Requirements Extraction")

    if context.feature_id is not None:
        assert context.metadata is not None
        cache_label = context.feature_id
        feature_name: str = context.metadata.name
        feature_description: str = context.metadata.description
    elif context.spec_contents:
        if len(context.spec_contents) != 1:
            raise ValueError(
                "Spec-mode requirements extraction supports exactly one "
                f"spec URL (got {len(context.spec_contents)})."
            )
        spec_url = next(iter(context.spec_contents))
        cache_label = slug_for_spec_url(spec_url)
        feature_name = ""
        feature_description = ""
    else:
        raise ValueError(
            "Requirements extraction requires either context.feature_id "
            "or context.spec_contents."
        )

    cache_file = cache_dir / f"{cache_label}__requirements.xml"

    requirements_xml = load_cached_requirements(
        cache_label, cache_file, config, ui
    )

    if requirements_xml:
        count = len(re.findall(r"<requirement\b[^>]*>", requirements_xml))
        ui.success(f"Extracted {count} test requirements.")
        context.requirements_xml = requirements_xml
        return requirements_xml

    extraction_prompt = jinja_env.get_template(
        "requirements_extraction.jinja"
    ).render(
        feature_name=feature_name,
        feature_description=feature_description,
        specs=context.spec_contents,
        mdn_contents=context.mdn_contents,
        explainer_contents=context.explainer_contents,
    )
    extraction_system_prompt = jinja_env.get_template(
        "requirements_extraction_system.jinja"
    ).render(
        has_feature_definition=bool(feature_name),
        has_mdn=bool(context.mdn_contents),
        has_explainer=bool(context.explainer_contents),
    )

    cache_dir.mkdir(parents=True, exist_ok=True)
    requirements_xml = await invoke_extractor(
        extraction_prompt=extraction_prompt,
        extraction_system_prompt=extraction_system_prompt,
        label="Requirements Extraction",
        cache_file=cache_file,
        config=config,
        llm=llm,
        ui=ui,
    )
    if not requirements_xml:
        return None
    context.requirements_xml = requirements_xml
    return requirements_xml


_CONFLICT_RE = re.compile(
    r"(?s)<description_conflict>(.*?)</description_conflict>"
)


def record_description_conflicts(
    text: str, context: WorkflowContext, ui: UIProvider
) -> None:
    """Records and prints the feature description's claims that the model
    found the spec contradicts, each only if its spec quote is in the spec."""
    specs = {
        url: squash_spec_text(markdown)
        for url, markdown in (context.spec_contents or {}).items()
    }
    context.description_conflicts = []
    for block in _CONFLICT_RE.findall(text):
        claim = html.unescape(extract_xml_tag(block, "claim") or "")
        quote = html.unescape(extract_xml_tag(block, "spec_quote") or "")
        needle = squash_spec_text(quote)
        spec_url = next((u for u, spec in specs.items() if needle in spec), "")
        if not (claim and needle and spec_url):
            continue
        context.description_conflicts.append(
            {"claim": claim, "spec_quote": quote, "spec_url": spec_url}
        )
        ui.warning(
            "The feature description may contradict the spec: "
            f'"{claim}". The spec says: "{quote}" ({spec_url})'
        )


def requirement_categories(context: WorkflowContext) -> list[tuple[str, str]]:
    """The categories to extract requirements in: CSS ones if all the
    feature's compat data keys are CSS properties, values or types."""
    keys = context.metadata.compat_features if context.metadata else []
    if keys and all(
        key.startswith(("css.properties.", "css.types.")) for key in keys
    ):
        return CSS_REQUIREMENT_CATEGORIES
    return REQUIREMENT_CATEGORIES


async def run_requirements_extraction_categorized(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
    cache_dir: Path,
) -> str | None:
    """Executes the Categorized Requirements Extraction phase.

    One request extracts the requirements in every category (Existence,
    Errors, etc., or the CSS ones for a CSS feature), each under one
    category, so the spec is sent once and no rule comes back twice.

    Args:
      context: The current workflow context.
      config: The tool configuration.
      llm: The LLM client.
      ui: The UI provider.
      jinja_env: The Jinja2 environment.
      cache_dir: The directory for requirement caches.

    Returns:
      The extracted requirements XML string, or None on failure.
    """
    ui.on_phase_start(2, "Requirements Extraction (Categorized)")

    assert context.metadata is not None
    assert context.feature_id is not None

    feature_id = context.feature_id
    categories = requirement_categories(context)
    cache_file = cache_dir / f"{feature_id}__requirements.xml"

    requirements_xml = _load_cached_requirements(
        feature_id, cache_file, config, ui
    )

    if requirements_xml:
        record_description_conflicts(requirements_xml, context, ui)
        requirements_xml = _CONFLICT_RE.sub("", requirements_xml).rstrip()
    else:
        metadata = context.metadata
        model = config.get_model_for_phase(
            WorkflowPhase.REQUIREMENTS_EXTRACTION
        )
        extraction_prompt = jinja_env.get_template(
            "requirements_extraction_categorized.jinja"
        ).render(
            feature_name=metadata.name,
            feature_description=metadata.description,
            specs=context.spec_contents,
            mdn_contents=context.mdn_contents,
            explainer_contents=context.explainer_contents,
        )
        extraction_system_prompt = jinja_env.get_template(
            "requirements_extraction_categorized_system.jinja"
        ).render(
            categories=categories,
            has_mdn=bool(context.mdn_contents),
            has_explainer=bool(context.explainer_contents),
            check_description=bool(metadata.description),
        )
        await confirm_prompts(
            [(extraction_prompt, "Requirements Extraction")],
            "Requirements Extraction (Categorized)",
            llm,
            ui,
            config,
            model=model,
        )
        response = await generate_safe(
            extraction_prompt,
            "Requirements Extraction",
            llm,
            ui,
            config,
            system_instruction=extraction_system_prompt,
            model=model,
        )

        if (
            "<requirements_list>" in response
            and "</requirements_list>" not in response
        ):
            raise WorkflowError(
                "Requirements extraction failed: the response was cut off. "
                "--detailed-requirements extracts them over several requests."
            )

        record_description_conflicts(response, context, ui)

        rationale = extract_xml_tag(response, "rationale")
        if rationale:
            ui.info(f"Categories without requirements: {rationale.strip()}")

        # In category order, so each category's requirements are numbered
        # together.
        names = [name for name, _ in categories]

        def category_index(requirement: str) -> int:
            name = (extract_xml_tag(requirement, "category") or "").strip()
            return names.index(name) if name in names else len(names)

        requirements = sorted(
            re.findall(
                r"(<requirement\b[^>]*>.*?</requirement>)", response, re.DOTALL
            ),
            key=category_index,
        )
        if not requirements:
            ui.error("No requirements extracted.")
            return None

        requirements_xml = (
            "<requirements_list>\n  "
            + "\n  ".join(
                re.sub(
                    r'(<requirement[^>]*?)id="[^"]+"',
                    f'\\1id="R{number}"',
                    requirement,
                )
                for number, requirement in enumerate(requirements, start=1)
            )
            + "\n</requirements_list>"
        )

        # Save to cache, with the conflicts so a cached run reports them too
        conflicts = [m.group(0) for m in _CONFLICT_RE.finditer(response)]
        cache_file.write_text(
            "\n".join([requirements_xml, *conflicts]), encoding="utf-8"
        )

    count = len(re.findall(r"<requirement\b[^>]*>", requirements_xml))
    ui.success(f"Extracted {count} test requirements.")
    context.requirements_xml = requirements_xml
    return requirements_xml


async def run_requirements_extraction_iterative(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
    cache_dir: Path,
) -> str | None:
    """Executes the Iterative Requirements Extraction phase.

    Continuously prompts the LLM to find NEW requirements not previously
    identified, until the LLM signals exhaustion or the iteration limit is
    reached.

    Args:
      context: The current workflow context.
      config: The tool configuration.
      llm: The LLM client.
      ui: The UI provider.
      jinja_env: The Jinja2 environment.
      cache_dir: The directory for requirement caches.

    Returns:
      The extracted requirements XML string, or None on failure.
    """
    ui.on_phase_start(
        2,
        "Requirements Extraction (Iterative)",
        model_info=config.get_model_info_for_phase(
            WorkflowPhase.REQUIREMENTS_EXTRACTION
        ),
    )

    assert context.metadata is not None
    assert context.feature_id is not None

    feature_id = context.feature_id
    cache_file = cache_dir / f"{feature_id}__requirements.xml"

    requirements_xml = _load_cached_requirements(
        feature_id, cache_file, config, ui
    )

    if not requirements_xml:
        all_requirements: list[str] = []
        iteration = 1
        max_iterations = 10
        requirement_counter = 1

        while iteration <= max_iterations:
            existing_requirements_xml = "\n".join(all_requirements)

            extraction_prompt = jinja_env.get_template(
                "requirements_extraction_iterative.jinja"
            ).render(
                feature_name=context.metadata.name,
                feature_description=context.metadata.description,
                specs=context.spec_contents,
                mdn_contents=context.mdn_contents,
                explainer_contents=context.explainer_contents,
                existing_requirements_xml=existing_requirements_xml,
            )
            extraction_system_prompt = jinja_env.get_template(
                "requirements_extraction_iterative_system.jinja"
            ).render(
                has_mdn=bool(context.mdn_contents),
                has_explainer=bool(context.explainer_contents),
            )

            if iteration == 1:
                await confirm_prompts(
                    [
                        (
                            extraction_prompt,
                            "Requirements Extraction (Iterative)",
                        )
                    ],
                    "Requirements Extraction",
                    llm,
                    ui,
                    config,
                    model=config.get_model_for_phase(
                        WorkflowPhase.REQUIREMENTS_EXTRACTION
                    ),
                )

            response = await generate_safe(
                extraction_prompt,
                f"Requirements Extraction (Iteration {iteration})",
                llm,
                ui,
                config,
                system_instruction=extraction_system_prompt,
                model=config.get_model_for_phase(
                    WorkflowPhase.REQUIREMENTS_EXTRACTION
                ),
            )

            if not response:
                break

            if "<status>EXHAUSTED</status>" in response:
                ui.success(
                    "Extraction complete: LLM signaled exhaustion at "
                    f"iteration {iteration}."
                )
                break

            # Extract individual <requirement> blocks.
            new_reqs = re.findall(
                r"(<requirement\b[^>]*>.*?</requirement>)", response, re.DOTALL
            )

            if not new_reqs:
                ui.warning(
                    "No new requirements found in this iteration. Stopping."
                )
                break

            ui.print(f"  - Found {len(new_reqs)} new requirements.")

            # Re-index requirements as they come out
            for req in new_reqs:
                re_indexed = re.sub(
                    r'(<requirement[^>]*?)id="[^"]+"',
                    f'\\1id="R{requirement_counter}"',
                    req,
                )
                all_requirements.append(re_indexed)
                requirement_counter += 1

            iteration += 1
        else:
            if iteration > max_iterations:
                ui.warning(f"Reached maximum iterations ({max_iterations}).")

        if not all_requirements:
            ui.error("No requirements extracted.")
            return None

        requirements_xml = (
            "<requirements_list>\n  "
            + "\n  ".join(all_requirements)
            + "\n</requirements_list>"
        )

        # Save to cache
        cache_file.write_text(requirements_xml, encoding="utf-8")

    count = len(re.findall(r"<requirement\b[^>]*>", requirements_xml))
    ui.success(f"Extracted {count} test requirements.")
    context.requirements_xml = requirements_xml
    return requirements_xml
