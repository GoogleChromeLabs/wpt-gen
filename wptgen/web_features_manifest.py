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

"""Resolution and caching of WPT's web-features manifest."""

import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1
CACHE_SUBDIR = "web-features-manifest"
# Generous, since the first ./wpt run bootstraps WPT's virtualenv.
BUILD_TIMEOUT_SECONDS = 1800
GIT_TIMEOUT_SECONDS = 120
KEEP_CACHED_MANIFESTS = 5
ERROR_OUTPUT_LINES = 40
# Builds the manifest with WPT's tools from another folder, since
# `wpt web-features-manifest` only maps the checkout its tools are in. Run as
# `python -c <script> <tools root> <wpt root> <dest>`.
_BUILD_SCRIPT = """
import sys
sys.path.insert(0, sys.argv[1])
import tools.localpaths
from tools.web_features.manifest import (
    CmdConfig, WebFeaturesMap, map_tests_to_web_features, write_manifest_file)
feature_map = WebFeaturesMap()
map_tests_to_web_features(CmdConfig(sys.argv[2], "/"), "", feature_map)
write_manifest_file(sys.argv[3], feature_map)
"""

# URL suffixes of tests generated from a .js file (".any." is handled apart).
_JS_SOURCE_URL_SUFFIXES = (".window.html", ".worker.html", ".extension.html")


class WebFeaturesManifestError(RuntimeError):
    """Raised when the web-features manifest cannot be obtained or read."""


@dataclass(frozen=True)
class WPTCheckout:
    """State of a local WPT checkout.

    `root` may be a folder inside a larger repository, such as Chromium's.
    `head` is the repository's HEAD, `tree` the folder's git tree at HEAD,
    and the dirty state covers only the folder.
    """

    root: str
    head: str
    dirty: bool
    dirty_fingerprint: str | None = None
    tree: str | None = None

    @property
    def cache_key(self) -> str:
        """Cache key for this checkout state."""
        base = self.tree or self.head
        if self.dirty and self.dirty_fingerprint:
            return f"{base}-dirty-{self.dirty_fingerprint[:16]}"
        return base

    def describe(self) -> str:
        """Returns a short summary of the checkout state."""
        base = f"HEAD {self.head[:10]}"
        if self.dirty:
            base += ", with uncommitted changes"
        return base

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WPTCheckout":
        return cls(
            root=data["root"],
            head=data["head"],
            dirty=data.get("dirty", False),
            dirty_fingerprint=data.get("dirty_fingerprint"),
            tree=data.get("tree"),
        )


@dataclass(frozen=True)
class ResolvedManifest:
    """A cached web-features manifest and the checkout it was made for."""

    path: str
    created_at: str
    checkout: WPTCheckout

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["checkout"] = self.checkout.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ResolvedManifest":
        return cls(
            path=data["path"],
            created_at=data["created_at"],
            checkout=WPTCheckout.from_dict(data["checkout"]),
        )


def _git(wpt_root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-C", str(wpt_root), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WebFeaturesManifestError(
            f"Could not run git in {wpt_root}: {e}"
        ) from e


def _git_text(wpt_root: Path, *args: str) -> str | None:
    result = _git(wpt_root, *args)
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace").strip()


