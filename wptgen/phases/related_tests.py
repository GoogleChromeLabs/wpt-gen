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

"""Related tests: tests in WPT that test the feature but aren't mapped to it.

The web-features manifest only finds tests mapped to the feature. Others test
it too: tests mapped to a broader feature, or left unmapped. One model call
picks search terms from the requirements, `git grep` finds the test files that
use them, those that link to a spec section the run read first, and a second
call judges which of those test a requirement. The audit then reads the
confirmed tests beside the mapped ones.
"""

import asyncio
import html
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape

from jinja2 import Environment

from wptgen.config import Config
from wptgen.context import gather_local_test_context
from wptgen.llm import LLMClient
from wptgen.metadata import WebFeaturesYmlError, classify_test_files
from wptgen.models import WorkflowContext, WorkflowError, WorkflowPhase
from wptgen.phases.utils import confirm_prompts, generate_safe
from wptgen.ui import UIProvider
from wptgen.utils import extract_xml_tag
from wptgen.web_features_manifest import (
    WebFeaturesManifestError,
    features_for_paths,
)

MAX_TERMS = 12
# Shorter terms match too much unrelated code.
MIN_TERM_LENGTH = 4
# Candidates the judge reads, and lines of each.
MAX_CANDIDATES = 40
MAX_EXCERPT_LINES = 40
EXCERPT_CONTEXT_LINES = 2
# Confirmed tests the audit reads in full.
MAX_RELATED_TESTS = 20
GREP_TIMEOUT_SECONDS = 120

TEST_SUFFIXES = (".html", ".htm", ".xhtml", ".xht", ".svg", ".js")
# Directories and names that hold no tests.
_NOT_TEST_RE = re.compile(
    r"(^|/)(resources|support|reference|tools|docs)/|-ref\.|-notref\."
)
_TERM_RE = re.compile(r"(?s)<term>(.*?)</term>")
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_HELP_REL_RE = re.compile(r"""\brel\s*=\s*["']?help\b""", re.IGNORECASE)
_HREF_RE = re.compile(r"""\bhref\s*=\s*["']?([^"'\s>]+)""", re.IGNORECASE)
_RELATED_RE = re.compile(
    r'(?s)<related_test\s+path="([^"]+)"\s*>(.*?)</related_test>'
)
_ID_SEPARATOR_RE = re.compile(r"[\s,]+")


def parse_terms(response: str) -> list[str]:
    """The distinct search terms in the model's response, at most MAX_TERMS."""
    terms: list[str] = []
    for term in _TERM_RE.findall(
        extract_xml_tag(response, "search_terms") or ""
    ):
        # Whole-word matching misses a leading colon after an element name.
        term = html.unescape(term).strip().strip("`").lstrip(":")
        if len(term) >= MIN_TERM_LENGTH and term not in terms:
            terms.append(term)
    return terms[:MAX_TERMS]


def grep_terms(wpt_root: Path, terms: list[str]) -> dict[str, dict[str, int]]:
    """Counts each term's matches per tracked file, as whole words.

    Raises:
      WorkflowError: If `git grep` fails.
    """
    # Every option that git config can set and that changes the output is set.
    command = ["git", "-C", str(wpt_root), "-c", "grep.fullName=false", "grep"]
    command += ["-I", "-F", "-w", "-o", "-z"]
    command += ["--no-color", "--no-line-number", "--no-column"]
    for term in terms:
        command += ["-e", term]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=GREP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WorkflowError(
            f"Searching WPT for related tests failed: {e}"
        ) from e
    # Exit status 1 means nothing matched.
    if result.returncode not in (0, 1):
        raise WorkflowError(
            "Searching WPT for related tests failed: " + result.stderr.strip()
        )
    hits: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for line in result.stdout.split("\n"):
        path, _, term = line.partition("\0")
        if path and term in terms:
            hits[path][term] += 1
    return hits


def rank_candidates(
    hits: dict[str, dict[str, int]], exclude: set[str]
) -> list[str]:
    """Possible test files, most distinct terms first, then most matches."""
    paths = [
        path
        for path in hits
        if path.endswith(TEST_SUFFIXES)
        and not _NOT_TEST_RE.search(path)
        and path not in exclude
    ]
    return sorted(
        paths,
        key=lambda p: (-len(hits[p]), -sum(hits[p].values()), p),
    )


