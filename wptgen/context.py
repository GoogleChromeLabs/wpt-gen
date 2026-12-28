# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Functions for assembly and management of web feature context."""

import http.client
import ipaddress
import json
import logging
import re
import socket
import urllib.error
import urllib.request
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import markdownify
import yaml
from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString, PreformattedString

from wptgen.models import DataSource, FeatureMetadata, WPTContext
from wptgen.utils import MAX_RETRIES, retry
from wptgen.web_features_manifest import feature_test_paths

__all__ = ["DataSource", "FeatureMetadata", "WPTContext"]

logger = logging.getLogger(__name__)

# Match <script src="...">
SCRIPT_DEPENDENCY_REGEX = re.compile(r'<script\s+[^>]*src=["\']([^"\']+)["\']')

# Match import/export ... from "..." or import "..."
IMPORT_DEPENDENCY_REGEX = re.compile(
    r'(?:import|export)\s+(?:[^"\']+\s+from\s+)?["\']([^"\']+)["\']'
)

# WPT infrastructure files that should not be aggregated as dependencies
IGNORED_DEPENDENCIES = {
    "/resources/testharness.js",
    "/resources/testharnessreport.js",
    "/resources/testdriver.js",
    "/resources/testdriver-vendor.js",
}

MAXIMUM_TEST_SUITE_SIZE = 50
MAXIMUM_FETCHED_DEPENDENCIES = 100

# RFC 6598: Shared Address Space for Carrier-Grade NAT and cloud infrastructure.
# https://datatracker.ietf.org/doc/html/rfc6598
CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

# RFC 1122 & RFC 6890: "This network" / unspecified address block (`0.0.0.0/8`).
# Prevents loopback bypasses where `0.x.y.z` routes to `127.0.0.1`
# on local sockets.
# https://datatracker.ietf.org/doc/html/rfc6890
ZERO_NETWORK = ipaddress.ip_network("0.0.0.0/8")

MDN_MAPPINGS_URL = (
    "https://raw.githubusercontent.com/web-platform-dx/"
    "web-features-mappings/main/mappings/mdn-docs.json"
)

_WEB_FEATURES_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _validate_web_features_ref(ref: str) -> str:
    """Validates a web-features git ref used in a raw.githubusercontent URL."""
    if not isinstance(ref, str) or not ref or ref.strip() != ref:
        raise ValueError(
            "web-features ref must be a non-empty string without surrounding "
            "whitespace"
        )
    if (
        not _WEB_FEATURES_REF_RE.fullmatch(ref)
        or ".." in ref
        or "//" in ref
        or ref.endswith("/")
        or ref.endswith(".")
    ):
        raise ValueError(f"Invalid web-features ref: {ref!r}")
    return ref


def fetch_feature_yaml(
    feature_id: str, draft: bool = False, ref: str = "main"
) -> dict[str, Any] | None:
    """
    Fetches the YAML definition for a given web feature ID from the
    web-platform-dx/web-features repository.

    Returns the parsed YAML dictionary, or None if the feature ID is not found.
    """
    ref = _validate_web_features_ref(ref)
    if draft:
        url = (
            "https://raw.githubusercontent.com/web-platform-dx/web-features/"
            f"{ref}/features/draft/spec/{feature_id}.yml"
        )
    else:
        url = (
            "https://raw.githubusercontent.com/web-platform-dx/web-features/"
            f"{ref}/features/{feature_id}.yml"
        )

    try:
        # Use standard library to avoid bloating dependencies
        # Set User-Agent to bypass generic bot filters and identify our crawler
        req = urllib.request.Request(url)
        with _ssrf_safe_opener.open(req, timeout=10) as response:
            yaml_content = response.read().decode("utf-8")

            # Use safe_load to securely parse the YAML string into a Python dict
            data = yaml.safe_load(yaml_content)
            if data is None or isinstance(data, dict):
                return data
            return None

    except urllib.error.HTTPError as e:
        if e.code == 404:
            # Feature ID doesn't exist in the repository
            return None
        # If it's a 500 error or rate limit, we want it to crash loudly so we
        # know.
        raise e


