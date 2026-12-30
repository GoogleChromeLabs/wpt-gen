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

"""Phase 5: Mapping - Recording generated tests in WEB_FEATURES.yml."""

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any

import yaml

from wptgen.config import Config
from wptgen.context import fetch_feature_yaml
from wptgen.metadata import (
    ACTION_ALREADY_MAPPED,
    WEB_FEATURES_YML,
    MappingChange,
    WebFeaturesYmlError,
    classify_test_files,
    current_features,
    map_test,
)
from wptgen.models import WorkflowContext, WorkflowError
from wptgen.ui import UIProvider
from wptgen.web_features_manifest import (
    WebFeaturesManifestError,
    build_manifest_at,
    features_for_paths,
    load_manifest_data,
    url_to_source_path,
)

AFTER_MANIFEST_FILENAME = "web_features_manifest.after.json"
REPORT_FILENAME = "web_features_mapping.json"
# The form of web-features IDs, e.g. `grid`, `css-nesting`.
_FEATURE_ID = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@dataclass
class PlannedMapping:
    """The features one generated test will be mapped to."""

    test_path: str
    feature_ids: list[str]
    reason: str = ""
    review: list[str] = field(default_factory=list)


@dataclass
class MappingReport:
    """What the mapping phase did, saved as `web_features_mapping.json`."""

    feature_id: str
    planned: list[PlannedMapping] = field(default_factory=list)
    changes: list[MappingChange] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    approved: bool = True
    after_manifest: str | None = None
    # Whether the edits were undone because WPT couldn't use them.
    reverted: bool = False
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_id": self.feature_id,
            "planned": [asdict(p) for p in self.planned],
            "changes": [c.to_dict() for c in self.changes],
            "skipped": self.skipped,
            "approved": self.approved,
            "after_manifest": self.after_manifest,
            "reverted": self.reverted,
            "problems": self.problems,
        }


def _ids(feature_ids: list[str]) -> str:
    return ", ".join(feature_ids)


def _plan(
    context: WorkflowContext,
    wpt_root: Path,
    tests: list[str],
    kept: dict[str, list[str]],
) -> list[PlannedMapping]:
    """Combines each test's declared features with its existing mapping."""
    feature_id = context.feature_id or ""
    planned = []
    for rel in tests:
        declared = context.feature_mappings.get(str(wpt_root / rel), {})
        ids = list(declared.get("feature_ids") or [feature_id])
        reason = declared.get("reason", "")
        review = []
        if feature_id not in ids:
            ids.insert(0, feature_id)
            review.append(f"{feature_id} wasn't declared; added")
        others = [f for f in ids if f != feature_id]
        if others:
            why = reason or "no reason given"
            review.append(f"also covers {_ids(others)}: {why}")
        previous = [f for f in kept.get(rel, []) if f not in ids]
        if previous:
            review.append(f"already mapped to {_ids(previous)}; kept")
        ids += previous
        current = current_features(wpt_root, Path(rel))
        extra = [f for f in current if f not in ids]
        if extra and set(ids) <= set(current):
            review.append(f"the directory's rules also map it to {_ids(extra)}")
        planned.append(PlannedMapping(rel, ids, reason, review))
    return planned


def unknown_features(
    feature_ids: set[str], known: set[str], ref: str
) -> list[str]:
    """The feature IDs that aren't `known` and web-features doesn't have at
    `ref`."""
    try:
        return sorted(
            f
            for f in feature_ids - known
            if not _FEATURE_ID.fullmatch(f)
            or fetch_feature_yaml(f, ref=ref) is None
        )
    except (OSError, HTTPException, ValueError, yaml.YAMLError) as e:
        raise WorkflowError(f"Could not check web feature IDs: {e}") from e


