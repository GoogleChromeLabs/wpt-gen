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
"""Pre-run checks for the gap benchmark's pinned inputs."""

from __future__ import annotations

import functools
import hashlib
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import urldefrag, urlsplit

import yaml

from benchmark.gap_manifest import GapEntry, GapManifest
from benchmark.gap_scoring import GapHarnessError
from wptgen.utils import retry

FETCH_TIMEOUT_SECONDS = 30
GIT_TIMEOUT_SECONDS = 30
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_WHATWG_SNAPSHOT_RE = re.compile(r"/commit-snapshots/[0-9a-f]{40}(?:/|$)")
_RAW_GITHUB_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# A W3C publication's dated URL, such as /TR/2026/CRD-css-display-3-20260605/.
_W3C_DATED_TR_RE = re.compile(r"^/TR/\d{4}/[A-Z]+-[A-Za-z0-9.-]+-\d{8}/")


class _TransientFetchError(GapHarnessError):
    """A fetch that may work when tried again."""


@retry(_TransientFetchError)
def _fetch_url(url: str) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; WPT-Gen/1.0)"},
    )
    try:
        with urllib.request.urlopen(
            request, timeout=FETCH_TIMEOUT_SECONDS
        ) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise GapHarnessError(f"HTTP {status} fetching {url}")
            return cast(bytes, response.read())
    except urllib.error.HTTPError as exc:
        transient = exc.code == 429 or exc.code >= 500
        error = _TransientFetchError if transient else GapHarnessError
        raise error(f"HTTP {exc.code} fetching {url}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise _TransientFetchError(f"could not fetch {url}: {exc}") from exc


def _is_pinned_spec_url(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        return False

    hostname = parsed.hostname or ""
    if (
        hostname == "spec.whatwg.org" or hostname.endswith(".spec.whatwg.org")
    ) and _WHATWG_SNAPSHOT_RE.search(parsed.path):
        return True

    if hostname == "www.w3.org" and _W3C_DATED_TR_RE.match(parsed.path):
        return True

    if hostname == "raw.githubusercontent.com":
        parts = [part for part in parsed.path.split("/") if part]
        return len(parts) >= 4 and bool(_RAW_GITHUB_SHA_RE.fullmatch(parts[2]))

    return False


def check_spec_urls(
    entry: GapEntry, fetch: Callable[[str], bytes] | None = None
) -> None:
    """Verify that each selected spec URL is pinned and hashes correctly."""
    fetch_bytes = fetch or _fetch_url
    for spec_url in entry.spec_urls:
        if not _is_pinned_spec_url(spec_url.url):
            raise GapHarnessError(
                f"{entry.id}: unpinned spec URL: {spec_url.url}"
            )
        if not _SHA256_RE.fullmatch(spec_url.sha256):
            raise GapHarnessError(
                f"{entry.id}: invalid spec sha256 for {spec_url.url}: "
                f"{spec_url.sha256!r}"
            )

        url = urldefrag(spec_url.url).url
        try:
            page = fetch_bytes(url)
        except GapHarnessError as exc:
            raise GapHarnessError(f"{entry.id}: {exc}") from exc

        actual = hashlib.sha256(page).hexdigest()
        if actual.lower() != spec_url.sha256.lower():
            raise GapHarnessError(
                f"{entry.id}: spec hash mismatch for {url}: "
                f"expected {spec_url.sha256}, got {actual}"
            )


def check_web_features(
    entry: GapEntry,
    commit: str,
    fetch: Callable[[str], bytes] | None = None,
) -> None:
    """Verify that the feature exists in web-features at the pinned commit."""
    fetch_bytes = fetch or _fetch_url
    url = (
        "https://raw.githubusercontent.com/web-platform-dx/web-features/"
        f"{commit}/features/{entry.id}.yml"
    )
    try:
        payload = fetch_bytes(url)
    except GapHarnessError as exc:
        raise GapHarnessError(
            f"{entry.id}: web-features lookup failed at {commit}: {exc}"
        ) from exc

    try:
        data: Any = yaml.safe_load(payload.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise GapHarnessError(
            f"{entry.id}: invalid web-features YAML at {commit}: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise GapHarnessError(
            f"{entry.id}: invalid web-features YAML at {commit}"
        )


def _git_output(wpt_dir: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(wpt_dir), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env={**os.environ},
        )
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
    ) as exc:
        detail = ""
        if isinstance(exc, subprocess.CalledProcessError):
            detail = (exc.stderr or exc.stdout or "").strip()
        raise GapHarnessError(
            f"git {' '.join(args)} failed in {wpt_dir}: {detail or exc}"
        ) from exc
    return result.stdout


def check_wpt_checkout(wpt_dir: Path, pin: str) -> None:
    """Verify that the WPT checkout is at the pin and has no local changes."""
    head = _git_output(wpt_dir, "rev-parse", "HEAD").strip()
    if head != pin:
        raise GapHarnessError(
            f"WPT checkout HEAD is {head or '<empty>'}, expected {pin}"
        )

    dirty = _git_output(
        wpt_dir, "status", "--porcelain", "--untracked-files=all"
    ).strip()
    if dirty:
        raise GapHarnessError(f"WPT checkout has local changes:\n{dirty}")


def run_gap_preflight(
    manifest: GapManifest,
    entries: list[GapEntry],
    wpt_dir: Path,
    *,
    fetch: Callable[[str], bytes] | None = None,
) -> None:
    """Check all selected entries and the checkout before any run starts."""
    # Several entries' URLs are sections of one page.
    fetch = functools.cache(fetch or _fetch_url)
    check_wpt_checkout(wpt_dir, manifest.wpt_upstream_commit)
    for entry in entries:
        check_spec_urls(entry, fetch=fetch)
        check_web_features(entry, manifest.web_features_commit, fetch=fetch)
