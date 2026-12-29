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
import posixpath
import re
from collections import Counter
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from jinja2 import Environment
from rich.markup import escape as escape_markup

from wptgen.config import Config
from wptgen.llm import LLMClient
from wptgen.models import WorkflowContext, WorkflowError, WorkflowPhase
from wptgen.phases.context_assembly import ensure_web_features_manifest
from wptgen.phases.mapping import unknown_features
from wptgen.phases.related_tests import NOT_TEST_RE
from wptgen.phases.suggestions import repository_paths, to_suggestion_xml
from wptgen.phases.utils import confirm_prompts, generate_safe
from wptgen.ui import UIProvider
from wptgen.utils import directory_listing, extract_xml_tag
from wptgen.web_features_manifest import (
    WebFeaturesManifestError,
    features_for_paths,
    load_manifest_data,
)

# Existing tests listed for the planner.
MAX_EXISTING_TESTS = 20
# Existing tests passed to each generator agent as examples to start from.
MAX_RELATED_TESTS = 3

_ENTRY_RE = re.compile(r"(?s)<entry>(.*?)</entry>")
_ALSO_CHECKS_RE = re.compile(
    r'(?s)<also_checks\s+feature="([^"]+)"\s*>(.*?)</also_checks>'
)
_SKIPPED_RE = re.compile(
    r'(?s)<requirement\s+id="([^"]+)"\s*>(.*?)</requirement>'
)
# A test named in an approach, with or without its directory. Other `.js`
# files are helpers.
_TEST_RE = re.compile(
    r"[\w./-]+\.(?:x?html?|xht|svg|(?:any|window|worker)\.js)\b"
)
_ID_SEPARATOR_RE = re.compile(r"[\s,]+")


def _related_paths(context: WorkflowContext) -> list[str]:
    """The tests the related-test search found, as paths from the WPT root."""
    return [
        test["path"] for test in context.related_test_search.get("related", [])
    ]


def _target_directory(
    context: WorkflowContext, config: Config, wpt_root: Path
) -> str | None:
    """Where new tests go, as a path from the WPT root: the output directory
    if one is set, or else the directory with most of the tests mapped to the
    feature, or with most of the related tests if none are mapped."""
    if config.output_dir:
        output_dir = Path(config.output_dir).resolve()
        if output_dir.is_relative_to(wpt_root):
            return output_dir.relative_to(wpt_root).as_posix()
        return None
    related = _related_paths(context)
    audited = repository_paths(
        context.wpt_context.test_contents if context.wpt_context else [],
        wpt_root,
    )
    tests = [test for test in audited if test not in related] or related
    directories = Counter(posixpath.dirname(test) for test in tests)
    return directories.most_common(1)[0][0] if directories else None


def _covering_tests(
    context: WorkflowContext, wpt_root: Path
) -> dict[str, list[dict[str, Any]]]:
    """The tests the audit cited, most cited first, with the requirements
    each covers, then the related tests it didn't cite."""
    covers: dict[str, list[dict[str, Any]]] = {}
    for requirement in context.requirements:
        if requirement.get("status") == "covered":
            for test in requirement.get("tests", []):
                covers.setdefault(test, []).append(requirement)
    tests = dict(sorted(covers.items(), key=lambda item: -len(item[1])))
    for test in _related_paths(context):
        tests.setdefault(test, [])
    return {
        test: requirements
        for test, requirements in tests.items()
        if (wpt_root / test).is_file()
    }


def _named_tests(
    entry: dict[str, Any], directories: list[str], wpt_root: Path
) -> list[str]:
    """The existing tests the entry's approach names, in order. A name that
    isn't a path from the WPT root is looked for in `directories`."""
    tests = []
    for name in _TEST_RE.findall(entry["approach"]):
        paths = [
            posixpath.normpath(posixpath.join(directory, name.lstrip("/")))
            for directory in ("", *directories)
        ]
        tests += [
            path
            for path in paths
            if not path.startswith("..")
            and not NOT_TEST_RE.search(path)
            and (wpt_root / path).is_file()
        ][:1]
    return tests


def _tests_to_start_from(
    entry: dict[str, Any],
    categories: set[str],
    covering: dict[str, list[dict[str, Any]]],
    target_directory: str | None,
    wpt_root: Path,
) -> list[str]:
    """The existing tests the entry's writer can start from: those its
    approach names, then those covering requirements in the same categories,
    then the others."""

    def other_category(test: str) -> bool:
        return all(r["category"] not in categories for r in covering[test])

    directories = [
        posixpath.dirname(entry["file"]),
        target_directory or "",
        *map(posixpath.dirname, covering),
    ]
    named = _named_tests(entry, directories, wpt_root)
    tests = dict.fromkeys([*named, *sorted(covering, key=other_category)])
    return [test for test in tests if test != entry["file"]][:MAX_RELATED_TESTS]