def _committed(wpt_root: Path, rel_paths: list[str]) -> list[str]:
    """The files git already tracks, i.e. existing tests, not new ones."""
    try:
        result = subprocess.run(
            ["git", "-C", str(wpt_root), "ls-files", "-z", "--", *rel_paths],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [p for p in result.stdout.split("\0") if p]


def _url_path(url: str) -> str:
    return url.split("#", 1)[0].split("?", 1)[0]


def _lost_mappings(
    before_path: str, after_path: Path, wpt_root: Path, edited: set[str]
) -> list[str]:
    """Lists tests under an edited directory that lost a mapping."""
    before = load_manifest_data(before_path)
    after = load_manifest_data(after_path)
    lost = []
    for feature, urls in before.items():
        # Variants of a test (`?a`, `?b`) count as the test.
        still = {_url_path(u) for u in after.get(feature, [])}
        for url in sorted(u for u in set(urls) if _url_path(u) not in still):
            rel = _url_path(url).lstrip("/")
            if any(d == "" or rel.startswith(f"{d}/") for d in edited) and (
                url_to_source_path(url, wpt_root) is not None
            ):
                lost.append(f"{url} is no longer mapped to {feature}")
    return lost


def _write_report(state_dir: Path, report: MappingReport) -> None:
    with open(state_dir / REPORT_FILENAME, "w", encoding="utf-8") as f:
        json.dump(report.to_dict(), f, indent=2)


def _previous_attempt_failed(state_dir: Path, feature_id: str) -> bool:
    """Whether the last mapping report, for this feature, recorded problems.

    A resumed run finds the rules an earlier, failed attempt wrote already
    in place, so they still need checking.
    """
    try:
        with open(state_dir / REPORT_FILENAME, encoding="utf-8") as f:
            last = json.load(f)
    except (OSError, ValueError):
        return False
    return (
        isinstance(last, dict)
        and last.get("feature_id") == feature_id
        and bool(last.get("problems"))
    )


def _snapshot(wpt_root: Path, tests: list[str]) -> dict[Path, str | None]:
    """The rules files mapping the tests may edit, as they are now."""
    files = {wpt_root / Path(t).parent / WEB_FEATURES_YML for t in tests}
    return {
        f: f.read_text(encoding="utf-8") if f.is_file() else None for f in files
    }


def _restore(snapshot: dict[Path, str | None]) -> None:
    for path, text in snapshot.items():
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text, encoding="utf-8")


def run_web_features_mapping(
    context: WorkflowContext,
    config: Config,
    ui: UIProvider,
    state_dir: Path,
) -> MappingReport:
    """Maps generated tests to the features the generator declared for them.

    The planned mappings are listed, with notes on any that need a judgment
    call (more than the target feature, or an existing mapping that's kept),
    and confirmed before anything is written unless `--yes-tests` is set.
    The result is checked by rebuilding WPT's web-features manifest.

    Problems never stop the run; they're listed in `report.problems`. If
    the rules can't all be written, or WPT can't build the manifest with
    them, the `WEB_FEATURES.yml` files are put back as they were, so later
    runs aren't blocked. A mapping that WPT builds but that doesn't match
    the plan is left for review.
    """
    report = MappingReport(feature_id=context.feature_id or "")
    ui.on_phase_start(5, "Web Features Mapping")
    try:
        _map_and_check(context, config, ui, state_dir, report)
    except (WebFeaturesYmlError, WebFeaturesManifestError, WorkflowError) as e:
        report.problems.append(str(e))
    _write_report(state_dir, report)
    if report.problems:
        for problem in report.problems:
            ui.warning(problem)
    elif report.approved:
        ui.on_phase_complete("Web Features Mapping")
    return report