def help_links(text: str) -> list[str]:
    """The URLs of a test's `<link rel="help">` spec links."""
    return [
        href
        for tag in _LINK_TAG_RE.findall(text)
        if _HELP_REL_RE.search(tag)
        for href in _HREF_RE.findall(tag)
    ]


def help_fragments(text: str) -> set[str]:
    """The fragments of a test's `<link rel="help">` spec links."""
    return {
        link.split("#", 1)[1] for link in help_links(text) if "#" in link
    } - {""}


def _spec_sections(context: WorkflowContext) -> set[str]:
    """The ids of the spec sections the run read, and of the anchors in them."""
    sections = {
        urlparse(url).fragment for url in context.spec_contents or {}
    } | {
        anchor
        for anchors in context.spec_anchors.values()
        for _, anchor in anchors
    }
    sections.discard("")
    return sections


def excerpt(text: str, terms: list[str]) -> str:
    """The numbered lines around each match, at most MAX_EXCERPT_LINES."""
    pattern = re.compile(
        "|".join(rf"(?<!\w){re.escape(term)}(?!\w)" for term in terms)
    )
    lines = text.splitlines()
    shown: list[int] = []
    for i, line in enumerate(lines):
        if pattern.search(line):
            start = max(0, i - EXCERPT_CONTEXT_LINES)
            end = min(len(lines), i + EXCERPT_CONTEXT_LINES + 1)
            shown += [n for n in range(start, end) if n not in shown]
        if len(shown) >= MAX_EXCERPT_LINES:
            break
    out: list[str] = []
    previous = -1
    for n in shown[:MAX_EXCERPT_LINES]:
        if previous >= 0 and n != previous + 1:
            out.append("...")
        out.append(f"{n + 1}: {lines[n]}")
        previous = n
    return "\n".join(out)


def parse_related_tests(
    response: str, candidates: list[str], requirement_ids: list[str]
) -> list[dict[str, Any]]:
    """The candidates the judge found testing a requirement, in candidate
    order. Unknown paths and requirement ids are dropped."""
    known_ids = set(requirement_ids)
    judged: dict[str, dict[str, Any]] = {}
    for path, block in _RELATED_RE.findall(
        extract_xml_tag(response, "related_tests") or ""
    ):
        path = html.unescape(path).strip()
        covers = [
            req_id
            for req_id in _ID_SEPARATOR_RE.split(
                extract_xml_tag(block, "covers") or ""
            )
            if req_id in known_ids
        ]
        if path in candidates and covers and path not in judged:
            judged[path] = {
                "path": path,
                "covers": covers,
                "reason": html.unescape(
                    (extract_xml_tag(block, "reason") or "").strip()
                ),
            }
    return [judged[path] for path in candidates if path in judged]


def _requirements_xml(context: WorkflowContext) -> str:
    rows = [
        f'  <requirement id="{escape(r["id"])}">'
        + escape(r["description"])
        + "</requirement>"
        for r in context.requirements
    ]
    return "\n".join(["<requirements_list>", *rows, "</requirements_list>"])