def fetch_chromestatus_metadata(feature_id: str) -> FeatureMetadata | None:
    """
    Fetches the metadata for a given feature ID from the ChromeStatus
    Features API.

    Returns a FeatureMetadata object, or None if the feature ID is not found.
    """
    url = f"https://chromestatus.com/api/v0/features/{feature_id}"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "WPT-Gen/1.0"})
        with _ssrf_safe_opener.open(req, timeout=10) as response:
            content = response.read().decode("utf-8")
            # ChromeStatus API often prefixes JSON with a vulnerability
            # protection string.
            if content.startswith(")]}'\n"):
                content = content[5:]
            elif content.startswith(")]}'"):
                content = content[4:]

            data = json.loads(content)

            # Map ChromeStatus fields to FeatureMetadata
            # ChromeStatus API returns a single object for this endpoint.
            feature = data[0] if isinstance(data, list) else data

            name = feature.get("name", "Unknown Feature")
            description = feature.get("summary", "")
            explainer_links = feature.get("explainer_links", [])
            wpt_descr = feature.get("wpt_descr", "")

            # ChromeStatus usually has spec_link
            specs = []
            spec_link = feature.get("spec_link")
            if spec_link:
                specs.append(spec_link)

            return FeatureMetadata(
                name=name,
                description=description,
                specs=specs,
                source=DataSource.CHROMESTATUS,
                explainer_links=explainer_links,
                wpt_descr=wpt_descr,
            )

    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        logger.warning(f"ChromeStatus API error for {feature_id}: {e}")
        return None
    except (
        urllib.error.URLError,
        json.JSONDecodeError,
        KeyError,
        IndexError,
    ) as e:
        logger.warning(f"ChromeStatus metadata error for {feature_id}: {e}")
        return None


def fetch_mdn_urls(feature_id: str) -> list[str]:
    """
    Fetches the MDN mapping for a given web feature ID from the
    web-platform-dx/web-features-mappings repository.

    Returns a list of MDN documentation URLs, or an empty list if not found.
    """

    try:
        # Set User-Agent to bypass generic bot filters and identify our crawler
        req = urllib.request.Request(MDN_MAPPINGS_URL)
        with _ssrf_safe_opener.open(req, timeout=10) as response:
            json_content = response.read().decode("utf-8")
            data = json.loads(json_content)

            feature_mappings = data.get(feature_id, [])
            return [item["url"] for item in feature_mappings if "url" in item]

    except (urllib.error.HTTPError, json.JSONDecodeError, KeyError) as e:
        logger.warning(f"Could not fetch or parse MDN mapping: {e}")
        return []


def extract_feature_metadata(feature_data: dict[str, Any]) -> FeatureMetadata:
    """Extracts high-level metadata (name and description) from feature data.

    Returns:
      Dict containing important feature metadata.
    """
    spec_info = feature_data.get("spec")
    specs = []
    if isinstance(spec_info, list):
        specs = spec_info
    elif isinstance(spec_info, str):
        specs.append(spec_info)

    compat_features = feature_data.get("compat_features")
    return FeatureMetadata(
        name=str(feature_data.get("name", "Unknown Feature")),
        description=str(feature_data.get("description", "")),
        specs=specs,
        compat_features=(
            [str(key) for key in compat_features]
            if isinstance(compat_features, list)
            else []
        ),
    )


def validate_ip_against_ssrf(ip: str) -> None:
    """Validates that an IP address is not a restricted internal address."""
    ip_obj = ipaddress.ip_address(ip)
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or ip == "0.0.0.0"
    ):
        raise ValueError(f"URL resolves to a restricted IP address: {ip}")
    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in CGNAT_NETWORK or ip_obj in ZERO_NETWORK:
            raise ValueError(f"URL resolves to a restricted IP address: {ip}")


class SafeHTTPConnection(http.client.HTTPConnection):
    """A version of HTTPConnection that validates IPs before connecting."""

    def connect(self) -> None:
        err = None
        for res in socket.getaddrinfo(
            self.host, self.port, 0, socket.SOCK_STREAM
        ):
            af, socktype, proto, _, sa = res
            ip = str(sa[0])
            validate_ip_against_ssrf(ip)
            try:
                self.sock = socket.socket(af, socktype, proto)
                if hasattr(self, "timeout") and self.timeout is not getattr(
                    socket, "_GLOBAL_DEFAULT_TIMEOUT", object()
                ):
                    self.sock.settimeout(self.timeout)
                self.sock.connect(sa)
                if getattr(self, "_tunnel_host", None):
                    self._tunnel()  # type: ignore[attr-defined]
                return
            except OSError as e:
                err = e
                if self.sock:
                    self.sock.close()
        if err is not None:
            raise err
        else:
            raise OSError(f"getaddrinfo returns an empty list for {self.host}")


