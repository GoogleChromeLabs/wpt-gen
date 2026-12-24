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

"""Judge verdicts for suggestions that almost match a catalog behavior."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from google.adk.agents import Agent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from jinja2 import Environment, FileSystemLoader

from benchmark.gap_catalog import Behavior, Catalog
from benchmark.gap_matcher import SuggestionMatch
from wptgen.agents.provider import (
    create_adk_model,
    qualify_adk_model,
    setup_adk_environment,
)
from wptgen.config import TEMPLATE_DIR, Config

# Requests to the judge model at a time.
MAX_CONCURRENT_JUDGMENTS = 8

_jinja_env = Environment(loader=FileSystemLoader(TEMPLATE_DIR))


@dataclass(frozen=True)
class JudgeVerdict:
    """The behaviors the judge matched one suggestion to, if any."""

    suggestion_id: str
    behavior_ids: list[str]
    reason: str
    judge_model: str
    prompt_version: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready verdict."""
        return asdict(self)


def _suggestion_id(suggestion: SuggestionMatch) -> str:
    """Return a stable candidate id for a suggestion."""
    digest = hashlib.sha256(
        f"{suggestion.requirement_id}\n{suggestion.description}".encode()
    ).hexdigest()[:16]
    if suggestion.requirement_id:
        return f"{suggestion.requirement_id}:{digest}"
    return digest


