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

"""Tests for adding spec sections that define the feature's behavior."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from jinja2 import Environment, FileSystemLoader
from pytest_mock import MockerFixture

from wptgen.config import TEMPLATE_DIR, Config
from wptgen.context import SpecSection
from wptgen.models import WorkflowContext, WPTContext
from wptgen.phases.spec_expansion import MAX_ADDED_CHARS, run_spec_expansion

OWN = "https://spec/display/"
CSS2 = "https://other/css2/"
PAGES = {
    OWN: (
        '<h2 id="model">2 Model</h2>'
        '<h3 id="inner">2.2 Inner</h3>'
        '<p>See <a href="https://other/css2/#propdef-float">float</a> and '
        '<a href="#biblio-css2">[CSS2]</a>.</p>'
        '<h3 id="legacy">2.6 Legacy</h3>'
        '<h2 id="index">Index</h2>'
    ),
    CSS2: (
        '<h3>8.3.1 <a name="margins">Collapsing margins</a></h3>'
        '<h3 id="floats">9.5 Floats</h3><p>Floats.</p>'
        f'<h3 id="huge">9.6 Huge</h3><p>{"x" * MAX_ADDED_CHARS}</p>'
    ),
}


@pytest.mark.asyncio
async def test_run_spec_expansion(
    mock_config: Config, mock_ui: MagicMock, mocker: MockerFixture
) -> None:
    """The model picks from the headings of the linked specs, with their
    sizes, without the feature's own section, the sections containing it,
    boilerplate or sections too big to add, and the picked sections are added
    up to the size limit."""
    mocker.patch(
        "wptgen.phases.spec_expansion.fetch_raw_html", side_effect=PAGES.get
    )
    mocker.patch(
        "wptgen.phases.spec_expansion.fetch_spec_section",
        side_effect=lambda url, _warn: SpecSection(
            "x" * MAX_ADDED_CHARS if url.endswith("#margins") else url,
            [(0, url.rsplit("#", 1)[1])],
        ),
    )
    mocker.patch(
        "wptgen.phases.spec_expansion.confirm_prompts", new_callable=AsyncMock
    )
    generate = mocker.patch(
        "wptgen.phases.spec_expansion.generate_safe",
        new_callable=AsyncMock,
        return_value=(
            f"<sections><section>{CSS2}#floats</section>"
            f"<section>{OWN}#model</section>"
            f"<section>{CSS2}#margins</section>"
            f"<section>{OWN}#legacy</section>"
            "<section>https://elsewhere/#x</section></sections>"
        ),
    )
    context = WorkflowContext(
        feature_id="feat",
        spec_contents={f"{OWN}#inner": "Inner"},
        wpt_context=WPTContext(
            test_contents={
                "a.html": f'<link rel="help" href="{CSS2}#floats">',
            }
        ),
    )

    added = await run_spec_expansion(
        context,
        mock_config,
        MagicMock(),
        mock_ui,
        Environment(loader=FileSystemLoader(TEMPLATE_DIR)),
    )

    assert added == [f"{CSS2}#floats", f"{OWN}#legacy"]
    assert context.spec_contents is not None
    assert list(context.spec_contents) == [f"{OWN}#inner", *added]
    assert context.spec_anchors[f"{OWN}#legacy"] == [(0, "legacy")]
    prompt = generate.call_args.args[0]
    assert '<section id="legacy" chars="10">2.6 Legacy</section>' in prompt
    assert (
        '<section id="margins" chars="23">8.3.1 Collapsing margins</section>'
    ) in prompt
    assert '<section id="floats" chars="17" tests="1">9.5 Floats</section>' in (
        prompt
    )
    for excluded in ('id="inner"', 'id="model"', 'id="index"', 'id="huge"'):
        assert excluded not in prompt
