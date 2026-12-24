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

"""Tests for local gap bundle hashing and summary writing."""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from google.cloud import storage  # type: ignore[import-untyped]

from benchmark.gap_upload import (
    BUNDLE_HASH_EXCLUDES,
    GapUploadError,
    GCSBucketBackend,
    parse_report_bucket,
    sha256_file,
    sha256_tree,
    upload_bundle,
    write_gap_summary,
)


class FakeUploadBackend:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def upload_file(
        self,
        *,
        source: Path,
        name: str,
        content_type: str,
        metadata: Mapping[str, str],
    ) -> None:
        self.calls.append(
            {
                "source": source,
                "name": name,
                "content_type": content_type,
                "metadata": dict(metadata),
            }
        )


def test_sha256_file_hashes_bytes(tmp_path: Path) -> None:
    path = tmp_path / "report.md"
    path.write_text("aggregate report\n", encoding="utf-8")

    assert (
        sha256_file(path) == hashlib.sha256(b"aggregate report\n").hexdigest()
    )


def test_sha256_tree_is_stable_and_excludes_summary(tmp_path: Path) -> None:
    (tmp_path / "report.json").write_text("{}\n", encoding="utf-8")
    nested = tmp_path / "runs" / "feature" / "rep-0"
    nested.mkdir(parents=True)
    (nested / "catalog_matches.json").write_text("[]\n", encoding="utf-8")
    tree_hash = sha256_tree(tmp_path, exclude=BUNDLE_HASH_EXCLUDES)

    (tmp_path / "gap-summary.json").write_text("{}\n", encoding="utf-8")
    assert sha256_tree(tmp_path, exclude=BUNDLE_HASH_EXCLUDES) == tree_hash
    assert sha256_tree(tmp_path) != tree_hash

    (nested / "catalog_matches.json").write_text("[1]\n", encoding="utf-8")
    assert sha256_tree(tmp_path, exclude=BUNDLE_HASH_EXCLUDES) != tree_hash