class SafeHTTPSConnection(http.client.HTTPSConnection):
    """A version of HTTPSConnection that validates IPs before connecting."""

    def connect(self) -> None:
        err = None
        for res in socket.getaddrinfo(
            self.host, self.port, 0, socket.SOCK_STREAM
        ):
            af, socktype, proto, _, sa = res
            ip = str(sa[0])
            validate_ip_against_ssrf(ip)
            try:
                self.sock = socket.socket(af, socktype, proto)
                if hasattr(self, "timeout") and self.timeout is not getattr(
                    socket, "_GLOBAL_DEFAULT_TIMEOUT", object()
                ):
                    self.sock.settimeout(self.timeout)
                self.sock.connect(sa)
                if getattr(self, "_tunnel_host", None):
                    self._tunnel()  # type: ignore[attr-defined]
                tunnel_host = getattr(self, "_tunnel_host", None)
                server_hostname = tunnel_host if tunnel_host else self.host
                ctx = self._context  # type: ignore[attr-defined]
                self.sock = ctx.wrap_socket(
                    self.sock, server_hostname=server_hostname
                )
                return
            except OSError as e:
                err = e
                if self.sock:
                    self.sock.close()
        if err is not None:
            raise err
        else:
            raise OSError(f"getaddrinfo returns an empty list for {self.host}")


class SafeHTTPHandler(urllib.request.HTTPHandler):
    """HTTP handler that uses SafeHTTPConnection."""

    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(SafeHTTPConnection, req)


class SafeHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPS handler that uses SafeHTTPSConnection."""

    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(
            SafeHTTPSConnection, req, context=getattr(self, "_context", None)
        )


class SafeHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that prevents redirects to non-HTTP(S) schemes."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not newurl.lower().startswith(("http://", "https://")):
            raise ValueError(f"Redirection to non-HTTP URL forbidden: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class BlockedFileHandler(urllib.request.FileHandler):
    """Handler that explicitly blocks the file:// scheme."""

    def file_open(self, req: urllib.request.Request) -> Any:
        raise ValueError(
            f"file:// scheme is blocked for SSRF protection: {req.full_url}"
        )


class BlockedFTPHandler(urllib.request.FTPHandler):
    """Handler that explicitly blocks the ftp:// scheme."""

    def ftp_open(self, req: urllib.request.Request) -> Any:
        raise ValueError(
            f"ftp:// scheme is blocked for SSRF protection: {req.full_url}"
        )


class BlockedDataHandler(urllib.request.DataHandler):
    """Handler that explicitly blocks the data: scheme."""

    def data_open(self, req: urllib.request.Request) -> Any:
        raise ValueError(
            f"data: scheme is blocked for SSRF protection: {req.full_url}"
        )


_ssrf_safe_opener = urllib.request.build_opener(
    SafeHTTPHandler,
    SafeHTTPSHandler,
    SafeHTTPRedirectHandler,
    BlockedFileHandler,
    BlockedFTPHandler,
    BlockedDataHandler,
)


def validate_url_against_ssrf(url: str) -> None:
    """Validates an initial URL to prevent SSRF attacks.

    This provides a fast path failure before attempting a connection.
    (Further validation occurs at connection time to prevent TOCTOU and
    redirect bypass).
    """
    parsed = urlparse(url)
    hostname = parsed.hostname

    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Invalid URL scheme: {parsed.scheme}")

    if not hostname:
        raise ValueError("Invalid URL or missing hostname.")

    try:
        # Use getaddrinfo for IPv6 support
        addr_info = socket.getaddrinfo(hostname, None)
        for res in addr_info:
            validate_ip_against_ssrf(str(res[4][0]))
    except socket.gaierror as e:
        raise ValueError(f"Could not resolve hostname: {hostname}") from e