def _drop_unknown_features(
    context: WorkflowContext,
    config: Config,
    entries: list[dict[str, Any]],
    ui: UIProvider,
) -> None:
    """Drops the features entries also check that web-features doesn't have:
    mapping a test to one fails."""
    features = {c["feature"] for entry in entries for c in entry["also_checks"]}
    try:
        manifest = context.web_features_manifest
        known = set(load_manifest_data(manifest.path)) if manifest else set()
        unknown = unknown_features(features, known, config.web_features_ref)
    except (WebFeaturesManifestError, WorkflowError) as e:
        ui.warning(f"Could not check the features the plan names: {e}")
        return
    for feature in unknown:
        ui.warning(
            escape_markup(f"The plan names an unknown web feature {feature}.")
        )
    for entry in entries:
        entry["also_checks"] = [
            c for c in entry["also_checks"] if c["feature"] not in unknown
        ]


def _mapped_features(
    context: WorkflowContext, config: Config, paths: list[str], ui: UIProvider
) -> dict[str, list[str]]:
    """The features each test is mapped to. Empty for ChromeStatus features,
    which have no web-features ID to compare them with."""
    if not context.web_features_manifest or not paths or config.chromestatus:
        return {}
    try:
        return features_for_paths(context.web_features_manifest.path, paths)
    except WebFeaturesManifestError as e:
        ui.warning(f"Could not read the existing tests' mappings: {e}")
        return {}


def with_existing_files(
    context: WorkflowContext, config: Config, ui: UIProvider
) -> list[dict[str, Any]]:
    """The plan's entries, each with whether it `extends` a file that is in
    the checkout now, and the other features that file is `mapped_to`."""
    assert config.wpt_path is not None
    wpt_root = Path(config.wpt_path)
    entries = context.test_plan["entries"]
    existing = [
        entry["file"]
        for entry in entries
        if entry["file"] and (wpt_root / entry["file"]).is_file()
    ]
    mapped_to = _mapped_features(context, config, existing, ui)
    return [
        {
            **entry,
            "extends": entry["file"] in existing,
            "mapped_to": [
                feature
                for feature in mapped_to.get(entry["file"], [])
                if feature != context.feature_id
            ],
        }
        for entry in entries
    ]


def _planned_file(block: str, problems: list[str]) -> str:
    """The entry's file, as a path from the WPT root; empty if it has none
    or the path leaves the checkout."""
    file = html.unescape(extract_xml_tag(block, "file") or "").strip()
    path = posixpath.normpath(file.lstrip("/")) if file.strip("/") else "."
    if path == "." or path.startswith("..") or file.endswith("/"):
        if file:
            problems.append(f"The plan names {file}, which isn't a test file.")
        return ""
    return path


def parse_test_plan(
    response: str, requirement_ids: list[str]
) -> tuple[dict[str, Any], list[str]]:
    """Reads the planner's response into a plan that places every
    requirement exactly once.

    Returns the plan and a message for each problem fixed on the way:
    unknown or repeated requirement ids are dropped, entries for the same
    file are merged, and a requirement the plan leaves out gets an entry of
    its own.

    Raises:
      WorkflowError: If the response has no test plan.
    """
    plan_xml = extract_xml_tag(response, "test_plan")
    if plan_xml is None:
        raise WorkflowError("Test planning returned no <test_plan>.")
    placed: set[str] = set()
    problems: list[str] = []

    def take(req_id: str) -> bool:
        if req_id not in requirement_ids:
            problems.append(f"The plan names an unknown requirement {req_id}.")
            return False
        if req_id in placed:
            problems.append(f"The plan places {req_id} more than once.")
            return False
        placed.add(req_id)
        return True

    entries: list[dict[str, Any]] = []
    for block in _ENTRY_RE.findall(plan_xml):
        covers = [
            req_id
            for req_id in _ID_SEPARATOR_RE.split(
                extract_xml_tag(block, "covers") or ""
            )
            if req_id and take(req_id)
        ]
        if not covers:
            continue
        entry: dict[str, Any] = {
            "file": _planned_file(block, problems),
            "covers": covers,
            "approach": html.unescape(extract_xml_tag(block, "approach") or ""),
            "also_checks": [
                {
                    "feature": html.unescape(feature).strip(),
                    "reason": html.unescape(reason).strip(),
                }
                for feature, reason in _ALSO_CHECKS_RE.findall(block)
            ],
        }
        same_file = next(
            (e for e in entries if e["file"] and e["file"] == entry["file"]),
            None,
        )
        if same_file:
            problems.append(
                "The plan has two entries for " + entry["file"] + "."
            )
            same_file["covers"] += covers
            same_file["approach"] = " ".join(
                filter(None, (same_file["approach"], entry["approach"]))
            )
            same_file["also_checks"] += entry["also_checks"]
        else:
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
            entries.append(
                {
                    "file": "",
                    "covers": [req_id],
                    "approach": "",
                    "also_checks": [],
                }
            )
    return {"entries": entries, "skipped": skipped}, problems


