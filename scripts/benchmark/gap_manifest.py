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
"""Manifest loading for the gap-analysis suite.

Reads the pinned WPT commit, run canary, and corpus entries from
``benchmarks/gap/manifest.yaml``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class GapEntry:
    id: str
    feature: str
    kind: str
    stage: str


def load_gap_manifest(
    path: Path,
) -> tuple[str, str, list[GapEntry]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    rows = data.get("gap_corpus", [])
    entries = [
        GapEntry(
            id=row["id"],
            feature=row["feature"],
            kind=row["kind"],
            stage=row["stage"],
        )
        for row in rows
    ]
    return (
        data["wpt_upstream_commit"],
        data["canary"],
        entries,
    )
