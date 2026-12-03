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
"""Manifest loading and validation for the gap-analysis suite.

Reads pinned WPT and web-features commits, the run canary, pinned spec inputs,
and feature sets from ``benchmarks/gap/manifest.yaml``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml

_FEATURE_SETS = ("smoke", "dev")


class GapManifestError(RuntimeError):
    """A gap manifest that is structurally invalid."""


@dataclass(frozen=True)
class PinnedSpecUrl:
    url: str
    sha256: str


@dataclass(frozen=True)
class GapEntry:
    id: str
    catalog: str
    spec_urls: list[PinnedSpecUrl]

    def catalog_path(self, catalog_dir: Path) -> Path:
        """Resolve this entry's catalog under the runtime catalog directory."""
        return catalog_dir / self.catalog


@dataclass(frozen=True)
class GapManifest:
    wpt_upstream_commit: str
    web_features_commit: str
    canary: str
    entries: list[GapEntry]
    feature_sets: dict[str, list[str]]


def select_gap_entries(
    manifest: GapManifest, feature_set: str
) -> list[GapEntry]:
    """Return the entries named by a feature set."""
    try:
        ids = manifest.feature_sets[feature_set]
    except KeyError as exc:
        raise GapManifestError(f"unknown feature set: {feature_set}") from exc
    by_id = {entry.id: entry for entry in manifest.entries}
    return [by_id[entry_id] for entry_id in ids]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise GapManifestError(message)


def _mapping(raw: Any, message: str) -> dict[str, Any]:
    _require(isinstance(raw, dict), message)
    return cast(dict[str, Any], raw)


def _string(raw: dict[str, Any], key: str, message: str) -> str:
    value = raw.get(key)
    _require(isinstance(value, str) and bool(value.strip()), message)
    return str(value)


def _parse_spec_url(raw: Any, entry_id: str, index: int) -> PinnedSpecUrl:
    row = _mapping(raw, f"{entry_id}: spec_urls[{index}] must be a mapping")
    return PinnedSpecUrl(
        url=_string(row, "url", f'{entry_id}: spec_urls[{index}] needs "url"'),
        sha256=_string(
            row, "sha256", f'{entry_id}: spec_urls[{index}] needs "sha256"'
        ),
    )


def _parse_entry(raw: Any, index: int) -> GapEntry:
    row = _mapping(raw, f"entries[{index}] must be a mapping")
    entry_id = _string(row, "id", f'entries[{index}]: missing or empty "id"')

    catalog = _string(row, "catalog", f'{entry_id}: missing or empty "catalog"')
    _require(
        catalog == Path(catalog).name
        and catalog not in {".", ".."}
        and "\\" not in catalog,
        f'{entry_id}: "catalog" must be a file name',
    )

    raw_urls = row.get("spec_urls")
    _require(
        isinstance(raw_urls, list) and bool(raw_urls),
        f'{entry_id}: "spec_urls" must be a non-empty list',
    )
    spec_urls = [
        _parse_spec_url(item, entry_id, item_index)
        for item_index, item in enumerate(raw_urls)
    ]
    return GapEntry(id=entry_id, catalog=catalog, spec_urls=spec_urls)


def _parse_feature_sets(raw: Any, entry_ids: set[str]) -> dict[str, list[str]]:
    data = _mapping(raw, '"feature_sets" must be a mapping')
    missing = [name for name in _FEATURE_SETS if name not in data]
    _require(
        not missing,
        f'feature_sets missing: {", ".join(missing)}',
    )

    sets: dict[str, list[str]] = {}
    for name, raw_ids in data.items():
        _require(
            isinstance(name, str) and bool(name),
            "feature_sets names must be non-empty strings",
        )
        _require(
            isinstance(raw_ids, list),
            f'feature_sets["{name}"] must be a list of entry ids',
        )
        ids: list[str] = []
        for index, entry_id in enumerate(raw_ids):
            _require(
                isinstance(entry_id, str) and bool(entry_id),
                f'feature_sets["{name}"][{index}] must be an entry id',
            )
            _require(
                entry_id in entry_ids,
                f'feature_sets["{name}"] references unknown entry: '
                f"{entry_id}",
            )
            ids.append(entry_id)
        _require(
            len(ids) == len(set(ids)),
            f'feature_sets["{name}"] has duplicate entry ids',
        )
        sets[str(name)] = ids

    _require(
        set(sets["smoke"]) <= set(sets["dev"]),
        "feature_sets.smoke must be a subset of feature_sets.dev",
    )
    return sets


def load_gap_manifest(path: Path) -> GapManifest:
    """Load and structurally validate the gap benchmark manifest."""
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise GapManifestError(f"cannot read manifest {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise GapManifestError(f"invalid YAML in {path}: {exc}") from exc

    root = _mapping(raw, "manifest root must be a mapping")
    _require(
        "gap_corpus" not in root,
        '"gap_corpus" is no longer supported; use "entries"',
    )

    wpt_upstream_commit = _string(
        root,
        "wpt_upstream_commit",
        '"wpt_upstream_commit" is required',
    )
    web_features_commit = _string(
        root,
        "web_features_commit",
        '"web_features_commit" is required',
    )
    canary = _string(root, "canary", '"canary" is required')

    raw_entries = root.get("entries")
    _require(
        isinstance(raw_entries, list) and bool(raw_entries),
        '"entries" must be a non-empty list',
    )
    entries = [
        _parse_entry(item, index) for index, item in enumerate(raw_entries)
    ]

    entry_ids: set[str] = set()
    for entry in entries:
        _require(
            entry.id not in entry_ids,
            f"duplicate entry id: {entry.id}",
        )
        entry_ids.add(entry.id)

    return GapManifest(
        wpt_upstream_commit=wpt_upstream_commit,
        web_features_commit=web_features_commit,
        canary=canary,
        entries=entries,
        feature_sets=_parse_feature_sets(root.get("feature_sets"), entry_ids),
    )