def fetch_raw_html(url: str) -> str | None:
    """Fetches the raw HTML at a URL with SSRF protection and retry.

    Shared low-level helper for callers that need the raw HTML (e.g. to
    slice by anchor before extraction). Returns None on fetch failure.
    Re-raises SSRF redirect violations.
    """
    logger.info(f"Fetching content from: {url}")
    validate_url_against_ssrf(url)

    @retry(
        (urllib.error.HTTPError, urllib.error.URLError),
        max_attempts=MAX_RETRIES,
    )
    def _fetch() -> str:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; WPT-Gen/1.0)"}
        req = urllib.request.Request(url, headers=headers)
        with _ssrf_safe_opener.open(req, timeout=10) as response:
            return str(response.read().decode("utf-8"))

    try:
        return _fetch()
    except ValueError as e:
        if "resolves to a restricted IP address" in str(e):
            raise
        logger.error(f"Failed to download HTML from {url}: {e}")
        return None
    except Exception as e:
        logger.error(f"Failed to download HTML from {url}: {e}")
        return None


def _separate_code_lines(soup: BeautifulSoup) -> None:
    """Ends each line of a line-numbered code block with a newline.

    Bikeshed wraps each line in a <span> and leaves the line breaks to CSS.
    """
    for line in soup.select("pre span.line-no + span.line"):
        line.append("\n")


@dataclass
class SpecSection:
    """Spec text as Markdown, with the positions of the spec's anchors."""

    markdown: str
    # (position, id) for each definition, heading and section id, in document
    # order. A position counts characters of squash_spec_text(markdown).
    anchors: list[tuple[int, str]] = field(default_factory=list)


_MARKDOWN_LINK_TARGET_RE = re.compile(r"\]\([^)]*\)")
_MARKDOWN_LIST_NUMBER_RE = re.compile(r"^\s*\d+\.\s", re.MULTILINE)
_NOT_ALPHANUMERIC_RE = re.compile(r"[^a-z0-9]+")

# Characters of spec text after an anchor that locate it in the Markdown.
_ANCHOR_KEY_LENGTH = 32


def squash_spec_text(text: str) -> str:
    """Lowercase letters and digits of spec Markdown, without link targets or
    list numbers, so text copied from it can be found again."""
    text = _MARKDOWN_LINK_TARGET_RE.sub("]", text)
    text = _MARKDOWN_LIST_NUMBER_RE.sub("", text)
    return _NOT_ALPHANUMERIC_RE.sub("", text.lower())


def _anchor_positions(element: Tag, markdown: str) -> list[tuple[int, str]]:
    """Finds where each anchor in `element` falls in its Markdown."""
    parts: list[str] = []
    marks: list[tuple[int, str]] = []
    length = 0
    anchor_tags = ("dfn", *_HEADING_TAGS, *_SECTIONING_TAGS)
    for node in [element, *element.descendants]:
        if isinstance(node, NavigableString) and not isinstance(
            node, PreformattedString
        ):
            part = _NOT_ALPHANUMERIC_RE.sub("", node.lower())
            parts.append(part)
            length += len(part)
        elif isinstance(node, Tag) and node.name in anchor_tags:
            anchor = node.get("id")
            if isinstance(anchor, str) and anchor:
                marks.append((length, anchor))
    html_text = "".join(parts)
    markdown_text = squash_spec_text(markdown)
    anchors: list[tuple[int, str]] = []
    position = 0
    for offset, anchor in marks:
        key = html_text[offset : offset + _ANCHOR_KEY_LENGTH]
        found = markdown_text.find(key, position) if key else -1
        if found >= 0:
            anchors.append((found, anchor))
            position = found
    return anchors


def _to_markdown(element: Tag) -> SpecSection:
    content = markdownify.markdownify(
        str(element),
        heading_style="ATX",
        strip=["img", "picture", "video", "audio", "iframe"],
    )
    markdown = str(content).strip()
    return SpecSection(markdown, _anchor_positions(element, markdown))


def fetch_and_extract_text(url: str) -> str | None:
    """
    Fetches the HTML content from a URL and extracts the core textual content,
    stripping away navigation, footers, and boilerplate.
    Returns the content formatted as Markdown.
    """
    section = fetch_page_section(url)
    return section.markdown if section else None


