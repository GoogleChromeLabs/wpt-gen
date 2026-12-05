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

import asyncio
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
from wptgen.phases.suggestions import locate_quote
from wptgen.phases.utils import (
    confirm_prompts,
    generate_safe,
    invoke_extractor,
    load_cached_requirements,
)
from wptgen.ui import UIProvider
from wptgen.utils import extract_xml_tag

# Spec quotes shorter than this aren't used to spot repeated requirements.
MIN_MERGE_QUOTE_CHARS = 40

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


def description_conflicts(
    response: str, context: WorkflowContext
) -> list[dict[str, str]]:
    """The feature description's claims that the model found the spec
    contradicts, each kept only if its spec quote is in the spec text."""
    conflicts = []
    for block in _CONFLICT_RE.findall(response):
        claim = html.unescape((extract_xml_tag(block, "claim") or "").strip())
        quote = html.unescape(
            (extract_xml_tag(block, "spec_quote") or "").strip()
        )
        spec_url, _ = locate_quote(quote, context)
        if claim and spec_url:
            conflicts.append(
                {"claim": claim, "spec_quote": quote, "spec_url": spec_url}
            )
    return conflicts


# CSS specs: the CSS Working Group's drafts (not CSSOM, which defines
# interfaces) and the W3C's CSS recommendations, such as CSS 2.
_CSS_SPEC_RE = re.compile(
    r"^https?://(drafts\.csswg\.org/(?!cssom)|www\.w3\.org/TR/css)",
    re.IGNORECASE,
)


def requirement_categories(context: WorkflowContext) -> list[tuple[str, str]]:
    """The categories to extract requirements in: CSS ones for a CSS feature.

    A feature is CSS if all its compat data keys are, or, without keys, if all
    the specs the run read are CSS specs.
    """
    keys = context.metadata.compat_features if context.metadata else []
    if keys:
        is_css = all(key.startswith("css.") for key in keys)
    else:
        urls = list(context.spec_contents or {})
        is_css = bool(urls) and all(_CSS_SPEC_RE.match(url) for url in urls)
    return CSS_REQUIREMENT_CATEGORIES if is_css else REQUIREMENT_CATEGORIES


