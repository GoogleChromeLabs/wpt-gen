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
"""Behavior catalog loading and validation for the gap-analysis benchmark.

A catalog lists one web feature's testable behaviors and whether WPT covers
each at the pinned commit. The benchmark scores wpt-gen's test suggestions
against it. See benchmarks/gap/README.md for the format.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from benchmark.manifest import ManifestError, _require

# Statuses whose entries name the tests that exercise the behavior.
TESTED_STATUSES = ("covered", "partial")
STATUSES = (*TESTED_STATUSES, "gap", "untestable")

_BEHAVIOR_KEYS = {
    "id",
    "behavior",
    "status",
    "tests",
    "anchors",
    "terms",
    "match",
}
_TERM_KEYS = {"all", "any", "none"}


@dataclass
class Terms:
    """Words that tell one behavior from others at the same spec anchor."""

    all_of: list[str] = field(default_factory=list)
    any_of: list[str] = field(default_factory=list)
    none_of: list[str] = field(default_factory=list)

    def fire(self, description: str) -> bool:
        """Whether a suggestion's description matches, ignoring case."""
        text = description.lower()
        return (
            all(term.lower() in text for term in self.all_of)
            and (
                not self.any_of
                or any(term.lower() in text for term in self.any_of)
            )
            and not any(term.lower() in text for term in self.none_of)
        )


@dataclass
class Behavior:
    """One testable behavior of the feature."""

    behavior_id: str
    behavior: str
    status: str
    # Paths relative to the wpt root.
    tests: list[str] = field(default_factory=list)
    # Spec definition or heading ids, with anchor groups expanded.
    anchors: list[str] = field(default_factory=list)
    terms: Terms = field(default_factory=Terms)
    # No anchor or terms can identify it, so only the judge can match it.
    judge_only: bool = False


@dataclass
class Catalog:
    """A parsed, validated behavior catalog."""

    feature: str
    canary: str
    wpt_upstream_commit: str
    spec_urls: list[str]
    behaviors: list[Behavior]
    source_path: Path


def _strings(raw: Any, label: str) -> list[str]:
    if raw is None:
        return []
    _require(
        isinstance(raw, list) and all(isinstance(s, str) and s for s in raw),
        f"{label} must be a list of strings",
    )
    return list(raw)


def _parse_terms(raw: Any, behavior_id: str) -> Terms:
    if raw is None:
        return Terms()
    _require(
        isinstance(raw, dict) and set(raw) <= _TERM_KEYS,
        f'{behavior_id}: "terms" takes only "all", "any" and "none"',
    )
    return Terms(
        all_of=_strings(raw.get("all"), f"{behavior_id}: terms.all"),
        any_of=_strings(raw.get("any"), f"{behavior_id}: terms.any"),
        none_of=_strings(raw.get("none"), f"{behavior_id}: terms.none"),
    )


def _parse_behavior(
    raw: dict[str, Any], index: int, groups: dict[str, list[str]]
) -> Behavior:
    behavior_id = raw.get("id")
    _require(
        isinstance(behavior_id, str) and bool(behavior_id),
        f'behaviors[{index}]: missing or empty "id"',
    )
    behavior_id = str(behavior_id)
    unknown = sorted(set(raw) - _BEHAVIOR_KEYS)
    _require(not unknown, f"{behavior_id}: unknown keys: {unknown}")
    _require(
        isinstance(raw.get("behavior"), str) and bool(raw.get("behavior")),
        f'{behavior_id}: needs a "behavior" sentence',
    )
    status = raw.get("status")
    _require(
        status in STATUSES,
        f'{behavior_id}: "status" must be one of {STATUSES}, got {status!r}',
    )
    tests = _strings(raw.get("tests"), f"{behavior_id}: tests")
    _require(
        bool(tests) == (status in TESTED_STATUSES),
        f'{behavior_id}: "tests" goes with {TESTED_STATUSES} entries only',
    )
    _require(
        raw.get("match") in (None, "judge"),
        f'{behavior_id}: "match" can only be "judge"',
    )
    judge_only = raw.get("match") == "judge"
    anchors = [
        anchor
        for name in _strings(raw.get("anchors"), f"{behavior_id}: anchors")
        for anchor in groups.get(name, [name])
    ]
    terms = _parse_terms(raw.get("terms"), behavior_id)
    if judge_only:
        _require(
            "anchors" not in raw and "terms" not in raw,
            f'{behavior_id}: a "match: judge" entry takes no anchors or terms',
        )
    else:
        _require(
            bool(anchors) and bool(terms.all_of or terms.any_of),
            f'{behavior_id}: needs "anchors" and "all" or "any" terms, or '
            '"match: judge"',
        )
    return Behavior(
        behavior_id=behavior_id,
        behavior=str(raw["behavior"]),
        status=str(status),
        tests=tests,
        anchors=anchors,
        terms=terms,
        judge_only=judge_only,
    )


def load_catalog(path: Path) -> Catalog:
    """Loads and structurally validates a catalog file.

    Raises ManifestError on any structural problem. Does not touch the wpt
    checkout; see validate_catalog_against_checkout.
    """
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManifestError(f"cannot read catalog {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ManifestError(f"invalid YAML in {path}: {exc}") from exc

    _require(isinstance(raw, dict), "catalog root must be a mapping")
    for key in ("feature", "canary", "wpt_upstream_commit"):
        _require(
            isinstance(raw.get(key), str) and bool(raw.get(key)),
            f'missing or empty "{key}"',
        )
    _require(
        raw["feature"] == path.stem,
        f'"feature" is {raw["feature"]!r} but the file is {path.name}',
    )
    spec_urls = _strings(raw.get("spec_urls"), "spec_urls")
    _require(bool(spec_urls), 'catalog needs "spec_urls"')

    raw_groups = raw.get("anchor_groups") or {}
    _require(isinstance(raw_groups, dict), '"anchor_groups" must be a mapping')
    groups = {
        str(name): _strings(anchors, f"anchor_groups.{name}")
        for name, anchors in raw_groups.items()
    }

    raw_behaviors = raw.get("behaviors")
    _require(
        isinstance(raw_behaviors, list)
        and bool(raw_behaviors)
        and all(isinstance(item, dict) for item in raw_behaviors),
        '"behaviors" must be a non-empty list of mappings',
    )
    behaviors = [
        _parse_behavior(item, i, groups) for i, item in enumerate(raw_behaviors)
    ]
    seen: set[str] = set()
    for behavior in behaviors:
        _require(
            behavior.behavior_id not in seen,
            f"duplicate behavior id: {behavior.behavior_id}",
        )
        seen.add(behavior.behavior_id)

    return Catalog(
        feature=raw["feature"],
        canary=raw["canary"],
        wpt_upstream_commit=raw["wpt_upstream_commit"],
        spec_urls=spec_urls,
        behaviors=behaviors,
        source_path=path,
    )


def validate_catalog_against_checkout(
    catalog: Catalog, wpt_dir: Path, pin: str
) -> list[str]:
    """Cross-checks a catalog against a wpt checkout at the commit ``pin``.

    Returns a list of human-readable problems (empty = clean). A catalog's
    statuses only hold at the commit they were checked against.
    """
    problems: list[str] = []
    if catalog.wpt_upstream_commit != pin:
        problems.append(
            f"{catalog.feature}: statuses were checked at "
            f"{catalog.wpt_upstream_commit}, not the pin {pin}"
        )
    for behavior in catalog.behaviors:
        for test in behavior.tests:
            if not (wpt_dir / test).is_file():
                problems.append(
                    f"{behavior.behavior_id}: test not found in checkout: "
                    f"{test}"
                )
    return problems