def fetch_page_section(url: str) -> SpecSection | None:
    """Like fetch_and_extract_text, with the positions of the page's anchors."""
    html = fetch_raw_html(url)
    if html is None:
        return None

    soup = BeautifulSoup(html, "lxml")
    _name_headings(soup)

    # Strip out boilerplate that isn't spec content
    for element in soup(
        ["nav", "script", "style", "footer", "head", "link", "meta", "noscript"]
    ):
        element.extract()
    _separate_code_lines(soup)

    # Find the main content area. Specs usually use <main>, <div class="main">,
    # or just body.
    main_content = (
        soup.find("main")
        or soup.find("div", class_="main")
        or soup.find("body")
    )

    if not main_content:
        logger.warning(f"Could not find main content block in {url}")
        return None

    # Pre-process <a> tags to preserve internal specification links (fragments)
    # but strip external URLs to conserve token limits.
    for a_tag in main_content.find_all("a"):
        href = a_tag.get("href")
        if not isinstance(href, str) or not href.startswith("#"):
            a_tag.unwrap()

    # Convert HTML tree to markdown, omitting external URLs to save tokens.
    section = _to_markdown(main_content)
    if not section.markdown:
        logger.warning(f"Could not extract meaningful text from {url}")
        return None

    return section


_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_SECTIONING_TAGS = ("section", "article")


def _name_headings(soup: Tag) -> None:
    """Gives each heading without an id the name of the <a name> in it.

    Older specs, such as CSS 2, mark sections with <a name> in the heading
    instead of an id.
    """
    for heading in soup.find_all(_HEADING_TAGS):
        if heading.get("id"):
            continue
        named = heading.find("a", attrs={"name": True})
        if isinstance(named, Tag):
            heading["id"] = named["name"]


def _wraps_only_a_heading(tag: Tag | None) -> bool:
    """Whether a tag holds a heading and at most its self-link, like the
    <div class="header-wrapper"> ReSpec puts around headings."""
    children = [c for c in tag.children if isinstance(c, Tag)] if tag else []
    return (
        bool(children)
        and children[0].name in _HEADING_TAGS
        and all(child.name == "a" for child in children[1:])
    )


def _find_section_root(target: Tag) -> Tag:
    """Resolves the target element to the root of its section for slicing.

    An anchor inside a section (such as a <dfn>) resolves to the enclosing
    <section>, or, in specs that don't wrap sections, to the nearest heading
    before it.
    """
    if target.name in _SECTIONING_TAGS or target.name in _HEADING_TAGS:
        return target
    for ancestor in [target, *target.parents]:
        if not isinstance(ancestor, Tag):
            continue
        if ancestor.name in ("main", "body"):
            break
        if ancestor.name in _SECTIONING_TAGS:
            return ancestor
        first_child = next(
            (c for c in ancestor.children if isinstance(c, Tag)), None
        )
        if (
            first_child is not None
            and first_child.name in _HEADING_TAGS
            and not _wraps_only_a_heading(ancestor)
        ):
            return ancestor
    heading = target.find_previous(_HEADING_TAGS)
    return heading if isinstance(heading, Tag) else target


def _slice_html_by_anchor(html: str, fragment: str) -> str | None:
    """Returns an HTML fragment containing just the section at `fragment`,
    or None if the anchor can't be found."""
    soup = BeautifulSoup(html, "lxml")
    _name_headings(soup)
    target = soup.find(id=fragment) or soup.find(id=unquote(fragment))
    if not isinstance(target, Tag):
        return None

    root = _find_section_root(target)

    if root.name in _SECTIONING_TAGS:
        return str(root)

    if root.name in _HEADING_TAGS:
        boundary_level = int(root.name[1])
        if root.parent and _wraps_only_a_heading(root.parent):
            root = root.parent
        collected = [str(root)]
        for sibling in root.next_siblings:
            if isinstance(sibling, Tag):
                heading = (
                    sibling.find(_HEADING_TAGS)
                    if _wraps_only_a_heading(sibling)
                    else sibling
                )
                if (
                    isinstance(heading, Tag)
                    and heading.name in _HEADING_TAGS
                    and int(heading.name[1]) <= boundary_level
                ):
                    break
            collected.append(str(sibling))
        return "".join(collected)

    return str(root)


def _section_to_markdown(section_html: str) -> SpecSection:
    """Converts a sliced HTML section to Markdown."""
    soup = BeautifulSoup(section_html, "lxml")
    for element in soup(
        ["nav", "script", "style", "footer", "head", "link", "meta", "noscript"]
    ):
        element.extract()
    _separate_code_lines(soup)
    for a_tag in soup.find_all("a"):
        href = a_tag.get("href")
        if not isinstance(href, str) or not href.startswith("#"):
            a_tag.unwrap()
    return _to_markdown(soup)


