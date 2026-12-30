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

"""Tests for gap benchmark preflight checks."""

import hashlib
import subprocess
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from benchmark import gap_preflight
from benchmark.gap_manifest import GapEntry, GapManifest, PinnedSpecUrl
from benchmark.gap_scoring import GapHarnessError

PIN = "ead4350d59e92c6b14484d910da87bc3096635b3"
WEB_FEATURES_PIN = "a006a32ce337e249433fe5bb04d39c71f4c3fbe5"
SNAPSHOT = (
    "https://html.spec.whatwg.org/commit-snapshots/"
    "546d834701d171e3b164da8463d62878deb1e954/"
)
SPEC_URL = f"{SNAPSHOT}#animation-frames"
SPEC_BYTES = b"<html>spec</html>"
SPEC_SHA = hashlib.sha256(SPEC_BYTES).hexdigest()


def _entry(url: str = SPEC_URL, sha256: str = SPEC_SHA) -> GapEntry:
    return GapEntry(
        id="example",
        catalog="example.yaml",
        spec_urls=[PinnedSpecUrl(url=url, sha256=sha256)],
    )


def _manifest(*entries: GapEntry) -> GapManifest:
    return GapManifest(
        wpt_upstream_commit=PIN,
        web_features_commit=WEB_FEATURES_PIN,
        canary="canary",
        entries=list(entries),
        feature_sets={
            "smoke": [],
            "dev": [entry.id for entry in entries],
        },
    )


def _completed(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=0, stdout=stdout, stderr=""
    )


def test_check_spec_urls_hashes_without_fragment() -> None:
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        return SPEC_BYTES

    gap_preflight.check_spec_urls(_entry(), fetch=fetch)

    assert fetched == [SPEC_URL.split("#", 1)[0]]


def test_check_spec_urls_accepts_raw_github_commit() -> None:
    url = (
        "https://raw.githubusercontent.com/WebAudio/web-audio-api/"
        f"{'a' * 40}/index.bs#AudioListener"
    )
    fetched: list[str] = []

    def fetch(candidate: str) -> bytes:
        fetched.append(candidate)
        return SPEC_BYTES

    gap_preflight.check_spec_urls(_entry(url=url), fetch=fetch)

    assert fetched == [url.split("#", 1)[0]]


def test_check_spec_urls_accepts_dated_w3c_publication() -> None:
    url = "https://www.w3.org/TR/2026/CRD-css-display-3-20260605/#inner-model"
    fetched: list[str] = []

    def fetch(candidate: str) -> bytes:
        fetched.append(candidate)
        return SPEC_BYTES

    gap_preflight.check_spec_urls(_entry(url=url), fetch=fetch)

    assert fetched == [url.split("#", 1)[0]]


def test_check_spec_urls_rejects_hash_mismatch() -> None:
    expected = "0" * 64

    with pytest.raises(
        GapHarnessError,
        match=("spec hash mismatch.*" f"expected {expected}, got {SPEC_SHA}"),
    ):
        gap_preflight.check_spec_urls(
            _entry(sha256=expected), fetch=lambda _: SPEC_BYTES
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://html.spec.whatwg.org/#animation-frames",
        "https://raw.githubusercontent.com/w3c/csswg-drafts/main/foo.bs",
        "https://drafts.csswg.org/css-display-3/#inner-model",
        "https://www.w3.org/TR/css-display-3/#inner-model",
        "<pinned Web Audio URL>#AudioListener",
    ],
)
def test_check_spec_urls_rejects_unpinned_urls(
    url: str, mocker: MockerFixture
) -> None:
    fetch = mocker.Mock(return_value=SPEC_BYTES)

    with pytest.raises(GapHarnessError, match="unpinned spec URL"):
        gap_preflight.check_spec_urls(_entry(url=url), fetch=fetch)

    fetch.assert_not_called()


