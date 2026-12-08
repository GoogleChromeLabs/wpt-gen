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

"""Spec expansion: more spec sections for requirements extraction.

A web feature links one spec section, but its behavior is often defined in
others: elsewhere in the same spec, or in a spec that section links to, such
as CSS 2 for a CSS display type. The candidates are the sections of the specs
the feature's sections link to and of the specs its mapped tests link to with
`<link rel="help">`. One model call picks the sections that define the
feature's behavior, from their headings, and wpt-gen adds them to the spec
text extraction reads.
"""

import asyncio
import html
import re
from collections import Counter
from urllib.parse import urldefrag, urljoin
from xml.sax.saxutils import escape

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString
from jinja2 import Environment

from wptgen.config import Config
from wptgen.context import (
    _HEADING_TAGS,
    _name_headings,
    _slice_html_by_anchor,
    fetch_raw_html,
    fetch_spec_section,
)
from wptgen.llm import LLMClient
from wptgen.models import WorkflowContext
from wptgen.phases.related_tests import help_links
from wptgen.phases.utils import confirm_prompts, generate_safe
from wptgen.ui import UIProvider

PHASE = "spec_expansion"
# Linked specs whose headings the model reads, besides the feature's own.
MAX_LINKED_DOCUMENTS = 5
MAX_SECTIONS = 6
# Added spec text, so extraction stays near the size of a hand-picked set.
MAX_ADDED_CHARS = 30_000

# Headings of spec boilerplate rather than behavior.
_BOILERPLATE_RE = re.compile(
    r"^(abstract|sotd|status|contents|toc|index.*|references|normative|"
    r"informative|property-index|idl-index|issues-index|conformance.*|"
    r"w3c-.*|privacy.*|security.*|changes.*|acknowledg.*)$"
)
_SKIPPED_HOSTS = ("wpt.fyi", "wpt.live", "github.com")
_SECTION_RE = re.compile(r"(?s)<section>(.*?)</section>")


def document_links(base_url: str, section_html: str) -> list[str]:
    """The spec documents a section links to, without fragments."""
    soup = BeautifulSoup(section_html, "lxml")
    documents = []
    for a_tag in soup.find_all("a", href=True):
        url, fragment = urldefrag(urljoin(base_url, str(a_tag["href"])))
        if (
            url.startswith(("http://", "https://"))
            and not any(host in url for host in _SKIPPED_HOSTS)
            and not fragment.startswith("biblio-")
        ):
            documents.append(url)
    return documents


def section_headings(raw_html: str) -> list[tuple[str, str, int]]:
    """The (id, title, size) of each section heading in a spec, without
    boilerplate. The size is the characters of text up to the next heading at
    the same level or above."""
    soup = BeautifulSoup(raw_html, "lxml")
    _name_headings(soup)
    for element in soup(["head", "nav", "script", "style"]):
        element.extract()
    marks: list[tuple[int, int, Tag]] = []
    offset = 0
    for node in soup.descendants:
        if isinstance(node, NavigableString):
            offset += len(node.strip())
        elif isinstance(node, Tag) and node.name in _HEADING_TAGS:
            marks.append((offset, int(node.name[1]), node))
    headings = []
    for index, (start, level, heading) in enumerate(marks):
        anchor = heading.get("id")
        if (
            not 2 <= level <= 4
            or not isinstance(anchor, str)
            or _BOILERPLATE_RE.match(anchor)
        ):
            continue
        end = next(
            (mark for mark, other, _ in marks[index + 1 :] if other <= level),
            offset,
        )
        title = " ".join(heading.get_text(" ", strip=True).split())
        headings.append((anchor, title.removesuffix(" ¶").strip(), end - start))
    return headings


def containing_sections(raw_html: str, fragment: str) -> set[str]:
    """The ids of the sections that contain the one at `fragment`."""
    soup = BeautifulSoup(raw_html, "lxml")
    _name_headings(soup)
    target = soup.find(id=fragment)
    if not isinstance(target, Tag):
        return set()
    heading = (
        target
        if target.name in _HEADING_TAGS
        else target.find_previous(_HEADING_TAGS)
    )
    if not isinstance(heading, Tag):
        return set()
    level = int(heading.name[1])
    ids: set[str] = set()
    for previous in heading.find_all_previous(_HEADING_TAGS):
        if int(previous.name[1]) < level:
            level = int(previous.name[1])
            anchor = previous.get("id")
            if isinstance(anchor, str):
                ids.add(anchor)
    return ids


