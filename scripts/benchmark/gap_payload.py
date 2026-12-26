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
"""Shared payload contract for gap scoring."""

from __future__ import annotations

from typing import TypedDict

from wptgen.phases.report_render import RequirementAudit


class GapPayload(TypedDict):
    rows: list[RequirementAudit]
    suggestions_by_requirement: dict[str, list[str]]
    spec_quotes: list[str]
    spec_quotes_by_requirement: dict[str, str]
    # Every requirement id mapped to its spec URL, or an empty string when
    # wpt-gen could not locate the quote while extracting requirements.
    spec_urls_by_requirement: dict[str, str]
