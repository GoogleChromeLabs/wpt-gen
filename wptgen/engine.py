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

"""Core engine for orchestrating the WPT generation workflow."""

import asyncio
import json
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from wptgen.config import TEMPLATE_DIR, Config
from wptgen.llm import get_llm_client
from wptgen.models import WorkflowContext, WorkflowError, WorkflowPhase
from wptgen.phases.context_assembly import run_context_assembly
from wptgen.phases.coverage_audit import (
    provide_coverage_report,
    run_coverage_audit,
)
from wptgen.phases.mapping import (
    REPORT_FILENAME,
    MappingReport,
    run_web_features_mapping,
)
from wptgen.phases.generation import run_test_generation
from wptgen.phases.planning import plan_is_current, run_test_planning
from wptgen.phases.related_tests import run_related_test_discovery
from wptgen.phases.requirements_extraction import (
    run_requirements_extraction,
    run_requirements_extraction_categorized,
    run_requirements_extraction_iterative,
)
from wptgen.phases.suggestions import (
    audit_rows,
    build_test_suggestions,
    record_audit_verdicts,
    structured_requirements,
)
from wptgen.ui import UIProvider
from wptgen.utils import parse_suggestions

__all__ = [
    "WPTGenEngine",
    "run_context_assembly",
    "run_requirements_extraction",
    "run_requirements_extraction_categorized",
    "run_requirements_extraction_iterative",
    "run_coverage_audit",
    "provide_coverage_report",
    "run_test_generation",
]


# What the phases after context assembly save, kept when a resumed run has to
# gather its context again. A run that audits again has no
# `related_test_search` here, so it searches again.
_LATER_PHASE_FIELDS = (
    "requirements_xml",
    "requirements",
    "description_conflicts",
    "related_test_search",
    "audit_response",
    "test_suggestions",
    "test_plan",
    "generated_tests",
    "feature_mappings",
    "run_records",
    "unreported_tests",
)