def parse_sections(response: str, candidates: list[str]) -> list[str]:
    """The candidate section URLs the model picked, in its order."""
    picked: list[str] = []
    for url in _SECTION_RE.findall(response):
        url = html.unescape(url).strip()
        if url in candidates and url not in picked:
            picked.append(url)
    return picked[:MAX_SECTIONS]


def _documents_xml(
    documents: list[tuple[str, list[tuple[str, str, int]]]],
    tested: Counter[str],
) -> str:
    """The candidate sections of each document, with their sizes and how
    many mapped tests link to them."""
    blocks = []
    for url, headings in documents:
        rows = [f'<document url="{escape(url)}">']
        for anchor, title, chars in headings:
            count = tested[f"{url}#{anchor}"]
            attribute = f' tests="{count}"' if count else ""
            rows.append(
                f'  <section id="{escape(anchor)}" chars="{chars}"{attribute}>'
                f"{escape(title)}</section>"
            )
        rows.append("</document>")
        blocks.append("\n".join(rows))
    return "\n".join(blocks)


async def run_spec_expansion(
    context: WorkflowContext,
    config: Config,
    llm: LLMClient,
    ui: UIProvider,
    jinja_env: Environment,
) -> list[str]:
    """Adds the spec sections that define the feature's behavior to the spec
    text extraction reads.

    Returns:
      The URLs of the sections added.
    """
    if not context.spec_contents:
        return []
    spec_urls = list(context.spec_contents)
    ui.print("\nLooking for more spec sections that define the feature...")

    # Documents the feature's sections link to, most linked first. The
    # sections read, and those containing them, aren't candidates.
    linked: Counter[str] = Counter()
    read: set[str] = set()
    for spec_url in spec_urls:
        base_url, fragment = urldefrag(spec_url)
        raw_html = await asyncio.to_thread(fetch_raw_html, base_url)
        if not raw_html or not fragment:
            continue
        read.add(spec_url)
        read.update(
            f"{base_url}#{anchor}"
            for anchor in containing_sections(raw_html, fragment)
        )
        section_html = _slice_html_by_anchor(raw_html, fragment)
        if section_html:
            linked.update(document_links(base_url, section_html))
    # Sections the mapped tests link to.
    tested: Counter[str] = Counter()
    if context.wpt_context:
        for text in context.wpt_context.test_contents.values():
            tested.update(link for link in help_links(text) if "#" in link)
    linked.update(urldefrag(link)[0] for link in tested)

    own = list(dict.fromkeys(urldefrag(url)[0] for url in spec_urls))
    others = [url for url, _ in linked.most_common() if url not in own]
    documents = []
    for url in [*own, *others[:MAX_LINKED_DOCUMENTS]]:
        raw_html = await asyncio.to_thread(fetch_raw_html, url)
        if raw_html:
            # Sections read, or too big to add, aren't candidates.
            headings = [
                (anchor, title, chars)
                for anchor, title, chars in section_headings(raw_html)
                if f"{url}#{anchor}" not in read and chars <= MAX_ADDED_CHARS
            ]
            documents.append((url, headings))
    candidates = [
        f"{url}#{anchor}"
        for url, headings in documents
        for anchor, _, _ in headings
    ]
    if not candidates:
        return []

    model = config.get_model_for_phase(PHASE)
    prompt = jinja_env.get_template("spec_expansion.jinja").render(
        feature_id=context.feature_id,
        feature_name=context.metadata.name if context.metadata else None,
        feature_description=(
            context.metadata.description if context.metadata else None
        ),
        spec_urls=spec_urls,
        documents_xml=_documents_xml(documents, tested),
    )
    system_prompt = jinja_env.get_template(
        "spec_expansion_system.jinja"
    ).render(max_sections=MAX_SECTIONS, max_chars=MAX_ADDED_CHARS)
    await confirm_prompts(
        [(prompt, "Spec Expansion")],
        "Spec Expansion",
        llm,
        ui,
        config,
        model=model,
    )
    picked = parse_sections(
        await generate_safe(
            prompt,
            "Spec Expansion",
            llm,
            ui,
            config,
            system_instruction=system_prompt,
            model=model,
        ),
        candidates,
    )

    added: list[str] = []
    added_chars = 0
    for url in picked:
        section = await asyncio.to_thread(fetch_spec_section, url, ui.warning)
        if section is None or not section.markdown:
            continue
        if added_chars + len(section.markdown) > MAX_ADDED_CHARS:
            ui.info(f"Skipped {url}: over the size limit for added sections.")
            continue
        added_chars += len(section.markdown)
        context.spec_contents[url] = section.markdown
        context.spec_anchors[url] = section.anchors
        added.append(url)
    for url in added:
        ui.info(f"Added spec section: {url}")
    if not added:
        ui.info("No more spec sections added.")
    return added
