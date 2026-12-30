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

"""Local bundle hashing, summary writing, and private bundle upload.

The hashing and summary helpers have no cloud dependency. Uploads go through a
small injectable backend so tests can use a fake backend and CI can inject a
real GCS bucket/client.
"""

from __future__ import annotations

import hashlib
import importlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

BUNDLE_HASH_EXCLUDES = frozenset({"gap-summary.json"})
ALLOWED_BUNDLE_SUFFIXES = frozenset({".json", ".md", ".log", ".txt"})


class GapUploadError(RuntimeError):
    """Raised when a gap bundle is unsafe or inconsistent to upload."""


class UploadBackend(Protocol):
    """Minimal backend interface for uploading one private object."""

    def upload_file(
        self,
        *,
        source: Path,
        name: str,
        content_type: str,
        metadata: Mapping[str, str],
    ) -> None:
        """Upload source bytes to name with private access and metadata."""


@dataclass(frozen=True)
class UploadedObject:
    name: str
    sha256: str
    content_type: str


def sha256_file(path: Path) -> str:
    """Hash one file's bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_tree(root: Path, *, exclude: Iterable[str] = ()) -> str:
    """Hash a bundle deterministically from relative paths and file hashes.

    The summary is excluded so the bundle hash stays stable after the summary
    is written into the same directory.
    """
    excluded = set(exclude)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"symlink in bundle: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative in excluded:
            continue
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def write_gap_summary(
    out_dir: Path,
    *,
    status: str,
    worst_gap_recall: float,
    aggregate_gap_recall: float,
    mechanical_failures: int,
    judge_failures: int,
    wpt_pin: str,
    commit: str | None,
    build_id: str | None,
    catalog_sha256s: Mapping[str, str | None],
) -> Path:
    """Write the private summary consumed by the bundle uploader."""
    payload: dict[str, Any] = {
        "status": status,
        "worst_gap_recall": worst_gap_recall,
        "aggregate_gap_recall": aggregate_gap_recall,
        "mechanical_failures": mechanical_failures,
        "judge_failures": judge_failures,
        "wpt_pin": wpt_pin,
        "commit": commit,
        "build_id": build_id,
        "report_sha256": sha256_file(out_dir / "report.md"),
        "report_json_sha256": sha256_file(out_dir / "report.json"),
        "bundle_sha256": sha256_tree(out_dir, exclude=BUNDLE_HASH_EXCLUDES),
        "catalog_sha256s": dict(catalog_sha256s),
    }
    summary_path = out_dir / "gap-summary.json"
    summary_path.write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    return summary_path


def validate_bundle_tree(bundle_dir: Path) -> list[Path]:
    """Return the uploadable files or reject unsafe bundle contents."""
    if not bundle_dir.is_dir():
        raise GapUploadError(f"bundle directory is missing: {bundle_dir}")
    files: list[Path] = []
    for path in sorted(bundle_dir.rglob("*")):
        if path.is_symlink():
            raise GapUploadError(f"symlink in bundle: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(bundle_dir)
        parts = relative.parts
        if relative.is_absolute() or any(
            part in {"", ".", ".."} for part in parts
        ):
            raise GapUploadError(f"unsafe bundle path: {relative.as_posix()}")
        if path.suffix.lower() not in ALLOWED_BUNDLE_SUFFIXES:
            raise GapUploadError(
                f"unexpected bundle file type: {relative.as_posix()}"
            )
        files.append(path)
    return files


def parse_report_bucket(value: str) -> str:
    """Return a bucket name from a gs:// URL or a bare bucket name."""
    bucket = value.strip()
    if bucket.startswith("gs://"):
        bucket = bucket[len("gs://") :]
    bucket = bucket.strip("/")
    if not bucket or "/" in bucket or any(char.isspace() for char in bucket):
        raise GapUploadError(f"invalid report bucket: {value}")
    return bucket


def build_object_metadata(
    *,
    digest: str,
    commit: str | None,
    pr: str | None,
    wpt_pin: str,
    status: str,
) -> dict[str, str]:
    """Build the common private-object metadata."""
    return {
        "sha256": digest,
        "commit": commit or "",
        "pr": pr or "",
        "wpt_pin": wpt_pin,
        "status": status,
    }


def upload_bundle(
    *,
    bundle_dir: Path,
    backend: UploadBackend,
    commit: str,
    build_id: str,
    wpt_pin: str,
    status: str,
    pr: str | None = None,
) -> list[UploadedObject]:
    """Upload a validated bundle under an immutable commit/build prefix."""
    files = validate_bundle_tree(bundle_dir)
    summary_path = bundle_dir / "gap-summary.json"
    if summary_path not in files:
        raise GapUploadError("gap-summary.json is missing from the bundle")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    bundle_hash = sha256_tree(bundle_dir, exclude=BUNDLE_HASH_EXCLUDES)
    if summary.get("bundle_sha256") != bundle_hash:
        raise GapUploadError("bundle hash does not match gap-summary.json")
    if summary.get("report_sha256") != sha256_file(bundle_dir / "report.md"):
        raise GapUploadError("report.md hash does not match the summary")
    if summary.get("report_json_sha256") != sha256_file(
        bundle_dir / "report.json"
    ):
        raise GapUploadError("report.json hash does not match the summary")

    prefix = PurePosixPath(commit) / build_id
    uploaded: list[UploadedObject] = []
    for path in files:
        relative = path.relative_to(bundle_dir).as_posix()
        name = (prefix / relative).as_posix()
        digest = sha256_file(path)
        backend.upload_file(
            source=path,
            name=name,
            content_type=_content_type(path),
            metadata=build_object_metadata(
                digest=digest,
                commit=summary.get("commit") or commit,
                pr=pr,
                wpt_pin=summary.get("wpt_pin") or wpt_pin,
                status=summary.get("status") or status,
            ),
        )
        uploaded.append(
            UploadedObject(
                name=name,
                sha256=digest,
                content_type=_content_type(path),
            )
        )
    return uploaded


def _content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "application/json"
    if suffix == ".md":
        return "text/markdown"
    if suffix == ".log":
        return "text/plain"
    return "text/plain"


class GCSBucketBackend:
    """Upload backend backed by an injected GCS bucket object.

    The bucket/client is supplied by CI so local runs and tests do not need
    cloud credentials. Uploaded blobs keep the bucket's private ACLs.
    """

    def __init__(self, bucket: Any) -> None:
        self.bucket = bucket

    def upload_file(
        self,
        *,
        source: Path,
        name: str,
        content_type: str,
        metadata: Mapping[str, str],
    ) -> None:
        blob = self.bucket.blob(name)
        blob.metadata = dict(metadata)
        blob.upload_from_filename(str(source), content_type=content_type)


def create_gcs_upload_backend(report_bucket: str) -> GCSBucketBackend:
    """Create a GCS backend from ADC; only called when a bucket is configured."""
    storage = importlib.import_module("google.cloud.storage")
    bucket_name = parse_report_bucket(report_bucket)
    return GCSBucketBackend(storage.Client().bucket(bucket_name))