class WPTGenEngine:
    """Core engine for managing the end-to-end workflow."""

    def __init__(self, config: Config, ui: UIProvider):
        self.config = config
        self.ui = ui
        self.llm = get_llm_client(config)

        if self.config.library_mode:
            self.config.yes_tokens = True
            self.config.no_cache = True

        self.jinja_env = Environment(loader=FileSystemLoader(TEMPLATE_DIR))

        assert (
            self.config.cache_path is not None
        ), "cache_path must be set in configuration"
        self.cache_dir = Path(self.config.cache_path)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # The last run's Phase 5 report, if it ran.
        self.mapping_report: MappingReport | None = None

    def run_workflow(
        self, feature_id: str, disable_directory_inference: bool = False
    ) -> WorkflowContext:
        """Entry point for the synchronous CLI to launch the async workflow."""
        return asyncio.run(
            self._run_async_workflow(feature_id, disable_directory_inference)
        )

    def _get_resume_file_path(self, feature_id: str) -> Path:
        """Returns the path to the resume file for a given web feature ID."""
        return self.cache_dir / f"resume_{feature_id}.json"

    def _save_resume_state(self, context: WorkflowContext) -> None:
        """Serializes and saves the current workflow context to the cache."""
        assert context.feature_id is not None
        resume_file = self._get_resume_file_path(context.feature_id)
        with open(resume_file, "w", encoding="utf-8") as f:
            json.dump(context.to_dict(), f, indent=2)

    def _load_resume_state(self, feature_id: str) -> WorkflowContext | None:
        """Attempts to load a serialized workflow context from the cache."""
        resume_file = self._get_resume_file_path(feature_id)
        if not resume_file.exists():
            return None

        try:
            with open(resume_file, encoding="utf-8") as f:
                data = json.load(f)
            return WorkflowContext.from_dict(data)
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            self.ui.warning(
                f"Failed to load resume state: {e}. Starting fresh."
            )
            return None

    def _hydrate_context(self, feature_id: str) -> WorkflowContext:
        """Hydrates context from explicitly provided state directory or
        default cache.
        """
        state_dir = (
            Path(self.config.state_dir)
            if self.config.state_dir
            else self.cache_dir
        )
        resume_file = state_dir / f"resume_{feature_id}.json"
        if not resume_file.exists():
            resume_file = self._get_resume_file_path(feature_id)

        context = WorkflowContext(feature_id=feature_id)
        if resume_file.exists():
            try:
                with open(resume_file, encoding="utf-8") as f:
                    data = json.load(f)
                context = WorkflowContext.from_dict(data)
            except Exception as e:
                self.ui.warning(
                    f"Failed to load resume state from {resume_file}: {e}"
                )

        req_file = state_dir / "requirements.json"
        if req_file.exists():
            try:
                with open(req_file, encoding="utf-8") as f:
                    req_data = json.load(f)
                context.requirements_xml = req_data.get("requirements_xml")
                context.requirements = req_data.get("requirements") or []
                context.description_conflicts = (
                    req_data.get("description_conflicts") or []
                )
            except Exception:
                pass

        audit_file = state_dir / "test_suggestions.json"
        if audit_file.exists():
            try:
                with open(audit_file, encoding="utf-8") as f:
                    audit_data = json.load(f)
                context.audit_response = audit_data.get("audit_response")
                context.test_suggestions = audit_data.get("suggestions") or []
            except Exception:
                pass

        # Only the planner reads the search itself. An audit also needs the
        # related tests' contents, which aren't saved here.
        related_file = state_dir / "related_tests.json"
        if related_file.exists() and self.config.resume_from in (
            WorkflowPhase.PLANNING,
            WorkflowPhase.GENERATION,
        ):
            try:
                with open(related_file, encoding="utf-8") as f:
                    context.related_test_search = json.load(f) or {}
            except Exception:
                pass

        plan_file = state_dir / "test_plan.json"
        if plan_file.exists():
            try:
                with open(plan_file, encoding="utf-8") as f:
                    context.test_plan = json.load(f) or {}
            except Exception:
                pass

        tests_dir = (
            state_dir / "generated_tests"
            if state_dir.joinpath("generated_tests").is_dir()
            else state_dir
        )
        tests_json = tests_dir / "generated_tests.json"
        if tests_json.exists():
            try:
                with open(tests_json, encoding="utf-8") as f:
                    tests_data = json.load(f)
                    context.generated_tests = [
                        (
                            Path(item["path"]),
                            item["content"],
                            item["suggestion"],
                        )
                        for item in tests_data
                    ]
                    context.feature_mappings = {
                        item["path"]: item["feature_mapping"]
                        for item in tests_data
                        if item.get("feature_mapping")
                    }
                    context.run_records = {
                        item["path"]: item["run"]
                        for item in tests_data
                        if item.get("run")
                    }
            except Exception:
                pass
        else:
            html_files = list(tests_dir.glob("*.html"))
            if html_files and not context.generated_tests:
                self.ui.info(
                    f"Hydrating {len(html_files)} tests from {tests_dir}"
                )
                context.generated_tests = [
                    (
                        hf,
                        hf.read_text(encoding="utf-8"),
                        (
                            "<test_suggestion><title>Imported Test</title>"
                            "</test_suggestion>"
                        ),
                    )
                    for hf in html_files
                ]

        return context

    def mapping_report_path(self) -> Path:
        """Where Phase 5 writes its report."""
        return self._state_dir() / REPORT_FILENAME

    def _state_dir(self) -> Path:
        state_dir = (
            Path(self.config.state_dir)
            if self.config.state_dir
            else self.cache_dir
        )
        state_dir.mkdir(parents=True, exist_ok=True)
        return state_dir

    def _save_wpt_checkout(self, context: WorkflowContext) -> None:
        """Records the WPT checkout and manifest the run used."""
        if not context.web_features_manifest:
            return
        checkout_file = self._state_dir() / "wpt_checkout.json"
        with open(checkout_file, "w", encoding="utf-8") as f:
            json.dump(context.web_features_manifest.to_dict(), f, indent=2)

    def _save_web_features_ref(self) -> None:
        """Records the web-features git ref the run read feature data from."""
        ref_file = self._state_dir() / "web_features_ref.json"
        with open(ref_file, "w", encoding="utf-8") as f:
            json.dump({"ref": self.config.web_features_ref}, f, indent=2)

    def _build_test_suggestions(self, context: WorkflowContext) -> None:
        """Records the audit's verdicts on the requirements, and builds one
        suggestion per uncovered requirement from them."""
        wpt_root = (
            Path(self.config.wpt_path).resolve()
            if self.config.wpt_path
            else None
        )
        if not context.requirements:
            context.requirements = structured_requirements(context)
        record_audit_verdicts(context, wpt_root)
        context.test_suggestions = build_test_suggestions(context)
        written = len(parse_suggestions(context.audit_response or ""))
        if written != len(context.test_suggestions):
            self.ui.warning(
                f"The audit wrote {written} test suggestion(s) for "
                f"{len(context.test_suggestions)} uncovered requirement(s); "
                "wpt-gen suggests one test per uncovered requirement."
            )

    def _save_requirements(self, context: WorkflowContext) -> None:
        req_file = self._state_dir() / "requirements.json"
        with open(req_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "requirements_xml": context.requirements_xml,
                    "requirements": context.requirements,
                    "description_conflicts": context.description_conflicts,
                },
                f,
                indent=2,
            )

    def _save_phase_artifacts(
        self, context: WorkflowContext, phase: WorkflowPhase
    ) -> None:
        """Explicitly serializes structured output of major phases to disk."""
        state_dir = self._state_dir()

        if (
            phase == WorkflowPhase.REQUIREMENTS_EXTRACTION
            and context.requirements_xml
        ):
            self._save_requirements(context)

        elif (
            phase == WorkflowPhase.RELATED_TESTS and context.related_test_search
        ):
            with open(
                state_dir / "related_tests.json", "w", encoding="utf-8"
            ) as f:
                json.dump(context.related_test_search, f, indent=2)

        elif phase == WorkflowPhase.COVERAGE_AUDIT and context.audit_response:
            # The audit adds each requirement's verdict.
            self._save_requirements(context)
            audit_file = state_dir / "test_suggestions.json"
            with open(audit_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "audit_response": context.audit_response,
                        "suggestions": context.test_suggestions,
                    },
                    f,
                    indent=2,
                )
            # An earlier audit's plan and related tests don't belong with
            # these suggestions.
            (state_dir / "test_plan.json").unlink(missing_ok=True)
            if not context.related_test_search:
                (state_dir / "related_tests.json").unlink(missing_ok=True)

        elif phase == WorkflowPhase.PLANNING:
            with open(state_dir / "test_plan.json", "w", encoding="utf-8") as f:
                json.dump(context.test_plan, f, indent=2)

        elif phase == WorkflowPhase.GENERATION and context.generated_tests:
            tests_json = state_dir / "generated_tests.json"
            tests_data = [
                {
                    "path": str(p),
                    "content": c,
                    "suggestion": s,
                    "feature_mapping": context.feature_mappings.get(str(p)),
                    "run": context.run_records.get(str(p)),
                }
                for p, c, s in context.generated_tests
            ]
            with open(tests_json, "w", encoding="utf-8") as f:
                json.dump(tests_data, f, indent=2)

    async def _run_async_workflow(
        self, feature_id: str, disable_directory_inference: bool = False
    ) -> WorkflowContext:
        """Orchestrates the end-to-end WPT generation workflow."""
        context = None

        if self.config.resume_from:
            self.ui.success(
                f"Explicitly resuming workflow from: "
                f"{self.config.resume_from.value}"
            )
            context = self._hydrate_context(feature_id)
        elif self.config.resume:
            context = self._load_resume_state(feature_id)
            if context:
                self.ui.success(f"Resuming workflow for {feature_id}")

        if not context:
            context = WorkflowContext(feature_id=feature_id)

        phases_order = [
            WorkflowPhase.REQUIREMENTS_EXTRACTION,
            WorkflowPhase.RELATED_TESTS,
            WorkflowPhase.COVERAGE_AUDIT,
            WorkflowPhase.PLANNING,
            WorkflowPhase.GENERATION,
        ]

        def should_run(phase: WorkflowPhase | None, has_data: bool) -> bool:
            if self.config.resume_from:
                target_idx = phases_order.index(phase) if phase else -1
                resume_idx = phases_order.index(self.config.resume_from)
                return target_idx >= resume_idx
            return not has_data

        # Phase 1: Context Assembly. A resumed run whose saved state has no
        # Phase 1 output (a finished run deletes it) gathers it again, keeping
        # what the later phases saved. It makes no LLM calls.
        if should_run(None, bool(context.wpt_context)) or not context.metadata:
            assembled = await run_context_assembly(
                feature_id, self.config, self.ui
            )
            if not assembled:
                raise WorkflowError("Phase 1: Context Assembly failed.")
            if self.config.resume_from or self.config.resume:
                for name in _LATER_PHASE_FIELDS:
                    setattr(assembled, name, getattr(context, name))
            context = assembled

            self._save_resume_state(context)
            self._save_wpt_checkout(context)
            self._save_web_features_ref()

        # Runs that stop at the suggestions write no tests, so they need no
        # directory.
        if (
            not self.config.output_dir
            and not disable_directory_inference
            and not self.config.suggestions_only
            and not self.config.brief_suggestions
        ):
            from wptgen.utils import determine_output_directory

            try:
                self.config.output_dir = determine_output_directory(
                    context, self.config, self.ui
                )
            except ValueError as e:
                self.ui.error(str(e))
                raise WorkflowError(f"Directory inference failed: {e}") from e

        # Phase 2: Requirements Extraction
        if should_run(
            WorkflowPhase.REQUIREMENTS_EXTRACTION,
            bool(context.requirements_xml),
        ):
            if self.config.single_prompt_requirements:
                requirements_xml = await run_requirements_extraction(
                    context,
                    self.config,
                    self.llm,
                    self.ui,
                    self.jinja_env,
                    self.cache_dir,
                )
            elif self.config.detailed_requirements:
                requirements_xml = await run_requirements_extraction_iterative(
                    context,
                    self.config,
                    self.llm,
                    self.ui,
                    self.jinja_env,
                    self.cache_dir,
                )
            else:
                requirements_xml = (
                    await run_requirements_extraction_categorized(
                        context,
                        self.config,
                        self.llm,
                        self.ui,
                        self.jinja_env,
                        self.cache_dir,
                    )
                )
            if not requirements_xml:
                raise WorkflowError("Phase 2: Requirements Extraction failed.")
            context.requirements_xml = requirements_xml
            context.requirements = structured_requirements(context)
            self._save_resume_state(context)
            self._save_phase_artifacts(
                context, WorkflowPhase.REQUIREMENTS_EXTRACTION
            )
        elif context.requirements_xml and not context.requirements:
            context.requirements = structured_requirements(context)

        # Tests of the feature that aren't mapped to it, for the audit. An
        # audit without the option doesn't read those of an earlier run.
        audit_due = should_run(
            WorkflowPhase.COVERAGE_AUDIT, bool(context.audit_response)
        )
        if audit_due and not self.config.find_related_tests:
            context.related_test_search = {}
            if context.wpt_context:
                context.wpt_context.drop_related_tests()
        elif self.config.find_related_tests and (
            should_run(
                WorkflowPhase.RELATED_TESTS, bool(context.related_test_search)
            )
            or (audit_due and not context.related_test_search)
        ):
            context.related_test_search = await run_related_test_discovery(
                context, self.config, self.llm, self.ui, self.jinja_env
            )
            context.audit_response = None
            self._save_resume_state(context)
            self._save_phase_artifacts(context, WorkflowPhase.RELATED_TESTS)

        # Phase 3: Coverage Audit
        if should_run(
            WorkflowPhase.COVERAGE_AUDIT, bool(context.audit_response)
        ):
            audit_response = await run_coverage_audit(
                context, self.config, self.llm, self.ui, self.jinja_env
            )
            if not audit_response:
                raise WorkflowError("Phase 3: Coverage Audit failed.")
            context.audit_response = audit_response
            context.test_plan = {}
            self._build_test_suggestions(context)
            self._save_resume_state(context)
            self._save_phase_artifacts(context, WorkflowPhase.COVERAGE_AUDIT)
        elif context.audit_response and not any(
            "status" in requirement for requirement in context.requirements
        ):
            self._build_test_suggestions(context)

        if self.config.library_mode:
            from wptgen.phases.report_render import (
                MarkdownReportRenderer,
                SuggestionData,
            )

            rows = audit_rows(context)
            if rows:
                context.markdown_report = MarkdownReportRenderer().render(
                    rows,
                    [
                        SuggestionData(description=suggestion["description"])
                        for suggestion in context.test_suggestions
                    ],
                )
                self.ui.success("Generated Markdown report in context.")
            else:
                self.ui.warning("Failed to find audit verdicts for report.")

        # Skip Phase 4 if the user only wants the coverage audit report.
        if self.config.suggestions_only or self.config.brief_suggestions:
            await provide_coverage_report(context, self.config, self.ui)
            # Cleanup resume file if it exists, as this is a terminal
            # state for suggestions-only
            self._get_resume_file_path(feature_id).unlink(missing_ok=True)
            return context

        # Phase 4: User Selection & Generation
        if should_run(WorkflowPhase.GENERATION, bool(context.generated_tests)):
            import importlib.util

            if not importlib.util.find_spec("google.adk"):
                raise WorkflowError(
                    "Test generation requires `google-adk`. "
                    "Please install the full `wpt-gen` package instead of "
                    "`wpt-gen-lib`."
                )

            # The test files to write. A saved plan is made again if it was
            # for other suggestions or another output directory.
            if context.test_suggestions and (
                should_run(WorkflowPhase.PLANNING, bool(context.test_plan))
                or not plan_is_current(context, self.config)
            ):
                context.test_plan = await run_test_planning(
                    context, self.config, self.llm, self.ui, self.jinja_env
                )
                self._save_resume_state(context)
                self._save_phase_artifacts(context, WorkflowPhase.PLANNING)

            # An earlier run's records don't describe the new tests.
            context.run_records = {}
            context.unreported_tests = []
            generated_tests = await run_test_generation(
                context, self.config, self.llm, self.ui, self.jinja_env
            )
            context.generated_tests = generated_tests
            self._save_resume_state(context)
            self._save_phase_artifacts(context, WorkflowPhase.GENERATION)
            if context.agent_usage:
                usage_file = self._state_dir() / "agent_usage.json"
                with open(usage_file, "w", encoding="utf-8") as f:
                    json.dump(context.agent_usage, f, indent=2)
            # Generation resolves the manifest itself if Phase 1 was skipped.
            self._save_wpt_checkout(context)
        elif context.generated_tests:
            self.ui.success("Skipping Phase 4: Tests already generated.")

        # Phase 5: Map generated tests to the feature in WEB_FEATURES.yml.
        # Runs on resumed runs too; mapping an already mapped test is a no-op.
        if (
            context.generated_tests
            and self.config.map_web_features
            and not self.config.chromestatus
        ):
            self.mapping_report = run_web_features_mapping(
                context, self.config, self.ui, self._state_dir()
            )
            if self.mapping_report.problems:
                # Kept so --resume retries the mapping alone.
                return context

        # Final cleanup of resume file on success
        self._get_resume_file_path(feature_id).unlink(missing_ok=True)

        return context
