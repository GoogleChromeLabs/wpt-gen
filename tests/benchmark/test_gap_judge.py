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

"""Tests for judging suggestions that almost match a catalog behavior."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from benchmark import gap_judge
from benchmark.gap_catalog import Catalog, load_catalog
from benchmark.gap_judge import judge_near_matches
from benchmark.gap_matcher import (
    SuggestionMatch,
    SuggestionRecord,
    match_catalog,
)
from wptgen.config import Config


def _catalog(tmp_path: Path) -> Catalog:
    path = tmp_path / "foo.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "feature": "foo",
                "canary": "guid",
                "wpt_upstream_commit": "pin",
                "spec_urls": ["https://example.test/#foo"],
                "behaviors": [
                    {
                        "id": "bar-throws",
                        "behavior": "bar() throws a TypeError for null",
                        "status": "gap",
                        "anchors": ["dom-foo-bar"],
                        "terms": {"all": ["TypeError"]},
                    },
                    {
                        "id": "bar-returns",
                        "behavior": "bar() returns its argument",
                        "status": "gap",
                        "anchors": ["dom-foo-bar"],
                        "terms": {"all": ["returns"]},
                    },
                    {
                        "id": "baz-fires",
                        "behavior": "baz() fires an event",
                        "status": "gap",
                        "anchors": ["dom-foo-baz"],
                        "terms": {"all": ["event"]},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return load_catalog(path)


def _matches(catalog: Catalog) -> list[SuggestionMatch]:
    """A match for bar-returns, a near match for bar() and a stray."""
    return match_catalog(
        catalog,
        [
            SuggestionRecord("R1", "bar() returns its input", ["dom-foo-bar"]),
            SuggestionRecord("R2", "bar(null) must fail", ["dom-foo-bar"]),
            SuggestionRecord("R3", "qux() must be fast", []),
        ],
    )


def _config() -> Config:
    return Config(
        provider="gemini",
        default_model="test-model",
        api_key=None,
        categories={},
        phase_model_mapping={},
    )


def _patch_judge(
    monkeypatch: pytest.MonkeyPatch,
    *,
    behavior_ids: list[str] | None = None,
    error: Exception | None = None,
) -> list[tuple[str, list[str]]]:
    """Stub the judge's model call, and record what it was given."""
    judged: list[tuple[str, list[str]]] = []

    async def fake_judge_once(**kwargs: Any) -> dict[str, Any]:
        judged.append(
            (
                kwargs["suggestion"].requirement_id,
                [behavior.behavior_id for behavior in kwargs["behaviors"]],
            )
        )
        if error is not None:
            raise error
        return {"behavior_ids": behavior_ids or [], "reason": "r"}

    monkeypatch.setattr(gap_judge, "_judge_once", fake_judge_once)
    return judged


def _judge_kwargs(
    catalog: Catalog, matches: list[SuggestionMatch], cache_path: Path
) -> dict[str, Any]:
    return {
        "catalog": catalog,
        "matches": matches,
        "spec_quotes_by_requirement": {},
        "config": _config(),
        "model": "test-model",
        "wpt_pin": "pin",
        "catalog_content_sha256": "hash",
        "canary": "canary",
        "cache_path": cache_path,
    }


def test_judge_reviews_only_near_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = _catalog(tmp_path)
    matches = _matches(catalog)
    judged = _patch_judge(monkeypatch, behavior_ids=["bar-throws"])

    verdicts, failures = judge_near_matches(
        **_judge_kwargs(catalog, matches, tmp_path / "cache.json")
    )

    assert judged == [("R2", ["bar-throws", "bar-returns"])]
    assert [verdict.behavior_ids for verdict in verdicts] == [["bar-throws"]]
    assert failures == 0
    assert [match.judged for match in matches] == [[], ["bar-throws"], []]


def test_judge_cache_hit_does_not_call_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = _catalog(tmp_path)
    judged = _patch_judge(monkeypatch, behavior_ids=["bar-throws"])
    cache = tmp_path / "cache.json"

    judge_near_matches(**_judge_kwargs(catalog, _matches(catalog), cache))
    matches = _matches(catalog)
    judge_near_matches(**_judge_kwargs(catalog, matches, cache))

    assert len(judged) == 1
    assert matches[1].judged == ["bar-throws"]
    payload = json.loads(cache.read_text(encoding="utf-8"))
    assert len(payload["verdicts"]) == 1


