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

"""Tests for test planning."""

import json
from http.client import IncompleteRead
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from jinja2 import Environment, FileSystemLoader
from pytest_mock import MockerFixture

from wptgen.config import TEMPLATE_DIR, Config
from wptgen.models import (
    FeatureMetadata,
    WorkflowContext,
    WorkflowError,
    WorkflowPhase,
    WPTContext,
)
from wptgen.phases.planning import (
    _drop_unknown_features,
    _tests_to_start_from,
    parse_test_plan,
    plan_entry_xml,
    plan_is_current,
    run_test_planning,
    with_existing_files,
)
from wptgen.web_features_manifest import ResolvedManifest, WPTCheckout


def _suggestion(req_id: str, category: str = "C") -> dict[str, Any]:
    return {
        "requirement_id": req_id,
        "category": category,
        "description": f"{req_id} behavior",
        "spec_quote": f"{req_id} quote",
        "spec_url": "https://spec/#x",
        "anchors": [],
    }


def _manifest(root: Path, data: dict[str, list[str]]) -> ResolvedManifest:
    path = root / "manifest.json"
    path.write_text(json.dumps({"version": 1, "data": data}))
    return ResolvedManifest(
        path=str(path),
        created_at="2026-12-05T00:00:00+00:00",
        checkout=WPTCheckout(root=str(root), head="abc", dirty=False),
    )


def test_parse_test_plan_places_every_requirement_once() -> None:
    """Unknown and repeated ids are dropped, entries for one file merged,
    left-out ids get their own entry, and each fix is reported."""
    response = (
        "<test_plan><entry><file>/api/a.html</file><covers>R1, R2 R9</covers>"
        "<approach>Check &lt;both&gt;.</approach>"
        '<also_checks feature="float-clear">Clear &amp; floats.</also_checks>'
        "</entry>"
        "<entry><file>api/b.html</file><covers>R2</covers></entry>"
        "<entry><file>api/a.html</file><covers>R5</covers>"
        "<approach>And this.</approach></entry>"
        '<skipped><requirement id="R3">Unobservable.</requirement></skipped>'
        "</test_plan>"
    )

    plan, problems = parse_test_plan(response, ["R1", "R2", "R3", "R4", "R5"])

    assert plan == {
        "entries": [
            {
                "file": "api/a.html",
                "covers": ["R1", "R2", "R5"],
                "approach": "Check <both>. And this.",
                "also_checks": [
                    {"feature": "float-clear", "reason": "Clear & floats."}
                ],
            },
            {
                "file": "",
                "covers": ["R4"],
                "approach": "",
                "also_checks": [],
            },
        ],
        "skipped": [{"requirement_id": "R3", "reason": "Unobservable."}],
    }
    assert problems == [
        "The plan names an unknown requirement R9.",
        "The plan places R2 more than once.",
        "The plan has two entries for api/a.html.",
        "The plan left out R4; it gets its own test.",
    ]


@pytest.mark.parametrize("file", ["../x.html", "api/../../x.html", "api/", "/"])
def test_parse_test_plan_drops_a_bad_path(file: str) -> None:
    plan, problems = parse_test_plan(
        f"<test_plan><entry><file>{file}</file><covers>R1</covers></entry>"
        "</test_plan>",
        ["R1"],
    )

    assert plan["entries"][0]["file"] == ""
    assert problems == [f"The plan names {file}, which isn't a test file."]


def test_parse_test_plan_without_a_plan_fails() -> None:
    with pytest.raises(WorkflowError, match="no <test_plan>"):
        parse_test_plan("No plan here.", ["R1"])


@pytest.mark.asyncio
async def test_one_suggestion_needs_no_model_call(
    mock_config: Config,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """Without mapped tests, new files go where the related tests are."""
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "related.html").write_text("")
    mock_config.wpt_path = str(tmp_path)
    mock_config.output_dir = None
    generate = mocker.patch("wptgen.phases.planning.generate_safe")
    context = WorkflowContext(
        test_suggestions=[_suggestion("R1")],
        related_test_search={"related": [{"path": "api/related.html"}]},
    )

    plan = await run_test_planning(
        context, mock_config, MagicMock(), mock_ui, MagicMock()
    )

    generate.assert_not_called()
    assert plan == {
        "target_directory": "api",
        "entries": [
            {
                "file": "",
                "covers": ["R1"],
                "approach": "",
                "also_checks": [],
                "related_tests": ["api/related.html"],
            }
        ],
        "skipped": [],
    }


