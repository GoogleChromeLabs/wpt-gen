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

"""Tests for the gap benchmark's Cloud Build steps.

They only read the config: the steps post to GitHub, so they are never run.
"""

from pathlib import Path
from typing import Any

import yaml

CONFIG: dict[str, Any] = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "cloudbuild.yaml").read_text(
        encoding="utf-8"
    )
)
STEP_IDS = [step["id"] for step in CONFIG["steps"]]


def _script(step_id: str) -> str:
    return str(CONFIG["steps"][STEP_IDS.index(step_id)]["args"][-1])


def test_gap_step_is_off_by_default() -> None:
    script = _script("run-gap-benchmark")

    assert CONFIG["substitutions"]["_GAP_SELECT"] == ""
    skip = script.index('if [ -z "${_GAP_SELECT}" ]')
    assert skip < script.index("exit 0") < script.index("gap_runner.py")


def test_gap_step_uses_its_own_checkout_at_its_pin() -> None:
    script = _script("run-gap-benchmark")

    assert "benchmarks/gap/manifest.yaml)" in script
    assert 'worktree add --detach /workspace/wpt-gap "$${gap_pin}"' in script
    assert "--wpt-dir /workspace/wpt-gap" in script


def test_gap_step_gates_and_upload_are_optional() -> None:
    script = _script("run-gap-benchmark")

    for name in ("_GAP_MIN_RECALL", "_ARTIFACT_BUCKET"):
        assert CONFIG["substitutions"][name] == ""
        assert f'if [ -n "${{{name}}}" ]' in script


def test_gap_step_posts_only_the_aggregate_report() -> None:
    script = _script("run-gap-benchmark")

    assert "gap_report=bench-runs/gap/report.md" in script
    assert script.count("--body-file") == 1
    assert '--body-file "$${gap_report}"' in script


def test_last_step_fails_the_build_for_either_benchmark() -> None:
    assert STEP_IDS[-1] == "check-benchmark-status"
    assert "for name in evaluator gap" in _script("check-benchmark-status")
    for step_id, name in (
        ("run-benchmark", "evaluator"),
        ("run-gap-benchmark", "gap"),
    ):
        assert f"> /workspace/{name}-status" in _script(step_id)
