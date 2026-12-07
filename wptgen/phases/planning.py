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

"""Test planning: groups the test suggestions into the files writers implement.

Suggestions stay one per uncovered requirement, so the audit and benchmarks
see each requirement on its own. One model call groups them into plan entries,
each a test file and the requirements it covers, and wpt-gen checks that every
suggestion is placed exactly once.
"""

import html
import re
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from jinja2 import Environment

from wptgen.config import Config
from wptgen.llm import LLMClient
from wptgen.models import WorkflowContext, WorkflowError, WorkflowPhase
from wptgen.phases.suggestions import MAX_RELATED_TESTS, to_suggestion_xml
from wptgen.phases.utils import confirm_prompts, generate_safe
from wptgen.ui import UIProvider
from wptgen.utils import extract_xml_tag
from wptgen.web_features_manifest import (
    WebFeaturesManifestError,
    features_for_paths,
)

# Entries of the target directory listed for the planner.
MAX_LISTING_ENTRIES = 200
# Existing tests listed for the planner.
MAX_EXISTING_TESTS = 20

_ENTRY_RE = re.compile(r"(?s)<entry>(.*?)</entry>")
_ALSO_CHECKS_RE = re.compile(
    r'(?s)<also_checks\s+feature="([^"]+)"\s*>(.*?)</also_checks>'
)
_SKIPPED_RE = re.compile(
    r'(?s)<requirement\s+id="([^"]+)"\s*>(.*?)</requirement>'
)
_ID_SEPARATOR_RE = re.compile(r"[\s,]+")


def _directory_listing(wpt_root: Path, directory: str | None) -> str | None:
    """The directory's entries, one per line, directories with a `/`."""
    if not directory:
        return None
    target = (wpt_root / directory).resolve()
    if not target.is_relative_to(wpt_root.resolve()) or not target.is_dir():
        return None
    names = [
        e.name + ("/" if e.is_dir() else "") for e in sorted(target.iterdir())
    ]
    if len(names) > MAX_LISTING_ENTRIES:
        rest = len(names) - MAX_LISTING_ENTRIES
        names = names[:MAX_LISTING_ENTRIES] + [f"... and {rest} more"]
    return "\n".join(names)


def _mapped_features(
    context: WorkflowContext, paths: list[str]
) -> dict[str, list[str]]:
    """The features each test is mapped to; empty if the web-features
    manifest can't be read."""
    if not context.web_features_manifest or not paths:
        return {}
    try:
        return features_for_paths(context.web_features_manifest.path, paths)
    except WebFeaturesManifestError:
        return {}


def _existing_tests(
    context: WorkflowContext, wpt_root: Path | None
) -> list[dict[str, Any]]:
    """The tests the audit cited as covering requirements, most cited first,
    each with the requirements it covers, then the related tests it didn't
    cite. Related tests carry what the search found them checking."""
    covers: dict[str, list[str]] = {}
    for requirement in context.requirements:
        if requirement.get("status") != "covered":
            continue
        for test in requirement.get("tests", []):
            covers.setdefault(test, []).append(
                escape(requirement["id"] + ": " + requirement["description"])
            )
    tests = sorted(covers, key=lambda test: -len(covers[test]))
    checks: dict[str, str] = {}
    for related in context.related_test_search.get("related", []):
        checks[related["path"]] = escape(related.get("reason", ""))
        if related["path"] not in covers:
            tests.append(related["path"])
    if wpt_root is not None:
        tests = [test for test in tests if (wpt_root / test).is_file()]
    tests = tests[:MAX_EXISTING_TESTS]
    mapped_to = _mapped_features(context, tests)
    return [
        {
            "path": escape(test),
            "mapped_to": escape(", ".join(mapped_to.get(test, []))),
            "covers": covers.get(test, []),
            "checks": checks.get(test),
        }
        for test in tests
    ]


def parse_test_plan(
    response: str, requirement_ids: list[str]
) -> tuple[dict[str, Any], list[str]]:
    """Reads the planner's response into a plan that places every
    requirement exactly once.

    Returns the plan and a message for each problem fixed on the way:
    unknown or repeated requirement ids are dropped, and a requirement the
    plan leaves out gets an entry of its own.

    Raises:
      WorkflowError: If the response has no test plan.
    """
    plan_xml = extract_xml_tag(response, "test_plan")
    if plan_xml is None:
        raise WorkflowError("Test planning returned no <test_plan>.")
    known = set(requirement_ids)
    placed: set[str] = set()
    problems: list[str] = []

    def take(req_id: str) -> bool:
        if req_id not in known:
            problems.append(f"The plan names an unknown requirement {req_id}.")
            return False
        if req_id in placed:
            problems.append(f"The plan places {req_id} more than once.")
            return False
        placed.add(req_id)
        return True

    entries = []
    for block in _ENTRY_RE.findall(plan_xml):
        covers = [
            req_id
            for req_id in _ID_SEPARATOR_RE.split(
                extract_xml_tag(block, "covers") or ""
            )
            if req_id and take(req_id)
        ]
        if covers:
            entry: dict[str, Any] = {
                "file": html.unescape(extract_xml_tag(block, "file") or ""),
                "covers": covers,
                "approach": html.unescape(
                    extract_xml_tag(block, "approach") or ""
                ),
            }
            also_checks = [
                {
                    "feature": html.unescape(feature).strip(),
                    "reason": html.unescape(reason).strip(),
                }
                for feature, reason in _ALSO_CHECKS_RE.findall(block)
            ]
            if also_checks:
                entry["also_checks"] = also_checks
            entries.append(entry)
    skipped = [
        {"requirement_id": req_id, "reason": html.unescape(reason.strip())}
        for req_id, reason in _SKIPPED_RE.findall(
            extract_xml_tag(plan_xml, "skipped") or ""
        )
        if take(req_id)
    ]
    for req_id in requirement_ids:
        if req_id not in placed:
            problems.append(
                f"The plan left out {req_id}; it gets its own test."
            )
            entries.append({"file": "", "covers": [req_id], "approach": ""})
    return {"entries": entries, "skipped": skipped}, problems