async def run_related_test_discovery(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
) -> dict[str, Any]:
    """Finds tests in WPT that test the requirements but aren't mapped to the
    feature, and adds them to the tests the audit reads.

    Returns:
      What was searched for and found, saved as `related_tests.json`: the
      search `terms`, each `candidate` with the terms it matched, and each
      `related` test with the requirements it `covers`, the judge's `reason`
      and the features it's `mapped_to` today.
    """
    if not config.wpt_path or context.wpt_context is None:
        ui.warning("Finding related tests needs a local WPT checkout.")
        return {}
    wpt_root = Path(config.wpt_path).resolve()
    wpt_context = context.wpt_context
    # A repeated search replaces the related tests of an earlier one.
    wpt_context.drop_related_tests()
    model = config.get_model_for_phase(WorkflowPhase.RELATED_TESTS)
    requirements_xml = _requirements_xml(context)
    feature_name = context.metadata.name if context.metadata else None

    ui.print("\nFinding related tests that aren't mapped to the feature...")
    terms_prompt = jinja_env.get_template("related_tests_terms.jinja").render(
        feature_id=context.feature_id,
        feature_name=feature_name,
        requirements_xml=requirements_xml,
    )
    terms_system = jinja_env.get_template(
        "related_tests_terms_system.jinja"
    ).render(max_terms=MAX_TERMS)
    await confirm_prompts(
        [(terms_prompt, "Related Test Search Terms")],
        "Related Test Search Terms",
        llm,
        ui,
        config,
        model=model,
    )
    terms = parse_terms(
        await generate_safe(
            terms_prompt,
            "Related Test Search Terms",
            llm,
            ui,
            config,
            system_instruction=terms_system,
            model=model,
        )
    )
    if not terms:
        ui.warning("No search terms for related tests; skipping the search.")
        return {"terms": [], "candidates": [], "related": []}
    ui.info("Searching WPT for: " + ", ".join(terms))

    hits = await asyncio.to_thread(grep_terms, wpt_root, terms)
    mapped = {
        Path(path).resolve().relative_to(wpt_root).as_posix()
        for path in wpt_context.test_contents
        if Path(path).resolve().is_relative_to(wpt_root)
    }
    ranked = rank_candidates(hits, mapped)
    # Tests that link to a section the run read come first. CSS tests carry
    # such links, and a single search term ranks most candidates the same.
    sections = _spec_sections(context)
    if sections:
        linked = {
            path
            for path in ranked
            if help_fragments(
                (wpt_root / path).read_text(encoding="utf-8", errors="replace")
            )
            & sections
        }
        ranked.sort(key=lambda path: path not in linked)
    try:
        types = classify_test_files(
            wpt_root,
            ranked[: MAX_CANDIDATES * 2],
            config.wpt_tools_path,
            config.python_command,
        )
    except WebFeaturesYmlError as e:
        raise WorkflowError(str(e)) from e
    candidates = [p for p in ranked if types.get(p, "support") != "support"][
        :MAX_CANDIDATES
    ]
    result: dict[str, Any] = {
        "terms": terms,
        "candidates": [
            {"path": path, "terms": dict(hits[path])} for path in candidates
        ],
        "related": [],
    }
    if not candidates:
        ui.info("No unmapped tests use these terms.")
        return result

    judge_prompt = jinja_env.get_template("related_tests_judge.jinja").render(
        feature_id=context.feature_id,
        requirements_xml=requirements_xml,
        candidates=[
            {
                "path": path,
                "excerpt": excerpt(
                    (wpt_root / path).read_text(
                        encoding="utf-8", errors="replace"
                    ),
                    terms,
                ),
            }
            for path in candidates
        ],
    )
    judge_system = jinja_env.get_template(
        "related_tests_judge_system.jinja"
    ).render()
    task_name = f"Related Test Judging ({len(candidates)} candidates)"
    await confirm_prompts(
        [(judge_prompt, task_name)],
        "Related Test Judging",
        llm,
        ui,
        config,
        model=model,
    )
    related = parse_related_tests(
        await generate_safe(
            judge_prompt,
            task_name,
            llm,
            ui,
            config,
            system_instruction=judge_system,
            model=model,
        ),
        candidates,
        [r["id"] for r in context.requirements],
    )[:MAX_RELATED_TESTS]

    if context.web_features_manifest:
        try:
            mapped_to = features_for_paths(
                context.web_features_manifest.path,
                [test["path"] for test in related],
            )
        except WebFeaturesManifestError as e:
            ui.warning(f"Could not read the related tests' mappings: {e}")
            mapped_to = {}
        for test in related:
            test["mapped_to"] = mapped_to.get(test["path"], [])
    result["related"] = related

    for test in related:
        covers = ", ".join(test["covers"])
        ui.info("Related: " + test["path"] + f" ({covers})")
    if not related:
        ui.info("None of the candidates tests a requirement.")
        return result

    found = await asyncio.to_thread(
        gather_local_test_context,
        [str(wpt_root / test["path"]) for test in related],
        str(wpt_root),
    )
    for path, contents in found.test_contents.items():
        wpt_context.test_contents[path] = contents
        wpt_context.related_tests.append(path)
    wpt_context.dependency_contents.update(found.dependency_contents)
    wpt_context.test_to_deps.update(found.test_to_deps)
    ui.success(
        f"The audit will also read {len(found.test_contents)} related "
        "test(s) not mapped to the feature."
    )
    return result
