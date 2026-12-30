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

"""Tests for finding related tests that aren't mapped to the feature."""

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from jinja2 import Environment, FileSystemLoader
from pytest_mock import MockerFixture

from wptgen.config import TEMPLATE_DIR, Config
from wptgen.models import WorkflowContext, WPTContext
from wptgen.phases.related_tests import (
    excerpt,
    grep_terms,
    help_fragments,
    parse_related_tests,
    parse_terms,
    rank_candidates,
    run_related_test_discovery,
)


def test_parse_terms() -> None:
    """Terms are unescaped and deduplicated; short ones are dropped."""
    response = (
        "<search_terms><term>`AudioListener`</term><term>setOrientation"
        "</term><term>AudioListener</term><term>pos</term>"
        "<term>::backdrop</term></search_terms>"
    )

    assert parse_terms(response) == [
        "AudioListener",
        "setOrientation",
        "backdrop",
    ]


def test_grep_terms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Paths are relative to the WPT root, whatever the user's git config,
    and a term can hold a colon."""
    root = tmp_path / "src" / "wpt"
    root.mkdir(parents=True)
    (root / "a.html").write_text("display: flow-root\nflow-roots")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    settings = {
        "grep.lineNumber": "true",
        "grep.column": "true",
        "grep.fullName": "true",
        "color.ui": "always",
    }
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(settings)))
    for i, (key, value) in enumerate(settings.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)

    assert grep_terms(root, ["display: flow-root"]) == {
        "a.html": {"display: flow-root": 1}
    }


def test_rank_candidates() -> None:
    """Test files only, most distinct terms first, then most matches."""
    hits = {
        "a/one.html": {"x": 5},
        "a/two.html": {"x": 1, "y": 1},
        "a/three.any.js": {"x": 9},
        "a/resources/helper.js": {"x": 1, "y": 1},
        "a/ref-ref.html": {"x": 1},
        "a/mapped.html": {"x": 1, "y": 1},
        "a/notes.md": {"x": 1, "y": 1},
    }

    assert rank_candidates(hits, {"a/mapped.html"}) == [
        "a/two.html",
        "a/three.any.js",
        "a/one.html",
    ]


def test_excerpt() -> None:
    """Numbered lines around whole-word matches, gaps marked."""
    text = "\n".join(f"line {n}" for n in range(1, 11))
    text = text.replace("line 2", "x.listener").replace("line 9", "ok listener")
    text = text.replace("line 6", "listeners")

    assert excerpt(text, ["listener"]) == (
        "1: line 1\n2: x.listener\n3: line 3\n4: line 4\n...\n"
        "7: line 7\n8: line 8\n9: ok listener\n10: line 10"
    )


def test_help_fragments() -> None:
    """Fragments of rel=help links only, in either attribute order."""
    text = (
        '<link rel="help" href="https://www.w3.org/TR/CSS21/visuren.html#floats">'
        "<link href='https://drafts.csswg.org/css2/#root-height' rel=help>"
        '<link rel="match" href="a-ref.html#x">'
        '<a href="https://spec/#not-a-link-tag">'
    )

    assert help_fragments(text) == {"floats", "root-height"}


def test_parse_related_tests() -> None:
    """Unknown paths and ids are dropped, and the candidates' order kept."""
    response = (
        "<related_tests>"
        '<related_test path="b.html"><covers>R2, R9</covers>'
        "<reason>Checks &lt;b&gt;.</reason></related_test>"
        '<related_test path="c.html"><covers>R1</covers></related_test>'
        '<related_test path="a.html"><covers>R1</covers>'
        "<reason>Checks a.</reason></related_test>"
        '<related_test path="d.html"><covers>R9</covers></related_test>'
        "</related_tests>"
    )

    assert parse_related_tests(
        response, ["a.html", "b.html", "d.html"], ["R1", "R2"]
    ) == [
        {"path": "a.html", "covers": ["R1"], "reason": "Checks a."},
        {"path": "b.html", "covers": ["R2"], "reason": "Checks <b>."},
    ]


@pytest.mark.asyncio
async def test_run_related_test_discovery(
    mock_config: Config,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """Tests that use the terms are judged, those linking to the run's spec
    sections first, and the confirmed ones join the audited tests as related
    tests."""
    root = tmp_path / "wpt"
    (root / "api").mkdir(parents=True)
    (root / "api/mapped.html").write_text("context.listener")
    (root / "api/other.html").write_text("<script>context.listener</script>")
    (root / "api/unrelated.html").write_text(
        '<link rel="help" href="https://spec/#sec">context.listener'
    )
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    mock_config.wpt_path = str(root)
    mocker.patch(
        "wptgen.phases.related_tests.confirm_prompts", new_callable=AsyncMock
    )
    mocker.patch(
        "wptgen.phases.related_tests.classify_test_files",
        side_effect=lambda _root, paths, *_: dict.fromkeys(
            paths, "testharness"
        ),
    )
    generate = mocker.patch(
        "wptgen.phases.related_tests.generate_safe",
        new_callable=AsyncMock,
        side_effect=[
            "<search_terms><term>listener</term></search_terms>",
            '<related_tests><related_test path="api/other.html">'
            "<covers>R1</covers><reason>R.</reason></related_test>"
            "</related_tests>",
        ],
    )
    mapped = str(root / "api/mapped.html")
    context = WorkflowContext(
        feature_id="feat",
        requirements=[{"id": "R1", "description": "The listener exists."}],
        spec_contents={"https://spec/#sec": "Spec"},
        wpt_context=WPTContext(test_contents={mapped: "context.listener"}),
    )

    result = await run_related_test_discovery(
        context,
        mock_config,
        MagicMock(),
        mock_ui,
        Environment(loader=FileSystemLoader(TEMPLATE_DIR)),
    )

    assert result == {
        "terms": ["listener"],
        # A test that links to a section the run read comes first.
        "candidates": [
            {"path": "api/unrelated.html", "terms": {"listener": 1}},
            {"path": "api/other.html", "terms": {"listener": 1}},
        ],
        "related": [
            {"path": "api/other.html", "covers": ["R1"], "reason": "R."}
        ],
    }
    judge_prompt = generate.call_args_list[1].args[0]
    assert '<requirement id="R1">The listener exists.</requirement>' in (
        judge_prompt
    )
    assert (
        '<candidate path="api/other.html">\n'
        "1: <script>context.listener</script>\n</candidate>"
    ) in judge_prompt
    assert context.wpt_context is not None
    other = str((root / "api/other.html").resolve())
    assert context.wpt_context.related_tests == [other]
    assert list(context.wpt_context.test_contents) == [mapped, other]