@pytest.mark.asyncio
async def test_run_test_planning(
    mock_config: Config,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """The planner sees the suggestions, the target directory and the
    existing tests with their features. Each entry gets the tests it names
    first, then those of its kind of requirement."""
    for name in ("basic.html", "ctor.html", "error.html"):
        (tmp_path / "api").mkdir(exist_ok=True)
        (tmp_path / "api" / name).write_text("")
    mock_config.wpt_path = str(tmp_path)
    mock_config.output_dir = None
    mocker.patch(
        "wptgen.phases.planning.confirm_prompts", new_callable=AsyncMock
    )
    generate = mocker.patch(
        "wptgen.phases.planning.generate_safe",
        new_callable=AsyncMock,
        return_value=(
            "<test_plan><entry><file>api/a.html</file><covers>R1</covers>"
            '<approach>Like ctor.html.</approach><also_checks feature="feat">'
            'Own.</also_checks><also_checks feature="Made up">Why.'
            "</also_checks></entry><entry><file>api/basic.html</file>"
            "<covers>R2</covers></entry></test_plan>"
        ),
    )

    def covered(req_id: str, category: str, *tests: str) -> dict[str, Any]:
        return {
            "id": req_id,
            "category": category,
            "description": f"{req_id} behavior",
            "status": "covered",
            "tests": list(tests),
        }

    context = WorkflowContext(
        feature_id="feat",
        metadata=FeatureMetadata("Feat", "D", ["https://spec/#x"]),
        requirements=[
            covered("R3", "C", "api/basic.html", "api/gone.html"),
            covered("R4", "C", "api/basic.html"),
            covered("R5", "Errors", "api/error.html"),
        ],
        related_test_search={
            "related": [{"path": "api/ctor.html", "reason": "<v>"}]
        },
        wpt_context=WPTContext(
            test_contents={
                str(tmp_path.resolve() / "api" / "basic.html"): "",
            }
        ),
        test_suggestions=[_suggestion("R1", "Errors"), _suggestion("R2")],
        web_features_manifest=_manifest(
            tmp_path,
            {"other": ["/api/basic.html"], "feat": ["/api/basic.html"]},
        ),
    )

    plan = await run_test_planning(
        context,
        mock_config,
        MagicMock(),
        mock_ui,
        Environment(loader=FileSystemLoader(TEMPLATE_DIR)),
    )

    assert plan == {
        "target_directory": "api",
        "entries": [
            {
                "file": "api/a.html",
                "covers": ["R1"],
                "approach": "Like ctor.html.",
                "also_checks": [],
                "related_tests": [
                    "api/ctor.html",
                    "api/error.html",
                    "api/basic.html",
                ],
            },
            {
                "file": "api/basic.html",
                "covers": ["R2"],
                "approach": "",
                "also_checks": [],
                "related_tests": ["api/error.html", "api/ctor.html"],
            },
        ],
        "skipped": [],
    }
    prompt = generate.call_args.args[0]
    assert '<directory_listing path="api">\nbasic.html\n' in prompt
    assert (
        '<existing_test path="api/basic.html">\n'
        "    <mapped_to>other, feat</mapped_to>\n"
        "    <covers>R3: R3 behavior</covers>\n"
        "    <covers>R4: R4 behavior</covers>\n"
        "  </existing_test>\n"
    ) in prompt
    assert "<checks>&lt;v&gt;</checks>" in prompt
    assert "<requirement_id>R2</requirement_id>" in prompt
    assert "<spec_url>https://spec/#x</spec_url>" in prompt
    assert "Every new file must go" not in prompt
    assert generate.call_args.kwargs[
        "model"
    ] == mock_config.get_model_for_phase(WorkflowPhase.PLANNING)


def test_tests_to_start_from_puts_named_tests_first(tmp_path: Path) -> None:
    """The tests the approach names come first, looked for in the entry's own
    directory before the target one. Files that don't exist, aren't tests or
    are the entry's own aren't listed."""
    for name in (
        "api/a.html",
        "api/b.html",
        "api/k.window.js",
        "api/sub/d.html",
        "api/util.js",
        "api/META.yml",
        "api/resources/frame.html",
        "x/k.window.js",
    ):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    (tmp_path.parent / "out.html").write_text("")
    entry = {
        "file": "api/a.html",
        "approach": "Like a.html, use util.js, META.yml, ../../out.html, "
        "gone.html and /api/resources/frame.html. Follow `k.window.js`, "
        "then sub/d.html.",
    }
    covering: dict[str, list[dict[str, Any]]] = {
        "api/b.html": [{"category": "C"}],
        "x/k.window.js": [],
    }

    tests = _tests_to_start_from(entry, {"C"}, covering, "x", tmp_path)

    assert tests == ["api/k.window.js", "api/sub/d.html", "api/b.html"]


@pytest.mark.parametrize(
    ("fetched", "kept", "warning"),
    [
        (
            lambda f, ref: {"name": "New"} if f == "new" else None,
            ["mapped", "new"],
            "The plan names an unknown web feature made-up.",
        ),
        (
            IncompleteRead(b""),
            ["mapped", "made-up", "new"],
            "Could not check the features the plan names: "
            "Could not check web feature IDs: IncompleteRead(0 bytes read)",
        ),
    ],
)
def test_drop_unknown_features(
    mock_config: Config,
    mock_ui: MagicMock,
    mocker: MockerFixture,
    tmp_path: Path,
    fetched: Any,
    kept: list[str],
    warning: str,
) -> None:
    """A feature no WPT test is mapped to yet is looked up in web-features;
    if that fails, the mapping phase checks it later."""
    mocker.patch(
        "wptgen.phases.mapping.fetch_feature_yaml", side_effect=fetched
    )
    context = WorkflowContext(
        web_features_manifest=_manifest(tmp_path, {"mapped": ["/a.html"]})
    )
    entry = {
        "also_checks": [
            {"feature": f, "reason": "Why."}
            for f in ("mapped", "made-up", "new")
        ]
    }

    _drop_unknown_features(context, mock_config, [entry], mock_ui)

    assert [c["feature"] for c in entry["also_checks"]] == kept
    mock_ui.warning.assert_called_once_with(warning)


def test_plan_is_current(mock_config: Config, tmp_path: Path) -> None:
    """A plan is for one set of suggestions, and one output directory if
    that's set."""
    mock_config.wpt_path = str(tmp_path)
    mock_config.output_dir = None
    context = WorkflowContext(
        test_suggestions=[_suggestion("R1"), _suggestion("R2")],
        test_plan={
            "target_directory": "api",
            "entries": [{"covers": ["R2"]}],
            "skipped": [{"requirement_id": "R1"}],
        },
    )
    assert plan_is_current(context, mock_config)
    mock_config.output_dir = str(tmp_path / "api")
    assert plan_is_current(context, mock_config)
    mock_config.output_dir = str(tmp_path / "other")
    assert not plan_is_current(context, mock_config)

    mock_config.output_dir = None
    context.test_suggestions.pop()
    assert not plan_is_current(context, mock_config)


@pytest.mark.parametrize(
    ("chromestatus", "mapped_to"), [(False, ["other"]), (True, [])]
)
def test_with_existing_files(
    mock_config: Config,
    mock_ui: MagicMock,
    tmp_path: Path,
    chromestatus: bool,
    mapped_to: list[str],
) -> None:
    """An entry whose file exists extends it. ChromeStatus features have no
    web-features ID to tell which features are others."""
    (tmp_path / "a.html").write_text("")
    mock_config.wpt_path = str(tmp_path)
    mock_config.chromestatus = chromestatus
    context = WorkflowContext(
        feature_id="feat",
        test_plan={
            "entries": [{"file": "a.html"}, {"file": "b.html"}, {"file": ""}]
        },
        web_features_manifest=_manifest(
            tmp_path, {"other": ["/a.html"], "feat": ["/a.html"]}
        ),
    )

    assert with_existing_files(context, mock_config, mock_ui) == [
        {"file": "a.html", "extends": True, "mapped_to": mapped_to},
        {"file": "b.html", "extends": False, "mapped_to": []},
        {"file": "", "extends": False, "mapped_to": []},
    ]


def test_plan_entry_xml() -> None:
    """A writer gets the planned file and each suggestion it covers."""
    entry = {
        "file": "api/a.html",
        "covers": ["R1", "R2"],
        "approach": "A",
        "also_checks": [{"feature": "other", "reason": "Why."}],
        "extends": False,
        "mapped_to": [],
        "related_tests": ["api/x.html"],
    }

    xml = plan_entry_xml(
        entry,
        "api",
        {"R1": _suggestion("R1"), "R2": _suggestion("R2")},
        "feat",
        ["https://spec/"],
    )

    assert xml.startswith(
        "<test_plan_entry>\n"
        "  <file>api/a.html</file>\n"
        "  <approach>A</approach>\n"
        "  <feature_id>feat</feature_id>\n"
        "  <also_checks>other: Why.</also_checks>\n"
        "  <related_test>api/x.html</related_test>\n"
        "  <target_directory>api</target_directory>\n"
        "<test_suggestion>\n"
        "  <requirement_id>R1</requirement_id>\n"
    )
    assert xml.count("<test_suggestion>") == 2
    assert xml.endswith("</test_suggestion>\n</test_plan_entry>")
