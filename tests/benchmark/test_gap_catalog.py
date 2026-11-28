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

"""Tests for the gap benchmark's behavior catalogs."""

from pathlib import Path
from typing import Any

import pytest
import yaml

# scripts/ is on sys.path via tests/conftest.py.
from benchmark.gap_catalog import (
    Terms,
    load_catalog,
    validate_catalog_against_checkout,
)
from benchmark.manifest import ManifestError


def _valid_catalog_dict() -> dict[str, Any]:
    return {
        "feature": "foo",
        "canary": "guid",
        "wpt_upstream_commit": "abc",
        "spec_urls": ["https://example.com/#foo"],
        "anchor_groups": {"params": ["dom-foo-x", "dom-foo-y"]},
        "behaviors": [
            {
                "id": "bar-throws",
                "behavior": "bar() throws TypeError",
                "status": "gap",
                "anchors": ["dom-foo-bar"],
                "terms": {"all": ["TypeError"]},
            },
            {
                "id": "param-default",
                "behavior": "each param defaults to 0",
                "status": "covered",
                "tests": ["foo/params.html"],
                "anchors": ["params"],
                "terms": {"any": ["default"]},
            },
        ],
    }


def _write_catalog(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "foo.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_load_valid_catalog(tmp_path: Path) -> None:
    catalog = load_catalog(_write_catalog(tmp_path, _valid_catalog_dict()))
    assert catalog.feature == "foo"
    assert [b.behavior_id for b in catalog.behaviors] == [
        "bar-throws",
        "param-default",
    ]
    assert catalog.behaviors[0].terms.all_of == ["TypeError"]
    assert catalog.behaviors[1].anchors == ["dom-foo-x", "dom-foo-y"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"status": "missing"}, '"status" must be one of'),
        ({"behavior": ""}, 'needs a "behavior" sentence'),
        ({"tests": ["foo/bar.html"]}, '"tests" goes with'),
        ({"status": "covered"}, '"tests" goes with'),
        ({"anchors": []}, 'needs "anchors"'),
        ({"terms": {"none": ["x"]}}, 'needs "anchors"'),
        ({"terms": {"some": ["x"]}}, '"terms" takes only'),
        ({"match": "llm"}, '"match" can only be'),
        ({"match": "judge"}, "takes no anchors or terms"),
        ({"anchor": ["dom-foo-bar"]}, "unknown keys"),
        ({"id": "param-default"}, "duplicate behavior id"),
    ],
)
def test_invalid_behavior_rejected(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    data = _valid_catalog_dict()
    data["behaviors"][0].update(change)
    with pytest.raises(ManifestError, match=message):
        load_catalog(_write_catalog(tmp_path, data))


def test_catalog_feature_must_match_file_name(tmp_path: Path) -> None:
    data = _valid_catalog_dict()
    data["feature"] = "other"
    with pytest.raises(ManifestError, match="but the file is foo.yaml"):
        load_catalog(_write_catalog(tmp_path, data))


def test_judge_only_behavior(tmp_path: Path) -> None:
    data = _valid_catalog_dict()
    del data["behaviors"][0]["anchors"]
    del data["behaviors"][0]["terms"]
    data["behaviors"][0]["match"] = "judge"
    catalog = load_catalog(_write_catalog(tmp_path, data))
    assert catalog.behaviors[0].judge_only


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("bar() throws a typeerror for null", True),
        ("bar() throws a TypeError for undefined", True),
        ("bar() throws a TypeError", False),
        ("bar() returns null", False),
        ("bar() throws a TypeError for null in a worker", False),
    ],
)
def test_terms_fire(description: str, expected: bool) -> None:
    terms = Terms(
        all_of=["TypeError"], any_of=["null", "undefined"], none_of=["worker"]
    )
    assert terms.fire(description) is expected


def test_validate_catalog_against_checkout(tmp_path: Path) -> None:
    catalog = load_catalog(_write_catalog(tmp_path, _valid_catalog_dict()))
    wpt_dir = tmp_path / "wpt"
    assert validate_catalog_against_checkout(catalog, wpt_dir, "def") == [
        "foo: statuses were checked at abc, not the pin def",
        "param-default: test not found in checkout: foo/params.html",
    ]
    (wpt_dir / "foo").mkdir(parents=True)
    (wpt_dir / "foo" / "params.html").write_text("x", encoding="utf-8")
    assert validate_catalog_against_checkout(catalog, wpt_dir, "abc") == []