def fetch_and_slice_spec(spec_url: str, warn: Any = None) -> str | None:
    """Fetches a spec URL, slicing to the fragment section if one is given.

    Args:
        spec_url: The spec URL, optionally with a #fragment for section slicing.
        warn: Optional callable invoked with a message string when the
            fragment cannot be located and we fall back to the full
            document. Typically pass `ui.warning`.

    Returns:
        Markdown of the sliced section (or full document), or None if
        the fetch failed.
    """
    section = fetch_spec_section(spec_url, warn)
    return section.markdown if section else None


def fetch_spec_section(spec_url: str, warn: Any = None) -> SpecSection | None:
    """Like fetch_and_slice_spec, with the positions of the spec's anchors."""
    parsed = urlparse(spec_url)
    fragment = parsed.fragment
    if not fragment:
        return fetch_page_section(spec_url)

    base_url = spec_url.split("#", 1)[0]
    raw_html = fetch_raw_html(base_url)
    if not raw_html:
        return None

    section_html = _slice_html_by_anchor(raw_html, fragment)
    if section_html is None:
        if warn is not None:
            warn(
                f"Anchor #{fragment} not found in {base_url}; falling back "
                "to the full document."
            )
        return fetch_page_section(base_url)

    return _section_to_markdown(section_html)


def slug_for_spec_url(spec_url: str) -> str:
    """Stable, human-readable cache key for a spec URL."""
    parsed = urlparse(spec_url)
    slug_source = parsed.netloc + parsed.path
    if parsed.fragment:
        slug_source += "-" + parsed.fragment
    slug = re.sub(r"[^a-z0-9]+", "-", slug_source.lower()).strip("-")
    return f"spec-{slug}"


def extract_wpt_paths(wpt_descr: str) -> list[str]:
    """Extracts WPT paths from a ChromeStatus 'wpt_descr' string.

    Exclusively handles URLs from wpt.fyi.
    """
    if not wpt_descr:
        return []

    # Regex matching ChromeStatus framework extraction exactly
    url_pattern = r"(https?://wpt\.fyi/results[^\s?]+)"
    urls = re.findall(url_pattern, wpt_descr)

    extracted_paths: set[str] = set()

    # Process each found URL
    for url in urls:
        # Strip common punctuation that might be appended to URLs.
        clean_url = url.rstrip(".,;)]")
        try:
            parsed = urlparse(clean_url)
            if parsed.netloc == "wpt.fyi":
                # Logic mirroring ChromeStatus: extract path after '/results/'
                path_prefix = "/results/"
                if parsed.path.startswith(path_prefix):
                    path = parsed.path[len(path_prefix) :].strip("/")
                    if path:
                        extracted_paths.add(path)
        except (ValueError, AttributeError):
            # If URL parsing fails for any reason, skip and continue
            continue

    return sorted(extracted_paths)


def normalize_wpt_path(path: str) -> str:
    """Normalizes .any. variants to their source .any.js file."""
    if ".any." in path:
        # Matches '.../test.any.worker.html' -> '.../test.any.js'
        idx = path.find(".any.") + 5  # index after ".any."
        return path[:idx] + "js"
    return path


def is_wpt_test_file(path: Path) -> bool:
    """Checks if the file name matches conditions for a WPT test file.

    Filters out non-test files like .yml, .md, .py, .ini, .headers, and hidden.
    """
    filename = path.name
    suffix = path.suffix.lower()

    # Skip directories (this helper is for file-level checks)
    if path.is_dir():
        return False

    # Filter based on extension
    if suffix in (".yml", ".yaml", ".md", ".py", ".ini", ".headers", ".txt"):
        return False

    # Filter out special WPT files
    if filename in ("MANIFEST", "META.yml", "WEB_FEATURES.yml"):
        return False

    # Filter out reference files
    if "-ref." in filename:
        return False

    # Filter out hidden files
    if filename.startswith("."):
        return False

    return True