def _dirty_fingerprint(wpt_root: Path, top: Path, status: bytes) -> str:
    """Hashes uncommitted changes in the folder, including untracked files.

    `status` paths are relative to the repository's top level, `top`.
    """
    digest = hashlib.sha256()
    digest.update(status)
    diff = _git(wpt_root, "diff", "HEAD", "--binary", "--", ".")
    digest.update(diff.stdout)

    entries = [e for e in status.split(b"\0") if e]
    for entry in entries:
        if not entry.startswith(b"?? "):
            continue
        rel_path = entry[3:].decode("utf-8", errors="replace")
        try:
            stat = (top / rel_path).stat()
        except OSError:
            continue
        digest.update(f"{rel_path}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    return digest.hexdigest()


def inspect_checkout(wpt_root: Path) -> WPTCheckout:
    """Reads the HEAD commit, folder tree and dirty state of a checkout."""
    root = wpt_root.resolve()
    lines = _git_text(root, "rev-parse", "HEAD", "--show-toplevel") or ""
    head, _, top = lines.partition("\n")
    if not head or not top:
        raise WebFeaturesManifestError(
            f"{root} is not a git checkout (or git is unavailable). wpt-gen "
            "needs a git checkout of WPT to resolve its web-features manifest."
        )

    status = _git(
        root,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--",
        ".",
    )
    if status.returncode != 0:
        stderr = status.stderr.decode("utf-8", errors="replace").strip()
        raise WebFeaturesManifestError(
            f"`git status` failed in {root}: {stderr}"
        )
    dirty = bool(status.stdout.strip(b"\0"))

    return WPTCheckout(
        root=str(root),
        head=head,
        dirty=dirty,
        dirty_fingerprint=(
            _dirty_fingerprint(root, Path(top), status.stdout)
            if dirty
            else None
        ),
        tree=_git_text(root, "rev-parse", "HEAD:./"),
    )


_DATA_CACHE: dict[tuple[str, int], dict[str, list[str]]] = {}


def _validate_manifest(raw: Any, source: str) -> dict[str, list[str]]:
    """Validates a parsed manifest and returns its feature -> URLs map."""
    if not isinstance(raw, dict):
        raise WebFeaturesManifestError(
            f"Web-features manifest from {source} is not a JSON object."
        )
    version = raw.get("version")
    if version != MANIFEST_VERSION:
        raise WebFeaturesManifestError(
            f"Web-features manifest from {source} has version {version!r}; "
            f"wpt-gen understands version {MANIFEST_VERSION}. WPT may have "
            "changed the manifest format."
        )
    data = raw.get("data")
    if not isinstance(data, dict) or not all(
        isinstance(urls, list) for urls in data.values()
    ):
        raise WebFeaturesManifestError(
            f"Web-features manifest from {source} has no valid 'data' map."
        )
    return data


def load_manifest_data(path: str | Path) -> dict[str, list[str]]:
    """Loads a manifest's feature -> URLs map, memoised by path and mtime."""
    manifest_path = Path(path)
    try:
        mtime = manifest_path.stat().st_mtime_ns
    except OSError as e:
        raise WebFeaturesManifestError(
            f"Web-features manifest not found at {manifest_path}: {e}"
        ) from e

    key = (str(manifest_path), mtime)
    if key not in _DATA_CACHE:
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise WebFeaturesManifestError(
                f"Could not read web-features manifest {manifest_path}: {e}"
            ) from e
        _DATA_CACHE.clear()
        _DATA_CACHE[key] = _validate_manifest(raw, str(manifest_path))
    return _DATA_CACHE[key]


def _tail(text: str, lines: int = ERROR_OUTPUT_LINES) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def _build_manifest(
    wpt_root: Path,
    dest: Path,
    tools_root: str | Path | None = None,
    python: list[str] | None = None,
) -> None:
    """Builds the manifest with `./wpt web-features-manifest`.

    With WPT's tools in another folder, `tools_root`, it calls their manifest
    code instead. Either is run with `python` (default: wpt-gen's own Python)
    where it can't run by itself: always for `tools_root`, and on Windows for
    `./wpt`.
    """
    dest = dest.resolve()
    tools = Path(tools_root).resolve() if tools_root else wpt_root
    if tools == wpt_root:
        name = "`./wpt web-features-manifest`"
        wpt_script = wpt_root / "wpt"
        if not wpt_script.is_file():
            raise WebFeaturesManifestError(
                f"No `wpt` script found in {wpt_root}; is this a WPT "
                "checkout? If WPT's tools are in another folder, set "
                "wpt_tools_path."
            )
        # Windows can't run the extensionless script itself.
        wpt = (
            [*(python or [sys.executable]), "wpt"]
            if sys.platform == "win32"
            else ["./wpt"]
        )
        cmd = [*wpt, "web-features-manifest", "-p", str(dest)]
    else:
        name = f"WPT's web-features manifest code in {tools}"
        cmd = [
            *(python or [sys.executable]),
            "-c",
            _BUILD_SCRIPT,
            str(tools),
            str(wpt_root),
            str(dest),
        ]
    try:
        result = subprocess.run(
            cmd,
            cwd=str(wpt_root),
            capture_output=True,
            text=True,
            timeout=BUILD_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise WebFeaturesManifestError(
            f"{name} timed out after {BUILD_TIMEOUT_SECONDS}s in {wpt_root}."
        ) from e
    except OSError as e:
        raise WebFeaturesManifestError(
            f"Could not run {name} in {wpt_root}: {e}"
        ) from e

    if result.returncode != 0:
        output = _tail(f"{result.stdout}\n{result.stderr}")
        raise WebFeaturesManifestError(
            f"{name} failed with exit code {result.returncode} in "
            f"{wpt_root}:\n{output}"
        )
    if not dest.is_file():
        raise WebFeaturesManifestError(
            f"{name} exited successfully but wrote no manifest to {dest}."
        )
    try:
        raw = json.loads(dest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise WebFeaturesManifestError(
            f"{name} wrote an unreadable manifest: {e}"
        ) from e
    _validate_manifest(raw, name)


def _prune(cache_dir: Path, keep: Path) -> None:
    """Deletes all but the most recently used cached manifests."""
    used: list[tuple[float, Path]] = []
    for p in cache_dir.glob("*.json"):
        if p.name.endswith(".meta.json"):
            continue
        try:
            used.append((p.stat().st_mtime, p))
        except OSError:
            continue  # Pruned by another run.
    manifests = [p for _, p in sorted(used, reverse=True)]
    for stale in manifests[KEEP_CACHED_MANIFESTS:]:
        if stale == keep:
            continue
        stale.unlink(missing_ok=True)
        stale.with_suffix(".meta.json").unlink(missing_ok=True)


def _load_cached(
    manifest_path: Path, meta_path: Path
) -> ResolvedManifest | None:
    """Returns the cached manifest, or None if missing or invalid."""
    if not (manifest_path.is_file() and meta_path.is_file()):
        return None
    try:
        meta = ResolvedManifest.from_dict(
            json.loads(meta_path.read_text(encoding="utf-8"))
        )
        load_manifest_data(manifest_path)
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as e:
        logger.warning(f"Ignoring unreadable cached manifest {meta_path}: {e}")
        return None
    except WebFeaturesManifestError as e:
        logger.warning(f"Ignoring invalid cached manifest: {e}")
        return None
    return meta


def resolve_manifest(
    wpt_root: str | Path,
    cache_dir: str | Path,
    *,
    rebuild: bool = False,
    notify: Callable[[str], None] | None = None,
    tools_root: str | Path | None = None,
    python: list[str] | None = None,
) -> ResolvedManifest:
    """Returns the web-features manifest for the checkout's current state.

    Uses the cache if possible, otherwise builds one with WPT's tools:
    `./wpt web-features-manifest`, or the tools in `tools_root`.

    Args:
        wpt_root: The WPT checkout.
        cache_dir: wpt-gen's cache directory.
        rebuild: Ignore any cached manifest.
        notify: Receives progress messages before slow steps.
        tools_root: The folder holding WPT's `tools/`, if not `wpt_root`.
        python: The Python that runs them, if not wpt-gen's own.

    Raises:
        WebFeaturesManifestError: If no manifest can be obtained.
    """
    root = Path(wpt_root).resolve()
    checkout = inspect_checkout(root)
    key = checkout.cache_key
    tools = Path(tools_root).resolve() if tools_root else root
    if tools != root:
        # Tools outside the folder build the manifest, so their tree is part
        # of the key too.
        # Tools outside git are keyed by their path; after updating them,
        # use --rebuild-manifest.
        tools_tree = _git_text(tools, "rev-parse", "HEAD:./") or (
            hashlib.sha256(str(tools).encode()).hexdigest()
        )
        key = f"{key}-tools-{tools_tree[:16]}"

    manifest_dir = Path(cache_dir) / CACHE_SUBDIR
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = manifest_dir / f"{key}.json"
    meta_path = manifest_dir / f"{key}.meta.json"

    if not rebuild:
        cached = _load_cached(manifest_path, meta_path)
        if cached is not None:
            # Marks it as used, so it's pruned last.
            os.utime(manifest_path)
            # Several commits can share a tree, so report the current one.
            return replace(cached, path=str(manifest_path), checkout=checkout)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{key}.", suffix=".tmp", dir=manifest_dir
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if notify:
            notify("Building WPT's web-features manifest (about a minute)...")
        _build_manifest(root, tmp_path, tools_root, python)
        os.replace(tmp_path, manifest_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    resolved = ResolvedManifest(
        path=str(manifest_path),
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        checkout=checkout,
    )
    meta_tmp = meta_path.with_suffix(f".{os.getpid()}.tmp")
    meta_tmp.write_text(
        json.dumps(resolved.to_dict(), indent=2), encoding="utf-8"
    )
    os.replace(meta_tmp, meta_path)

    _prune(manifest_dir, keep=manifest_path)
    return resolved


def _url_source_candidates(url: str) -> list[str]:
    """Repo-relative source paths a test URL may come from, by name alone.

    The URL's own path comes first.
    """
    rel = url.split("#", 1)[0].split("?", 1)[0].lstrip("/")
    if not rel:
        return []
    candidates = [rel]
    directory, _, filename = rel.rpartition("/")
    prefix = f"{directory}/" if directory else ""
    if ".any." in filename:
        stem = filename[: filename.index(".any.") + len(".any.")]
        candidates.append(f"{prefix}{stem}js")
        # Some variants force HTTPS: `a.any.js` -> `a.https.any.<variant>`.
        if stem.endswith(".https.any."):
            plain = stem.removesuffix(".https.any.")
            candidates.append(f"{prefix}{plain}.any.js")
    for suffix in _JS_SOURCE_URL_SUFFIXES:
        if filename.endswith(suffix):
            candidates.append(prefix + filename.removesuffix(".html") + ".js")
    return candidates


def url_to_source_path(url: str, wpt_root: Path) -> Path | None:
    """Maps a test URL (e.g. `/a/b.any.worker.html`) to its source file."""
    for rel in _url_source_candidates(url):
        path = wpt_root / rel
        if path.is_file():
            return path
    return None


def feature_test_paths(
    manifest_path: str | Path, wpt_root: str | Path, feature_id: str
) -> tuple[list[str], list[str]]:
    """Returns a feature's source paths and any URLs with no source file."""
    root = Path(wpt_root).resolve()
    urls = load_manifest_data(manifest_path).get(feature_id, [])
    paths: set[str] = set()
    unmapped: list[str] = []
    for url in urls:
        source = url_to_source_path(url, root)
        if source is None:
            unmapped.append(url)
        else:
            paths.add(str(source))
    return sorted(paths), unmapped


def build_manifest_at(
    wpt_root: str | Path,
    dest: str | Path,
    tools_root: str | Path | None = None,
    python: list[str] | None = None,
) -> Path:
    """Builds the manifest for the checkout as it stands now, at `dest`.

    Not cached: used for the "after" manifest a run saves with its outputs,
    once generated tests and `WEB_FEATURES.yml` edits are in the tree.
    """
    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    _build_manifest(Path(wpt_root).resolve(), target, tools_root, python)
    return target


def features_for_paths(
    manifest_path: str | Path, rel_paths: list[str]
) -> dict[str, list[str]]:
    """The features a manifest maps each repo-relative source path to."""
    wanted = set(rel_paths)
    found: dict[str, list[str]] = {p: [] for p in rel_paths}
    for feature, urls in load_manifest_data(manifest_path).items():
        for url in urls:
            for path in set(_url_source_candidates(url)) & wanted:
                if feature not in found[path]:
                    found[path].append(feature)
    return found
