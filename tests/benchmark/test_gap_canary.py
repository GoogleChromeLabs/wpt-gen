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

"""Tests for public benchmark canary GUID verification."""

from pathlib import Path

import pytest

from benchmark.check_gap_canary import (
    EXISTING_CANARY,
    REPO_ROOT,
    STANDARD_CANARY,
    check_gap_canary,
    main,
)


def _write_yaml(
    path: Path, *, canary: str = EXISTING_CANARY, standard: bool = True
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"canary: {canary}\n"]
    if standard:
        lines.append(f"# standard canary: {STANDARD_CANARY}\n")
    path.write_text("".join(lines), encoding="utf-8")


def _write_seed(
    path: Path, *, existing: bool = True, standard: bool = True
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if existing:
        lines.append(f"<!-- canary {EXISTING_CANARY} -->\n")
    if standard:
        lines.append(f"<!-- canary {STANDARD_CANARY} -->\n")
    path.write_text("".join(lines), encoding="utf-8")


def _write_corpus(root: Path) -> Path:
    _write_yaml(root / "benchmarks/manifest.yaml")
    _write_yaml(root / "benchmarks/gap/manifest.yaml")
    _write_yaml(root / "benchmarks/gap/catalogs/audiolistener.yaml")
    _write_yaml(root / "benchmarks/gap/catalogs/display-flow-root.yaml")
    _write_seed(root / "benchmarks/seeds/clean/seed.html")
    _write_seed(root / "benchmarks/seeds/testharness/seed.js")
    return root


def test_committed_benchmark_files_carry_both_canaries() -> None:
    assert check_gap_canary(REPO_ROOT) == []


def test_check_gap_canary_accepts_written_corpus(tmp_path: Path) -> None:
    assert check_gap_canary(_write_corpus(tmp_path)) == []


def test_check_gap_canary_reports_missing_standard_guid(tmp_path: Path) -> None:
    root = _write_corpus(tmp_path)
    catalog = root / "benchmarks/gap/catalogs/audiolistener.yaml"
    catalog.write_text(
        catalog.read_text(encoding="utf-8").replace(STANDARD_CANARY, ""),
        encoding="utf-8",
    )
    seed = root / "benchmarks/seeds/clean/seed.html"
    seed.write_text(
        seed.read_text(encoding="utf-8").replace(STANDARD_CANARY, ""),
        encoding="utf-8",
    )

    errors = check_gap_canary(root)

    assert len(errors) == 2
    assert all("missing standard canary" in error for error in errors)
    assert any("audiolistener.yaml" in error for error in errors)
    assert any("seed.html" in error for error in errors)


def test_check_gap_canary_requires_unchanged_canary_field(
    tmp_path: Path,
) -> None:
    root = _write_corpus(tmp_path)
    manifest = root / "benchmarks/manifest.yaml"
    manifest.write_text("canary: changed-guid\n", encoding="utf-8")

    errors = check_gap_canary(root)

    assert any(
        "canary field must stay" in error and str(manifest) in error
        for error in errors
    )


def test_check_gap_canary_reports_missing_existing_guid_in_seed(
    tmp_path: Path,
) -> None:
    root = _write_corpus(tmp_path)
    seed = root / "benchmarks/seeds/testharness/seed.js"
    seed.write_text(
        seed.read_text(encoding="utf-8").replace(EXISTING_CANARY, ""),
        encoding="utf-8",
    )

    errors = check_gap_canary(root)

    assert any(
        "missing existing canary" in error and "seed.js" in error
        for error in errors
    )


def test_check_gap_canary_reports_missing_corpus(tmp_path: Path) -> None:
    manifest = tmp_path / "benchmarks/manifest.yaml"
    errors = check_gap_canary(tmp_path)

    assert f"{manifest}: missing file" in errors
    assert any("no gap catalogs found" in e for e in errors)
    assert any("no seed files found" in e for e in errors)


def test_main_returns_zero_for_committed_corpus() -> None:
    assert main(["--root", str(REPO_ROOT)]) == 0


def test_main_reports_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_corpus(tmp_path)
    catalog = root / "benchmarks/gap/catalogs/display-flow-root.yaml"
    catalog.write_text("canary: wrong\n", encoding="utf-8")

    code = main(["--root", str(root)])

    captured = capsys.readouterr()
    assert code == 1
    assert "canary check:" in captured.err
    assert "canary field must stay" in captured.err