def validate_wpt_paths(
    paths: list[str], wpt_root: str
) -> tuple[list[str], list[str]]:
    """Validates that WPT paths exist in the local repository.

    Returns a tuple of (valid_paths, invalid_paths).
    If a path is a directory, it expands to tests within it (top-level only).
    Handles fallback from .html to .js if the file does not exist.
    Enforces MAXIMUM_TEST_SUITE_SIZE.
    """
    root = Path(wpt_root).resolve()
    valid_paths: set[str] = set()
    invalid_paths: list[str] = []

    for p in paths:
        # Normalize and Resolve
        normalized_p = normalize_wpt_path(p.lstrip("/"))
        abs_p = (root / normalized_p).resolve()

        try:
            # Ensure the path is within the WPT root
            abs_p.relative_to(root)
        except ValueError:
            invalid_paths.append(p)
            continue

        # 1. Handle HTML-to-JS fallback for files
        if not abs_p.exists() and abs_p.suffix == ".html":
            js_p = abs_p.with_suffix(".js")
            if js_p.exists():
                abs_p = js_p

        if abs_p.exists():
            if abs_p.is_file():
                if is_wpt_test_file(abs_p):
                    valid_paths.add(str(abs_p))
                else:
                    # If it is a known non-test file, ignore it
                    pass
            elif abs_p.is_dir():
                # Directory Scanning (Top-level only, matching ChromeStatus)
                for test_file in abs_p.iterdir():
                    if is_wpt_test_file(test_file):
                        # Apply normalization to files found in directory
                        normalized_file = normalize_wpt_path(str(test_file))
                        valid_paths.add(normalized_file)
            else:
                invalid_paths.append(p)
        else:
            invalid_paths.append(p)

    # CRITICAL: Safety limit check
    if len(valid_paths) > MAXIMUM_TEST_SUITE_SIZE:
        raise ValueError(
            f"Too many tests found ({len(valid_paths)}). "
            f"Max allowed is {MAXIMUM_TEST_SUITE_SIZE}."
        )

    return sorted(valid_paths), invalid_paths


def find_feature_tests(
    target_directory: str, feature_id: str, manifest_path: str | Path
) -> list[str]:
    """Returns the test files mapped to a feature in WPT's manifest."""
    base_dir = Path(target_directory).resolve()
    if not base_dir.is_dir():
        raise ValueError(f"The directory provided does not exist: {base_dir}")

    paths, unmapped = feature_test_paths(manifest_path, base_dir, feature_id)
    if unmapped:
        shown = ", ".join(unmapped[:5])
        more = f" (and {len(unmapped) - 5} more)" if len(unmapped) > 5 else ""
        logger.warning(
            f"{len(unmapped)} test URL(s) mapped to '{feature_id}' in the "
            f"web-features manifest have no source file in {base_dir}: "
            f"{shown}{more}"
        )
    return paths


def extract_dependencies(content: str) -> list[str]:
    """Scans file content for references to other files."""
    # Strip HTML comments to avoid picking up commented-out dependencies
    clean_content = re.sub(r"<!--.*?-->", "", content, flags=re.DOTALL)

    dependencies = set()
    dependencies.update(re.findall(SCRIPT_DEPENDENCY_REGEX, clean_content))
    dependencies.update(re.findall(IMPORT_DEPENDENCY_REGEX, clean_content))

    # Filter out common WPT infrastructure files
    return [d for d in dependencies if d not in IGNORED_DEPENDENCIES]


def resolve_dependency_path(
    current_file_path: Path, dep_ref: str, wpt_root: Path
) -> Path | None:
    """Resolves a dependency ref to a concrete local repository path."""
    if dep_ref.startswith(("http", "//", "https")):
        return None

    current_dir = current_file_path.parent

    if dep_ref.startswith("/"):
        # Absolute path relative to repo root
        resolved = wpt_root / dep_ref.lstrip("/")
    else:
        # Relative path
        resolved = (current_dir / dep_ref).resolve()

    try:
        # Ensure it's still inside the WPT root
        resolved.relative_to(wpt_root)
        if resolved.is_file():
            return resolved
    except (ValueError, OSError):
        pass
    return None