@pytest.mark.parametrize("sha256", ["<sha256>", "0" * 63, "g" * 64])
def test_check_spec_urls_rejects_invalid_sha256(
    sha256: str, mocker: MockerFixture
) -> None:
    fetch = mocker.Mock(return_value=SPEC_BYTES)

    with pytest.raises(GapHarnessError, match="invalid spec sha256"):
        gap_preflight.check_spec_urls(_entry(sha256=sha256), fetch=fetch)

    fetch.assert_not_called()


def test_check_web_features_rejects_missing_feature() -> None:
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        raise GapHarnessError(f"HTTP 404 fetching {url}")

    with pytest.raises(GapHarnessError, match="web-features lookup failed"):
        gap_preflight.check_web_features(
            _entry(), WEB_FEATURES_PIN, fetch=fetch
        )

    assert fetched == [
        "https://raw.githubusercontent.com/web-platform-dx/web-features/"
        f"{WEB_FEATURES_PIN}/features/example.yml"
    ]


def test_check_web_features_rejects_invalid_yaml(mocker: MockerFixture) -> None:
    fetch = mocker.Mock(return_value=b"not: [valid")

    with pytest.raises(GapHarnessError, match="invalid web-features YAML"):
        gap_preflight.check_web_features(
            _entry(), WEB_FEATURES_PIN, fetch=fetch
        )


def test_check_wpt_checkout_rejects_wrong_head(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    run = mocker.patch.object(subprocess, "run")
    run.return_value = _completed("other\n")

    with pytest.raises(GapHarnessError, match="HEAD is other, expected"):
        gap_preflight.check_wpt_checkout(tmp_path, PIN)

    assert run.call_args.args[0] == [
        "git",
        "-C",
        str(tmp_path),
        "rev-parse",
        "HEAD",
    ]


def test_check_wpt_checkout_rejects_dirty_checkout(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    run = mocker.patch.object(subprocess, "run")
    run.side_effect = [_completed(f"{PIN}\n"), _completed("?? notes.txt\n")]

    with pytest.raises(GapHarnessError, match="local changes") as exc_info:
        gap_preflight.check_wpt_checkout(tmp_path, PIN)

    assert "notes.txt" in str(exc_info.value)

    assert run.call_args_list[1].args[0] == [
        "git",
        "-C",
        str(tmp_path),
        "status",
        "--porcelain",
        "--untracked-files=all",
    ]


def test_check_wpt_checkout_reports_git_errors(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    run = mocker.patch.object(subprocess, "run")
    run.side_effect = OSError("git missing")

    with pytest.raises(GapHarnessError, match="git rev-parse HEAD failed"):
        gap_preflight.check_wpt_checkout(tmp_path, PIN)


def test_run_gap_preflight_checks_checkout_and_each_entry(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    entry = _entry()
    manifest = _manifest(entry)
    checkout = mocker.patch.object(gap_preflight, "check_wpt_checkout")
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        if url.startswith(SNAPSHOT):
            return SPEC_BYTES
        return b"name: example\n"

    gap_preflight.run_gap_preflight(manifest, [entry], tmp_path, fetch=fetch)

    checkout.assert_called_once_with(tmp_path, PIN)
    assert fetched == [
        SPEC_URL.split("#", 1)[0],
        "https://raw.githubusercontent.com/web-platform-dx/web-features/"
        f"{WEB_FEATURES_PIN}/features/example.yml",
    ]


@pytest.mark.parametrize(("code", "attempts"), [(503, 3), (404, 1)])
def test_fetch_url_retries_server_errors_only(
    mocker: MockerFixture, code: int, attempts: int
) -> None:
    mocker.patch("time.sleep")
    urlopen = mocker.patch.object(
        urllib.request,
        "urlopen",
        side_effect=urllib.error.HTTPError(
            SNAPSHOT, code, "error", Message(), None
        ),
    )

    with pytest.raises(GapHarnessError, match=f"HTTP {code}"):
        gap_preflight._fetch_url(SNAPSHOT)

    assert urlopen.call_count == attempts