def test_judge_cache_miss_on_key_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = _catalog(tmp_path)
    judged = _patch_judge(monkeypatch)
    common = _judge_kwargs(catalog, _matches(catalog), tmp_path / "cache.json")

    judge_near_matches(**common)
    judge_near_matches(**{**common, "model": "other-model"})

    assert len(judged) == 2


def test_prompt_version_tracks_rendered_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = gap_judge._prompt
    baseline = gap_judge.prompt_version()

    def changed_prompt(**kwargs: Any) -> str:
        return original(**kwargs) + "\nchanged"

    monkeypatch.setattr(gap_judge, "_prompt", changed_prompt)

    assert gap_judge.prompt_version() != baseline


def test_judge_cache_miss_on_prompt_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = _catalog(tmp_path)
    judged = _patch_judge(monkeypatch)
    versions = iter(["gap-judge-old", "gap-judge-new"])
    monkeypatch.setattr(gap_judge, "prompt_version", lambda: next(versions))
    kwargs = _judge_kwargs(catalog, _matches(catalog), tmp_path / "cache.json")

    judge_near_matches(**kwargs)
    judge_near_matches(**kwargs)

    assert len(judged) == 2


def test_judge_failure_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    catalog = _catalog(tmp_path)
    matches = _matches(catalog)
    _patch_judge(monkeypatch, error=RuntimeError("boom"))

    verdicts, failures = judge_near_matches(
        **_judge_kwargs(catalog, matches, tmp_path / "cache.json")
    )

    assert verdicts == []
    assert failures == 1
    assert matches[1].judged == []
    err = capsys.readouterr().err
    assert "judge failed for R2" in err
    assert "boom" in err


def test_judge_once_uses_passed_lightweight_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    seen: dict[str, str] = {}
    tool: dict[str, Any] = {}
    tool_context = SimpleNamespace(actions=SimpleNamespace())

    def fake_setup(loaded: Config, model: str) -> str:
        seen["setup_model"] = model
        return model

    class FakeFunctionTool:
        def __init__(self, func: Any) -> None:
            tool["func"] = func

    class FakeAgent:
        def __init__(self, **kwargs: Any) -> None:
            seen["agent_model"] = str(kwargs["model"])

    class FakeSessionService:
        async def create_session(self, **kwargs: Any) -> Any:
            return SimpleNamespace(id="session")

        async def delete_session(self, **kwargs: Any) -> None:
            return None

    class FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            return None

        async def run_async(self, **kwargs: Any) -> Any:
            for behavior_ids in (["bar throws"], "bar-throws", ["bar-throws"]):
                tool["func"](behavior_ids, "reason", tool_context)
            if False:
                yield None

        async def close(self) -> None:
            return None

    monkeypatch.setattr(gap_judge, "setup_adk_environment", fake_setup)
    monkeypatch.setattr(
        gap_judge, "qualify_adk_model", lambda loaded, model: f"q/{model}"
    )
    monkeypatch.setattr(
        gap_judge, "create_adk_model", lambda loaded, model: model
    )
    monkeypatch.setattr(gap_judge, "FunctionTool", FakeFunctionTool)
    monkeypatch.setattr(gap_judge, "Agent", FakeAgent)
    monkeypatch.setattr(gap_judge, "InMemorySessionService", FakeSessionService)
    monkeypatch.setattr(gap_judge, "Runner", FakeRunner)

    result = asyncio.run(
        gap_judge._judge_once(
            config=config,
            model="gemini-light",
            behaviors=_catalog(tmp_path).behaviors,
            suggestion=_matches(_catalog(tmp_path))[1],
            spec_quote="quote",
        )
    )

    assert result == {"behavior_ids": ["bar-throws"], "reason": "reason"}
    assert tool_context.actions.skip_summarization is True
    assert seen["setup_model"] == "gemini-light"
    assert seen["agent_model"] == "q/gemini-light"