async def fetch_remote_wpt_context(wpt_urls: list[str]) -> WPTContext:
    """Fetches WPT test file contents remotely from GitHub over HTTP.

    Intended for library mode when a local WPT checkout is not available.
    Enforces MAXIMUM_TEST_SUITE_SIZE.
    """
    test_contents: dict[str, str] = {}
    if not wpt_urls:
        return WPTContext(test_contents=test_contents)

    unique_urls = sorted(set(wpt_urls))
    if len(unique_urls) > MAXIMUM_TEST_SUITE_SIZE:
        raise ValueError(
            f"Too many tests found ({len(unique_urls)}). "
            f"Max allowed is {MAXIMUM_TEST_SUITE_SIZE}."
        )

    base_github_url = (
        "https://raw.githubusercontent.com/web-platform-tests/wpt/master/"
    )

    def _fetch_single(rel_path: str) -> tuple[str, str | None]:
        clean_path = normalize_wpt_path(rel_path.lstrip("/"))
        url = base_github_url + clean_path

        @retry(
            (urllib.error.HTTPError, urllib.error.URLError),
            max_attempts=MAX_RETRIES,
        )
        def _try_url(target_url: str) -> str:
            validate_url_against_ssrf(target_url)
            headers = {"User-Agent": "Mozilla/5.0 (compatible; WPT-Gen/1.0)"}
            req = urllib.request.Request(target_url, headers=headers)
            with _ssrf_safe_opener.open(req, timeout=10) as response:
                return str(response.read().decode("utf-8"))

        content = None
        try:
            content = _try_url(url)
        except (urllib.error.HTTPError, urllib.error.URLError) as e:
            logger.warning(f"Failed to fetch remote WPT file ({url}): {e}")

        if content is None and clean_path.endswith(".html"):
            js_path = clean_path[:-5] + ".js"
            js_url = base_github_url + js_path
            try:
                content = _try_url(js_url)
                if content is not None:
                    clean_path = js_path
            except (urllib.error.HTTPError, urllib.error.URLError) as e:
                logger.warning(
                    f"Failed to fetch remote WPT file ({js_url}): {e}"
                )

        return "/" + clean_path, content

    tasks = [asyncio.to_thread(_fetch_single, u) for u in unique_urls]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for res in results:
        if isinstance(res, tuple):
            path, content = res
            if content is not None:
                test_contents[path] = content

    logger.info(f"Successfully fetched {len(test_contents)} WPT files.")
    return WPTContext(test_contents=test_contents)


def gather_local_test_context(
    test_paths: list[str], wpt_root: str
) -> WPTContext:
    """Recursively gathers test files and dependencies from the local disk.

    Enforces MAXIMUM_FETCHED_DEPENDENCIES.
    """
    root = Path(wpt_root).resolve()
    test_contents: dict[str, str] = {}
    dependency_contents: dict[str, str] = {}
    test_to_deps: dict[str, set[str]] = {}

    dependency_graph: dict[str, set[str]] = {}
    visited: set[str] = set()

    # Initialize queue with (absolute_path, is_test)
    queue: list[tuple[str, bool]] = []
    for p in test_paths:
        abs_p = str(Path(p).resolve())
        queue.append((abs_p, True))
        visited.add(abs_p)

    initial_test_count = len(visited)
    idx = 0
    while idx < len(queue):
        curr_p_str, is_test = queue[idx]
        idx += 1

        curr_p = Path(curr_p_str)

        # Exclude reference files from context assembly
        if is_test and "-ref." in curr_p.name:
            continue

        try:
            content = curr_p.read_text(encoding="utf-8")
            if is_test:
                test_contents[curr_p_str] = content
            else:
                dependency_contents[curr_p_str] = content

            if len(dependency_contents) < MAXIMUM_FETCHED_DEPENDENCIES:
                deps = extract_dependencies(content)
                for dep_ref in deps:
                    resolved = resolve_dependency_path(curr_p, dep_ref, root)
                    if resolved:
                        resolved_str = str(resolved)

                        if curr_p_str not in dependency_graph:
                            dependency_graph[curr_p_str] = set()
                        dependency_graph[curr_p_str].add(resolved_str)

                        if resolved_str not in visited:
                            limit = (
                                initial_test_count
                                + MAXIMUM_FETCHED_DEPENDENCIES
                            )
                            if len(visited) < limit:
                                visited.add(resolved_str)
                                queue.append((resolved_str, False))
        except Exception as e:
            logger.warning(f"Error reading dependency {curr_p_str}: {e}")

    # Build the reachability map
    for test_p_str in test_contents:
        relevant_deps = set()
        stack = [test_p_str]
        seen_in_traversal = {test_p_str}

        while stack:
            curr = stack.pop()
            if curr != test_p_str:
                relevant_deps.add(curr)

            if curr in dependency_graph:
                for child in dependency_graph[curr]:
                    if child not in seen_in_traversal:
                        seen_in_traversal.add(child)
                        stack.append(child)

        test_to_deps[test_p_str] = relevant_deps

    return WPTContext(
        test_contents=test_contents,
        dependency_contents=dependency_contents,
        test_to_deps=test_to_deps,
    )