async def run_requirements_extraction_categorized(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
    cache_dir: Path,
) -> str | None:
    """Executes the Categorized Requirements Extraction phase.

    Runs parallel LLM requests for each category (Existence, Errors, etc., or
    the CSS ones for a CSS feature) to ensure better depth of coverage.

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

    if not requirements_xml:
        metadata = context.metadata
        assert metadata is not None

        prompts_to_confirm = []
        category_prompts = []
        category_system_prompts = []

        for index, (category_name, category_description) in enumerate(
            categories
        ):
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
                category_name=category_name,
                category_description=category_description,
                has_mdn=bool(context.mdn_contents),
                has_explainer=bool(context.explainer_contents),
                # One call checks the description against the spec.
                check_description=index == 0 and bool(metadata.description),
            )
            category_prompts.append(extraction_prompt)
            category_system_prompts.append(extraction_system_prompt)
            prompts_to_confirm.append(
                (extraction_prompt, f"Requirements Extraction: {category_name}")
            )

        await confirm_prompts(
            prompts_to_confirm,
            "Requirements Extraction (Categorized Parallel)",
            llm,
            ui,
            config,
            model=config.get_model_for_phase(
                WorkflowPhase.REQUIREMENTS_EXTRACTION
            ),
        )

        async def extract_for_category(
            category_name: str,
            extraction_prompt: str,
            extraction_system_prompt: str,
        ) -> str | None:
            return await generate_safe(
                extraction_prompt,
                f"Requirements Extraction: {category_name}",
                llm,
                ui,
                config,
                system_instruction=extraction_system_prompt,
                model=config.get_model_for_phase(
                    WorkflowPhase.REQUIREMENTS_EXTRACTION
                ),
            )

        ui.info(f"Launching {len(categories)} parallel requests...")
        total_tasks = len(categories)
        completed_count = 0

        failed: list[str] = []

        async def wrap_with_progress(
            name: str, extraction_prompt: str, extraction_system_prompt: str
        ) -> str | None:
            nonlocal completed_count
            try:
                res = await extract_for_category(
                    name, extraction_prompt, extraction_system_prompt
                )
            except WorkflowError:
                failed.append(name)
                res = None
            completed_count += 1
            remaining = total_tasks - completed_count
            progress.update(
                description="Extracting requirements...",
                outstanding=remaining if remaining > 0 else None,
            )
            progress.advance()
            return res

        with ui.progress_indicator(
            f"Extracting requirements... ({total_tasks} outstanding)",
            total=total_tasks,
        ) as progress:
            responses = await asyncio.gather(
                *[
                    wrap_with_progress(cat[0], prompt, sys_prompt)
                    for cat, prompt, sys_prompt in zip(
                        categories,
                        category_prompts,
                        category_system_prompts,
                        strict=True,
                    )
                ]
            )

        if failed:
            names = ", ".join(sorted(failed))
            raise WorkflowError(
                f"Requirements extraction failed for categories: {names}."
            )

        all_requirements: list[str] = []
        requirement_counter = 1
        # Categories are extracted separately, so the same rule can come back
        # under two of them. A repeated spec quote marks a repeat, unless the
        # quote is too short to tell rules apart, such as a table row
        # ("| defaultValue | 0 |") that several attributes share. So does a
        # quote that contains, or is contained in, one from another category,
        # if it's at least half as long: a short quote inside a much longer
        # one, such as one step of an algorithm quoted whole, is a rule of
        # its own.
        ids_by_quote: dict[str, str] = {}
        earlier: list[tuple[str, str, str]] = []

        context.description_conflicts = description_conflicts(
            responses[0] or "", context
        )
        for conflict in context.description_conflicts:
            ui.warning(
                "The feature description may contradict the spec: "
                f'"{conflict["claim"]}". The spec says: '
                f'"{conflict["spec_quote"]}" ({conflict["spec_url"]})'
            )

        for (name, _), response in zip(categories, responses, strict=True):
            if not response:
                continue

            # Extract individual <requirement> blocks.
            new_reqs = re.findall(
                r"(<requirement\b[^>]*>.*?</requirement>)", response, re.DOTALL
            )

            if not new_reqs:
                # If no requirements, look for a rationale.
                rationale_match = re.search(
                    r"<rationale>(.*?)</rationale>", response, re.DOTALL
                )
                if rationale_match:
                    ui.info(
                        f"No requirements found for category [{name}] "
                        f"{rationale_match.group(1).strip()}"
                    )
                continue

            for req in new_reqs:
                quote = " ".join(
                    (extract_xml_tag(req, "spec_quote") or "").split()
                )
                if len(quote) < MIN_MERGE_QUOTE_CHARS or "|" in quote:
                    quote = ""
                if quote in ids_by_quote:
                    ui.info(
                        f"Dropped a requirement from {name} that repeats "
                        f"{ids_by_quote[quote]} (same spec quote)."
                    )
                    continue
                key = squash_spec_text(quote)
                overlap = next(
                    (
                        req_id
                        for other, category, req_id in earlier
                        if category != name
                        and (key in other or other in key)
                        and 2 * min(len(key), len(other))
                        >= max(len(key), len(other))
                    ),
                    None,
                )
                if key and overlap:
                    ui.info(
                        f"Dropped a requirement from {name} that repeats "
                        f"{overlap} (overlapping spec quote)."
                    )
                    continue
                if quote:
                    ids_by_quote[quote] = f"R{requirement_counter}"
                    earlier.append((key, name, f"R{requirement_counter}"))
                # Re-index requirements as they come out
                re_indexed = re.sub(
                    r'(<requirement[^>]*?)id="[^"]+"',
                    f'\\1id="R{requirement_counter}"',
                    req,
                )
                all_requirements.append(re_indexed)
                requirement_counter += 1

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