def plan_is_current(context: WorkflowContext, config: Config) -> bool:
    """Whether the saved plan places exactly the run's suggestions, in the
    output directory if one is set."""
    plan = context.test_plan
    planned = [
        req_id
        for entry in plan.get("entries", [])
        for req_id in entry["covers"]
    ]
    planned += [item["requirement_id"] for item in plan.get("skipped", [])]
    if sorted(planned) != sorted(
        s["requirement_id"] for s in context.test_suggestions
    ):
        return False
    if not config.output_dir or not config.wpt_path:
        return True
    wpt_root = Path(config.wpt_path).resolve()
    directory = _target_directory(context, config, wpt_root)
    return bool(plan.get("target_directory") == directory)


async def run_test_planning(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
) -> dict[str, Any]:
    """Groups the test suggestions into plan entries, one per test file.

    A single suggestion needs no model call: it is its own entry.

    Returns:
      The plan, saved as `test_plan.json`: the `target_directory` for new
      files, the `entries` and the requirements `skipped`, with a reason.
      Each entry has its `file`, the requirements it `covers`, an `approach`
      and any other features it `also_checks`. Its `related_tests` are
      existing tests to start from.
    """
    if not config.wpt_path:
        raise WorkflowError("Test planning needs a local WPT checkout.")
    wpt_root = Path(config.wpt_path).resolve()
    # The one recorded for a resumed run may no longer be cached.
    await ensure_web_features_manifest(context, config, ui)
    suggestions = context.test_suggestions
    target_directory = _target_directory(context, config, wpt_root)
    covering = _covering_tests(context, wpt_root)

    if len(suggestions) == 1:
        plan, problems = parse_test_plan(
            "<test_plan><entry><covers>"
            + suggestions[0]["requirement_id"]
            + "</covers></entry></test_plan>",
            [suggestions[0]["requirement_id"]],
        )
    else:
        plan, problems = await _request_plan(
            context, config, llm, ui, jinja_env, target_directory, covering
        )
    for problem in problems:
        ui.warning(escape_markup(problem))

    categories = {s["requirement_id"]: s["category"] for s in suggestions}
    for entry in plan["entries"]:
        entry["also_checks"] = [
            check
            for check in entry["also_checks"]
            if check["feature"] != context.feature_id
        ]
        entry["related_tests"] = _tests_to_start_from(
            entry,
            {categories[req_id] for req_id in entry["covers"]},
            covering,
            target_directory,
            wpt_root,
        )
    _drop_unknown_features(context, config, plan["entries"], ui)
    return {"target_directory": target_directory, **plan}


async def _request_plan(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
    target_directory: str | None,
    covering: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, Any], list[str]]:
    """Asks the model for a plan; returns what `parse_test_plan` does."""
    assert config.wpt_path is not None
    tests = list(covering)[:MAX_EXISTING_TESTS]
    mapped_to = _mapped_features(context, config, tests, ui)
    checks = {
        test["path"]: test.get("reason", "")
        for test in context.related_test_search.get("related", [])
    }
    prompt = jinja_env.get_template("test_planning.jinja").render(
        feature_id=context.feature_id,
        feature_name=context.metadata.name if context.metadata else None,
        target_directory=target_directory,
        fixed_directory=bool(config.output_dir),
        directory_listing=directory_listing(
            Path(config.wpt_path), target_directory
        ),
        existing_tests=[
            {
                "path": escape(test),
                "mapped_to": escape(", ".join(mapped_to.get(test, []))),
                "covers": [
                    escape(
                        requirement["id"] + ": " + requirement["description"]
                    )
                    for requirement in covering[test]
                ],
                "checks": escape(checks.get(test, "")),
            }
            for test in tests
        ],
        suggestions=[
            to_suggestion_xml(
                s, context.metadata.specs if context.metadata else None
            )
            for s in context.test_suggestions
        ],
    )
    system_prompt = jinja_env.get_template(
        "test_planning_system.jinja"
    ).render()
    model = config.get_model_for_phase(WorkflowPhase.PLANNING)
    ui.print("\nPlanning the test files...")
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
    return parse_test_plan(
        response, [s["requirement_id"] for s in context.test_suggestions]
    )


def plan_entry_xml(
    entry: dict[str, Any],
    target_directory: str | None,
    suggestions_by_id: dict[str, dict[str, Any]],
    feature_id: str | None,
    spec_urls: list[str],
) -> str:
    """The <test_plan_entry> block a generator agent receives."""
    tags = [
        ("file", entry["file"]),
        ("extends", "true" if entry["extends"] else None),
        ("approach", entry["approach"]),
        ("feature_id", feature_id),
        *[
            ("also_checks", check["feature"] + ": " + check["reason"])
            for check in entry["also_checks"]
        ],
        *[("related_test", test) for test in entry["related_tests"]],
        ("target_directory", target_directory),
    ]
    lines = [
        f"  <{tag}>{escape(value)}</{tag}>" for tag, value in tags if value
    ]
    blocks = [
        to_suggestion_xml(suggestions_by_id[req_id], spec_urls)
        for req_id in entry["covers"]
    ]
    return "\n".join(
        ["<test_plan_entry>", *lines, *blocks, "</test_plan_entry>"]
    )