def plan_matches(
    plan: dict[str, Any], suggestions: list[dict[str, Any]]
) -> bool:
    """Whether a plan places exactly these suggestions."""
    planned = [
        req_id
        for entry in plan.get("entries", [])
        for req_id in entry["covers"]
    ]
    planned += [item["requirement_id"] for item in plan.get("skipped", [])]
    return sorted(planned) == sorted(s["requirement_id"] for s in suggestions)


async def run_test_planning(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
) -> dict[str, Any]:
    """Groups the test suggestions into plan entries, one per test file.

    A single suggestion needs no model call: it is its own entry. An entry
    `extends` an existing test if its file is already in the checkout, and
    records the features that test is `mapped_to`.
    """
    suggestions = context.test_suggestions
    requirement_ids = [s["requirement_id"] for s in suggestions]
    if len(suggestions) <= 1:
        return {
            "entries": (
                [
                    {
                        "file": "",
                        "covers": requirement_ids,
                        "approach": "",
                        "extends": False,
                    }
                ]
                if suggestions
                else []
            ),
            "skipped": [],
        }
    wpt_root = Path(config.wpt_path) if config.wpt_path else None

    spec_urls = context.metadata.specs if context.metadata else []
    target_directory = next(
        (
            s["target_directory"]
            for s in suggestions
            if s.get("target_directory")
        ),
        None,
    )
    prompt = jinja_env.get_template("test_planning.jinja").render(
        feature_id=context.feature_id,
        feature_name=context.metadata.name if context.metadata else None,
        target_directory=target_directory,
        directory_listing=(
            _directory_listing(wpt_root, target_directory) if wpt_root else None
        ),
        existing_tests=_existing_tests(context, wpt_root),
        suggestions=[
            to_suggestion_xml(s, None, spec_urls) for s in suggestions
        ],
    )
    system_prompt = jinja_env.get_template(
        "test_planning_system.jinja"
    ).render()
    model = config.get_model_for_phase(WorkflowPhase.PLANNING)
    await confirm_prompts(
        [(prompt, "Test Planning")],
        "Test Planning",
        llm,
        ui,
        config,
        model=model,
    )
    response = await generate_safe(
        prompt,
        "Test Planning",
        llm,
        ui,
        config,
        system_instruction=system_prompt,
        model=model,
    )
    plan, problems = parse_test_plan(response, requirement_ids)
    for problem in problems:
        ui.warning(problem)
    for entry in plan["entries"]:
        also_checks = [
            check
            for check in entry.pop("also_checks", [])
            if check["feature"] != context.feature_id
        ]
        if also_checks:
            entry["also_checks"] = also_checks
        entry["extends"] = bool(
            entry["file"] and wpt_root and (wpt_root / entry["file"]).is_file()
        )
    mapped_to = _mapped_features(
        context, [e["file"] for e in plan["entries"] if e["extends"]]
    )
    for entry in plan["entries"]:
        if entry["extends"]:
            entry["mapped_to"] = mapped_to.get(entry["file"], [])
    return plan


def plan_entry_xml(
    entry: dict[str, Any],
    suggestions_by_id: dict[str, dict[str, Any]],
    feature_id: str | None,
    spec_urls: list[str],
) -> str:
    """The <test_plan_entry> block a generator agent receives."""
    covered = [suggestions_by_id[req_id] for req_id in entry["covers"]]
    related: list[str] = []
    for suggestion in covered:
        for test in suggestion.get("related_tests") or []:
            if test not in related:
                related.append(test)
    target_directory = next(
        (s["target_directory"] for s in covered if s.get("target_directory")),
        None,
    )
    tags = [
        ("file", entry.get("file")),
        ("extends", "true" if entry.get("extends") else None),
        ("approach", entry.get("approach")),
        ("feature_id", feature_id),
        *[
            ("also_checks", check["feature"] + ": " + check["reason"])
            for check in entry.get("also_checks", [])
        ],
        *[("related_test", test) for test in related[:MAX_RELATED_TESTS]],
        ("target_directory", target_directory),
    ]
    lines = [
        f"  <{tag}>{escape(value)}</{tag}>" for tag, value in tags if value
    ]
    blocks = [
        to_suggestion_xml(
            {**suggestion, "related_tests": [], "target_directory": None},
            None,
            spec_urls,
        )
        for suggestion in covered
    ]
    return "\n".join(
        ["<test_plan_entry>", *lines, *blocks, "</test_plan_entry>"]
    )