def test_sha256_tree_rejects_symlinks(tmp_path: Path) -> None:
    (tmp_path / "real.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "link.json").symlink_to(tmp_path / "real.json")

    with pytest.raises(ValueError, match="symlink in bundle"):
        sha256_tree(tmp_path)


def test_write_gap_summary_records_bundle_contract(tmp_path: Path) -> None:
    report_md = tmp_path / "report.md"
    report_md.write_text("# Gap Analysis Report\n", encoding="utf-8")
    report_json = tmp_path / "report.json"
    report_json.write_text("{}\n", encoding="utf-8")
    tree_hash = sha256_tree(tmp_path, exclude=BUNDLE_HASH_EXCLUDES)

    summary_path = write_gap_summary(
        tmp_path,
        status="pass",
        worst_gap_recall=1.0,
        aggregate_gap_recall=1.0,
        mechanical_failures=0,
        judge_failures=0,
        wpt_pin="wpt-pin",
        commit="repo-commit",
        build_id="build-123",
        catalog_sha256s={"feature": "catalog-hash"},
    )

    data = json.loads(summary_path.read_text(encoding="utf-8"))
    assert data == {
        "status": "pass",
        "worst_gap_recall": 1.0,
        "aggregate_gap_recall": 1.0,
        "mechanical_failures": 0,
        "judge_failures": 0,
        "wpt_pin": "wpt-pin",
        "commit": "repo-commit",
        "build_id": "build-123",
        "report_sha256": sha256_file(report_md),
        "report_json_sha256": sha256_file(report_json),
        "bundle_sha256": tree_hash,
        "catalog_sha256s": {"feature": "catalog-hash"},
    }
    assert data["bundle_sha256"] == sha256_tree(
        tmp_path, exclude=BUNDLE_HASH_EXCLUDES
    )

    serialized = summary_path.read_text(encoding="utf-8")
    for sentinel in [
        "behavior-id",
        "anchor-id",
        "term",
        "catalog_matches.json",
        "judge_verdicts.json",
        "gs://",
        "https://",
    ]:
        assert sentinel not in serialized


def _write_bundle(tmp_path: Path) -> Path:
    nested = tmp_path / "runs" / "feature" / "rep-0"
    nested.mkdir(parents=True)
    (tmp_path / "report.md").write_text("# Report\n", encoding="utf-8")
    (tmp_path / "report.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "score.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "build.log").write_text("ok\n", encoding="utf-8")
    (nested / "catalog_matches.json").write_text("[]\n", encoding="utf-8")
    write_gap_summary(
        tmp_path,
        status="fail",
        worst_gap_recall=0.5,
        aggregate_gap_recall=0.5,
        mechanical_failures=1,
        judge_failures=2,
        wpt_pin="wpt-pin",
        commit="repo-commit",
        build_id="build-123",
        catalog_sha256s={"feature": "catalog-hash"},
    )
    return tmp_path


def test_upload_bundle_uses_immutable_prefix_and_private_metadata(
    tmp_path: Path,
) -> None:
    bundle = _write_bundle(tmp_path)
    backend = FakeUploadBackend()

    uploaded = upload_bundle(
        bundle_dir=bundle,
        backend=backend,
        commit="commit-sha",
        build_id="build-456",
        wpt_pin="wpt-pin",
        status="fail",
        pr="42",
    )

    assert [item.name for item in uploaded] == [
        "commit-sha/build-456/build.log",
        "commit-sha/build-456/gap-summary.json",
        "commit-sha/build-456/report.json",
        "commit-sha/build-456/report.md",
        "commit-sha/build-456/runs/feature/rep-0/catalog_matches.json",
        "commit-sha/build-456/score.json",
    ]
    assert all(item.sha256 for item in uploaded)
    assert [call["source"] for call in backend.calls] == [
        bundle / item.name.removeprefix("commit-sha/build-456/")
        for item in uploaded
    ]
    for call in backend.calls:
        assert (
            call["content_type"]
            == {
                ".json": "application/json",
                ".log": "text/plain",
                ".md": "text/markdown",
            }[Path(call["name"]).suffix]
        )
        assert call["metadata"] == {
            "sha256": sha256_file(call["source"]),
            "commit": "repo-commit",
            "pr": "42",
            "wpt_pin": "wpt-pin",
            "status": "fail",
        }


def test_upload_bundle_rejects_unexpected_file_type(tmp_path: Path) -> None:
    bundle = _write_bundle(tmp_path)
    (bundle / "notes.csv").write_text("x\n", encoding="utf-8")

    with pytest.raises(GapUploadError, match="unexpected bundle file type"):
        upload_bundle(
            bundle_dir=bundle,
            backend=FakeUploadBackend(),
            commit="commit-sha",
            build_id="build-456",
            wpt_pin="wpt-pin",
            status="fail",
        )


def test_upload_bundle_rejects_mismatched_summary(tmp_path: Path) -> None:
    bundle = _write_bundle(tmp_path)
    (bundle / "report.md").write_text("# Changed\n", encoding="utf-8")
    backend = FakeUploadBackend()

    with pytest.raises(GapUploadError, match="bundle hash|report.md hash"):
        upload_bundle(
            bundle_dir=bundle,
            backend=backend,
            commit="commit-sha",
            build_id="build-456",
            wpt_pin="wpt-pin",
            status="fail",
        )
    assert backend.calls == []


def test_validate_bundle_tree_rejects_symlinks(tmp_path: Path) -> None:
    bundle = _write_bundle(tmp_path)
    outside = tmp_path.parent / "outside.json"
    outside.write_text("{}\n", encoding="utf-8")
    (bundle / "linked.json").symlink_to(outside)

    with pytest.raises(GapUploadError, match="symlink in bundle"):
        upload_bundle(
            bundle_dir=bundle,
            backend=FakeUploadBackend(),
            commit="commit-sha",
            build_id="build-456",
            wpt_pin="wpt-pin",
            status="fail",
        )


def test_upload_bundle_requires_private_summary(tmp_path: Path) -> None:
    bundle = _write_bundle(tmp_path)
    (bundle / "gap-summary.json").unlink()

    with pytest.raises(GapUploadError, match="gap-summary.json is missing"):
        upload_bundle(
            bundle_dir=bundle,
            backend=FakeUploadBackend(),
            commit="commit-sha",
            build_id="build-456",
            wpt_pin="wpt-pin",
            status="fail",
        )


def test_parse_report_bucket_accepts_gs_url_and_bare_name() -> None:
    assert parse_report_bucket("gs://private-reports") == "private-reports"
    assert parse_report_bucket("private-reports") == "private-reports"
    assert parse_report_bucket(" gs://private-reports/ ") == "private-reports"


@pytest.mark.parametrize(
    "value", ["", "gs://", "gs://bucket/path", "https://bucket", "bad bucket"]
)
def test_parse_report_bucket_rejects_invalid_values(value: str) -> None:
    with pytest.raises(GapUploadError, match="invalid report bucket"):
        parse_report_bucket(value)


def test_gcs_bucket_backend_uploads_without_public_acl(
    tmp_path: Path,
) -> None:
    source = tmp_path / "report.json"
    source.write_text("{}\n", encoding="utf-8")

    blob = create_autospec(storage.Blob, instance=True)
    bucket = create_autospec(storage.Bucket, instance=True)
    bucket.blob.return_value = blob
    backend = GCSBucketBackend(bucket)
    metadata = {"sha256": "digest", "status": "pass"}

    backend.upload_file(
        source=source,
        name="commit/build/report.json",
        content_type="application/json",
        metadata=metadata,
    )

    bucket.blob.assert_called_once_with("commit/build/report.json")
    assert blob.metadata == metadata
    blob.upload_from_filename.assert_called_once_with(
        str(source), content_type="application/json"
    )