def _map_and_check(
    context: WorkflowContext,
    config: Config,
    ui: UIProvider,
    state_dir: Path,
    report: MappingReport,
) -> None:
    """Does the work of `run_web_features_mapping`, filling in `report`."""
    if not context.feature_id or not config.wpt_path:
        raise WorkflowError(
            "Mapping needs a web feature ID and a WPT checkout."
        )
    feature_id = context.feature_id
    wpt_root = Path(config.wpt_path).resolve()
    check_existing = _previous_attempt_failed(state_dir, feature_id)

    rel_paths: list[str] = []
    for path, _content, _suggestion in context.generated_tests or []:
        try:
            rel = Path(path).resolve().relative_to(wpt_root).as_posix()
        except ValueError:
            report.skipped[str(path)] = "outside the WPT checkout"
            continue
        if not (wpt_root / rel).is_file():
            report.skipped[rel] = "missing"
            continue
        if rel not in rel_paths:
            rel_paths.append(rel)

    types = classify_test_files(
        wpt_root, rel_paths, config.wpt_tools_path, config.python_command
    )
    tests = [r for r in rel_paths if types.get(r, "support") != "support"]
    report.skipped.update(
        {r: "not a test file" for r in rel_paths if r not in tests}
    )
    if not tests:
        ui.warning("No generated test files to map.")
        return

    before = (
        context.web_features_manifest.path
        if context.web_features_manifest
        else None
    )
    if before and not Path(before).is_file():
        # A resumed run's manifest may have been pruned from the cache.
        ui.warning(
            f"The run's web-features manifest is gone ({before}); "
            "existing tests' mappings are read from the rules instead."
        )
        before = None
    kept = (
        features_for_paths(before, tests)
        if before
        else {
            t: current_features(wpt_root, Path(t))
            for t in _committed(wpt_root, tests)
        }
    )
    report.planned = _plan(context, wpt_root, tests, kept)

    known = {feature_id} | (
        set(load_manifest_data(before)) if before else set()
    )
    unknown = unknown_features(
        {f for p in report.planned for f in p.feature_ids},
        known,
        config.web_features_ref,
    )
    if unknown:
        report.problems.append(f"Unknown web feature IDs: {_ids(unknown)}")
        return

    for p in report.planned:
        ui.info(f"{p.test_path}: {_ids(p.feature_ids)}")
        for note in p.review:
            ui.warning(f"  Review: {note}")
    if not config.yes_tests:
        if not ui.confirm("Write these WEB_FEATURES.yml mappings?"):
            report.approved = False
            ui.warning("Mapping skipped; the generated tests are unmapped.")
            return

    snapshot = _snapshot(wpt_root, tests)
    try:
        report.changes = [
            map_test(wpt_root, Path(p.test_path), p.feature_ids)
            for p in report.planned
        ]
    except WebFeaturesYmlError:
        _restore(snapshot)
        report.reverted = True
        raise
    if not check_existing and all(
        c.action == ACTION_ALREADY_MAPPED for c in report.changes
    ):
        ui.success("Every generated test was already mapped.")
        return

    ui.info("Rebuilding the web-features manifest to check the mapping...")
    try:
        after = build_manifest_at(
            wpt_root,
            state_dir / AFTER_MANIFEST_FILENAME,
            config.wpt_tools_path,
            config.python_command,
        )
    except WebFeaturesManifestError as e:
        _restore(snapshot)
        report.reverted = True
        raise WebFeaturesManifestError(
            f"WPT couldn't build the web-features manifest with the new "
            f"rules, so the WEB_FEATURES.yml edits were undone: {e}"
        ) from e
    report.after_manifest = str(after)
    mapped = features_for_paths(after, tests)
    for p in report.planned:
        missing = [f for f in p.feature_ids if f not in mapped[p.test_path]]
        if missing:
            report.problems.append(
                f"{p.test_path} is not mapped to {_ids(missing)} in "
                "the rebuilt manifest"
            )
    if before:
        # Rules a failed attempt wrote are in place now, so they count.
        edited = {
            "" if parent == "." else parent
            for c in report.changes
            if check_existing or c.action != ACTION_ALREADY_MAPPED
            for parent in [Path(c.yml_path).parent.as_posix()]
        }
        report.problems += _lost_mappings(before, after, wpt_root, edited)
    if not report.problems:
        ui.success(f"Mapped {len(tests)} test(s); the rebuilt manifest agrees.")