def suggestion_hash(suggestion: SuggestionMatch, spec_quote: str) -> str:
    """Hash the suggestion content used for cache keys."""
    return hashlib.sha256(
        json.dumps(
            {
                "requirement_id": suggestion.requirement_id,
                "description": suggestion.description,
                "anchors": suggestion.anchors,
                "spec_quote": spec_quote,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def cache_key(
    *,
    catalog_content_sha256: str,
    wpt_pin: str,
    behavior_ids: list[str],
    suggestion_hash_value: str,
    model: str,
    prompt_version: str,
    canary: str,
) -> str:
    """Build a content-addressed cache key for one judge decision."""
    payload = {
        "catalog_content_sha256": catalog_content_sha256,
        "wpt_pin": wpt_pin,
        "behavior_ids": behavior_ids,
        "suggestion_hash": suggestion_hash_value,
        "model": model,
        "prompt_version": prompt_version,
        "canary": canary,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _load_cache(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    verdicts = data.get("verdicts")
    if not isinstance(verdicts, dict):
        return {}
    names = {field.name for field in fields(JudgeVerdict)}
    out: dict[str, dict[str, Any]] = {}
    for key, value in verdicts.items():
        if isinstance(value, dict) and set(value) == names:
            out[key] = value
    return out


def _write_cache(path: Path, verdicts: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"verdicts": verdicts}, indent=2) + "\n", encoding="utf-8"
    )


def _spec_quote_for(
    suggestion: SuggestionMatch, spec_quotes_by_requirement: dict[str, str]
) -> str:
    return spec_quotes_by_requirement.get(suggestion.requirement_id, "")


def _system_instruction() -> str:
    return _jinja_env.get_template("gap_judge_system.jinja").render()


def _prompt(
    *,
    behaviors: list[Behavior],
    suggestion: SuggestionMatch,
    spec_quote: str,
) -> str:
    anchors = ", ".join(suggestion.anchors) or "(none)"
    quote = spec_quote or "(none)"
    return _jinja_env.get_template("gap_judge.jinja").render(
        behaviors=behaviors,
        suggestion=suggestion,
        anchors=anchors,
        quote=quote,
    )


def prompt_version() -> str:
    """Derive the cache version from the rendered judge prompts."""
    prompt = _prompt(
        behaviors=[
            Behavior(
                behavior_id="prompt-version",
                behavior="prompt-version behavior",
                status="gap",
            )
        ],
        suggestion=SuggestionMatch(
            requirement_id="prompt-version",
            description="prompt-version suggestion",
            anchors=[],
            matched=[],
            anchor_only=[],
            terms_only=[],
            outcome="neither",
        ),
        spec_quote="",
    )
    digest = hashlib.sha256(
        f"{_system_instruction()}\0{prompt}".encode()
    ).hexdigest()
    return f"gap-judge-{digest[:12]}"


async def _judge_once(
    *,
    config: Config,
    model: str,
    behaviors: list[Behavior],
    suggestion: SuggestionMatch,
    spec_quote: str,
) -> dict[str, Any]:
    model_string = qualify_adk_model(
        config, setup_adk_environment(config, model)
    )

    known_ids = {behavior.behavior_id for behavior in behaviors}
    reported: list[dict[str, Any]] = []

    def report_judgment(
        behavior_ids: list[str], reason: str, tool_context: ToolContext
    ) -> dict[str, Any]:
        """Report the ids of the behaviors the suggestion tests, or none."""
        if not isinstance(behavior_ids, list) or any(
            behavior_id not in known_ids for behavior_id in behavior_ids
        ):
            return {
                "status": "error",
                "message": f"behavior_ids must be a list of: {sorted(known_ids)}",
            }
        reported.append(
            {"behavior_ids": sorted(set(behavior_ids)), "reason": str(reason)}
        )
        # The verdict is all we need, so don't ask the model for a reply.
        tool_context.actions.skip_summarization = True
        return {"status": "ok"}

    agent = Agent(
        name="gap_judge",
        model=create_adk_model(config, model_string),
        instruction=_system_instruction(),
        tools=[FunctionTool(func=report_judgment)],
    )
    session_service = InMemorySessionService()
    session = await session_service.create_session(
        app_name="wpt-gen-gap-judge",
        user_id="cli_user",
        session_id="gap-judge",
    )
    runner = Runner(
        agent=agent,
        app_name="wpt-gen-gap-judge",
        session_service=session_service,
    )
    prompt = _prompt(
        behaviors=behaviors, suggestion=suggestion, spec_quote=spec_quote
    )
    content = types.Content(role="user", parts=[types.Part(text=prompt)])
    try:
        async for _ in runner.run_async(
            session_id=session.id, user_id="cli_user", new_message=content
        ):
            pass
    finally:
        await runner.close()
        await session_service.delete_session(
            app_name="wpt-gen-gap-judge",
            user_id="cli_user",
            session_id=session.id,
        )
    if not reported:
        raise RuntimeError("judge did not report a verdict")
    return reported[-1]


def judge_near_matches(
    *,
    catalog: Catalog,
    matches: list[SuggestionMatch],
    spec_quotes_by_requirement: dict[str, str],
    config: Config,
    model: str,
    wpt_pin: str,
    catalog_content_sha256: str,
    canary: str,
    cache_path: Path,
) -> tuple[list[JudgeVerdict], int]:
    """Judge the suggestions that almost matched, setting their ``judged``.

    These matched no behavior, but shared an anchor with one or fired its
    terms. The judge only sees those behaviors. Returns the verdicts and the
    number of judge failures.
    """
    near_matches = [
        match
        for match in matches
        if match.outcome in ("anchors_only", "terms_only")
    ]
    if not near_matches:
        return [], 0

    version = prompt_version()
    cache = _load_cache(cache_path)

    async def judge(
        match: SuggestionMatch, limit: asyncio.Semaphore
    ) -> JudgeVerdict | None:
        sid = _suggestion_id(match)
        spec_quote = _spec_quote_for(match, spec_quotes_by_requirement)
        near_ids = {*match.anchor_only, *match.terms_only}
        key = cache_key(
            catalog_content_sha256=catalog_content_sha256,
            wpt_pin=wpt_pin,
            behavior_ids=sorted(near_ids),
            suggestion_hash_value=suggestion_hash(match, spec_quote),
            model=model,
            prompt_version=version,
            canary=canary,
        )
        if key not in cache:
            try:
                async with limit:
                    raw = await _judge_once(
                        config=config,
                        model=model,
                        behaviors=[
                            behavior
                            for behavior in catalog.behaviors
                            if behavior.behavior_id in near_ids
                        ],
                        suggestion=match,
                        spec_quote=spec_quote,
                    )
            except Exception as exc:
                sys.stderr.write(f"[warn] judge failed for {sid}: {exc}\n")
                return None
            cache[key] = JudgeVerdict(
                suggestion_id=sid,
                behavior_ids=raw["behavior_ids"],
                reason=raw["reason"],
                judge_model=model,
                prompt_version=version,
            ).to_dict()
            _write_cache(cache_path, cache)
        verdict = JudgeVerdict(**cache[key])
        match.judged = verdict.behavior_ids
        return verdict

    async def judge_all() -> list[JudgeVerdict | None]:
        limit = asyncio.Semaphore(MAX_CONCURRENT_JUDGMENTS)
        return await asyncio.gather(
            *(judge(match, limit) for match in near_matches)
        )

    results = asyncio.run(judge_all())
    verdicts = [verdict for verdict in results if verdict is not None]
    return verdicts, len(results) - len(verdicts)


def write_judge_verdicts(run_dir: Path, verdicts: list[JudgeVerdict]) -> Path:
    """Write private judge verdicts for one repeat."""
    path = run_dir / "judge_verdicts.json"
    payload = {"verdicts": [verdict.to_dict() for verdict in verdicts]}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path
