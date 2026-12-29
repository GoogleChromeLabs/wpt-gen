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

"""General utility functions for the WPT-Gen project."""

from __future__ import annotations

import random
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, ParamSpec, TypeVar

if TYPE_CHECKING:
    from wptgen.config import Config
    from wptgen.models import WorkflowContext
    from wptgen.ui import UIProvider

T = TypeVar("T")
P = ParamSpec("P")

# Regular expressions for parsing and sanitization
SUGGESTION_BLOCK_RE = re.compile(
    r"<test_suggestion>.*?</test_suggestion>", re.DOTALL
)
FILENAME_SANITIZATION_RE = re.compile(r"[^a-z0-9_\-]")
MARKDOWN_CODE_BLOCK_RE = re.compile(
    r"^```html\s*|^```\s*|\s*```$", re.MULTILINE
)
MULTI_FILE_RE = re.compile(
    r"\[FILE_(\d+):\s*(.*?)\](.*?)\[/FILE_\1\]", re.DOTALL
)

# Entries of a directory listed in a prompt.
MAX_LISTING_ENTRIES = 200

# Maximum delay between retries in seconds
MAX_DELAY = 60.0

# Default maximum number of retry attempts for transient failures
MAX_RETRIES = 5


def clean_file_content(content: str) -> str:
    """Removes trailing whitespace and ensures exactly one trailing newline."""
    if not content:
        return "\n"
    content = re.sub(r"[ \t]+(\r?)$", r"\1", content, flags=re.MULTILINE)
    return content.rstrip("\r\n") + "\n"


def read_test_source(test_path: Path) -> str | None:
    """The test file's text (for citation resolution), or None if unreadable."""
    try:
        return test_path.read_text(encoding="utf-8")
    except OSError:
        return None


def _normalize_ws(text: str) -> str:
    """Collapses whitespace runs to one space and trims, for permissive
    matching of a snippet the model may have reflowed or re-indented."""
    return re.sub(r"\s+", " ", text).strip()


def locate_snippet(snippet: str, source: str) -> list[tuple[int, str]]:
    """Every (1-based line, exact source text) where ``snippet`` appears.

    Whitespace-normalized substring match on the snippet's first non-blank
    line. Returns the source's own text for each hit, so a caller can anchor a
    finding to real file content that it never has to transcribe. Empty when
    the snippet is not present.
    """
    snippet_lines = [ln for ln in snippet.splitlines() if ln.strip()]
    if not snippet_lines:
        return []
    needle = _normalize_ws(snippet_lines[0])
    if not needle:
        return []
    return [
        (i, src_line)
        for i, src_line in enumerate(source.splitlines(), start=1)
        if needle in _normalize_ws(src_line)
    ]


def extract_xml_tag(text: str, tag: str) -> str | None:
    """Extracts the content of an XML-like tag from a string."""
    match = re.search(f"<{tag}>(.*?)</{tag}>", text, re.DOTALL)
    return match.group(1).strip() if match else None


def parse_suggestions(raw_text: str) -> list[str]:
    """Extracts all test suggestion blocks from a raw LLM response."""
    return SUGGESTION_BLOCK_RE.findall(raw_text)


def parse_multi_file_response(
    raw_text: str, strip_tentative: bool = False
) -> list[tuple[str, str]]:
    """Extracts multiple files from a partitioned LLM response.

    Expected format:
    [FILE_1: .flags.html]
    content
    [/FILE_1]

    This function ensures the filename returned is a suffix (starting with a
    dot). If the LLM provides a full filename, it shaves off the start until
    the first dot.
    """
    files = []
    for match in MULTI_FILE_RE.finditer(raw_text):
        suffix = match.group(2).strip()

        if strip_tentative:
            suffix = suffix.replace(".tentative", "")

        # Shave off the start if it doesn't lead with a period
        if suffix and not suffix.startswith("."):
            dot_idx = suffix.find(".")
            if dot_idx != -1:
                suffix = suffix[dot_idx:]
            else:
                # Fallback if no dot found at all - prepend a dot
                suffix = "." + suffix

        content = match.group(3).strip()
        files.append((suffix, content))
    return files


def fix_reftest_link(test_content: str, ref_filename: str) -> str:
    """Verifies and updates the <link rel="match" href="..."> tag in a reftest.

    Args:
      test_content: The HTML content of the test file.
      ref_filename: The name of the reference file (e.g.,
        "counter-001-ref.html").

    Returns:
      The updated HTML content with the correct <link rel="match" href="...">
      tag.
    """
    # Pattern to match the <link rel="match" href="..."> tag.
    # Flexible with single/double quotes, whitespace, and self-closing tags.
    link_re = re.compile(
        r'<link\s+[^>]*rel=["\']match["\'][^>]*href=["\'](.*?)["\'][^>]*\/?>'
        r'|<link\s+[^>]*href=["\'](.*?)["\'][^>]*rel=["\']match["\'][^>]*\/?>',
        re.IGNORECASE | re.DOTALL,
    )

    new_link = f'<link rel="match" href="{ref_filename}">'

    if link_re.search(test_content):
        # Update existing link
        return link_re.sub(new_link, test_content)

    # If no link tag exists, add it to the <head> section.
    head_re = re.compile(r"(<head.*?>)", re.IGNORECASE)
    if head_re.search(test_content):
        return head_re.sub(r"\1\n" + new_link, test_content, count=1)

    # Fallback: find <html> tag
    html_re = re.compile(r"(<html.*?>)", re.IGNORECASE)
    if html_re.search(test_content):
        return html_re.sub(r"\1\n" + new_link, test_content, count=1)

    # Absolute fallback: prepend to content
    return new_link + "\n" + test_content


def get_next_available_root(
    feature_id: str,
    output_dir: Path,
    used_names: set[str],
    max_len: int = 150,
) -> str:
    """Finds the next available root filename using the feature-num style.

    Args:
      feature_id: The ID of the web feature.
      output_dir: The directory where tests are saved.
      used_names: A set of root names already planned to be used in this run.
      max_len: The maximum allowed length for the filename.

    Returns:
      The available root filename (e.g., "feature-001").
    """
    safe_feature_id = FILENAME_SANITIZATION_RE.sub("_", feature_id.lower())

    # We reserve some space for suffixes like ".https.any.js" (~20 chars)
    # and potentially "-ref" for reftests (4 chars).
    suffix_buffer = 25
    allowed_feature_id_len = max_len - suffix_buffer - 4  # -4 for "-001"

    truncated_feature_id = safe_feature_id[:allowed_feature_id_len]

    n = 1
    while True:
        num_str = f"{n:03d}" if n < 1000 else str(n)
        root_name = f"{truncated_feature_id}-{num_str}"

        # Collision check:
        # 1. Check if we've already used this root in this run.
        if root_name in used_names:
            n += 1
            continue

        # 2. Check if any file in the output directory starts with this root.
        # This is conservative but ensures we don't collide regardless of
        # flags.
        collision = False
        if output_dir.exists():
            for path in output_dir.iterdir():
                if path.name.startswith(root_name):
                    collision = True
                    break

        if not collision:
            used_names.add(root_name)
            return root_name

        n += 1


def retry(
    exceptions: type[Exception] | tuple[type[Exception], ...],
    max_attempts: int = 3,
    max_attempts_attr: str | None = None,
    initial_delay: float = 1.0,
    backoff_factor: float = 2.0,
    jitter: bool = True,
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """
    A decorator that retries a function with exponential backoff.

    Args:
      exceptions: The exception(s) that should trigger a retry.
      max_attempts: Maximum number of attempts before giving up (static).
      max_attempts_attr: If provided, look up this attribute on "self" for the
        max attempts. This takes precedence over "max_attempts".
      initial_delay: Initial delay between retries in seconds.
      backoff_factor: Multiplier for the delay after each attempt.
      jitter: Whether to add random jitter to the delay.
    """

    def decorator(func: Callable[P, T]) -> Callable[P, T]:
        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            # Determine the actual max attempts
            if max_attempts_attr is not None:
                if not args:
                    raise ValueError(
                        f"Cannot find attribute '{max_attempts_attr}' "
                        "because 'self' is missing from arguments."
                    )
                try:
                    actual_max_attempts = getattr(args[0], max_attempts_attr)
                except AttributeError as e:
                    raise ValueError(
                        f"Argument 'self' (type {type(args[0]).__name__}) "
                        f"has no attribute '{max_attempts_attr}'."
                    ) from e
            else:
                actual_max_attempts = max_attempts

            # Cap the max attempts at the global MAX_RETRIES limit
            actual_max_attempts = min(actual_max_attempts, MAX_RETRIES)

            # Validate max_attempts is a positive integer
            if (
                not isinstance(actual_max_attempts, int)
                or actual_max_attempts < 1
            ):
                raise ValueError(
                    f"max_attempts must be an integer >= 1, got "
                    f"{actual_max_attempts}"
                )

            delay = initial_delay

            for attempt in range(1, actual_max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions:
                    # Re-raise the caught exception if we've reached the limit
                    if attempt == actual_max_attempts:

                        raise

                    sleep_time = min(delay, MAX_DELAY)
                    if jitter:
                        sleep_time *= random.uniform(0.5, 1.5)

                    time.sleep(sleep_time)
                    delay *= backoff_factor

            # Mathematically unreachable but satisfies static analysis.
            raise AssertionError("Unreachable code reached in retry decorator")

        return wrapper

    return decorator


def ensure_testharness_imports(content: str) -> str:
    """Ensures testharness.js and testharnessreport.js are imported in HTML."""
    th_js = '<script src="/resources/testharness.js"></script>'
    thr_js = '<script src="/resources/testharnessreport.js"></script>'

    has_th = "/resources/testharness.js" in content
    has_thr = "/resources/testharnessreport.js" in content

    if has_th and has_thr:
        return content

    imports_to_add = []
    if not has_th:
        imports_to_add.append(th_js)
    if not has_thr:
        imports_to_add.append(thr_js)

    import_str = "\n".join(imports_to_add)

    # Try to inject inside <head>
    head_match = re.search(r"(<head[^>]*>)", content, re.IGNORECASE)
    if head_match:
        return (
            content[: head_match.end()]
            + "\n"
            + import_str
            + "\n"
            + content[head_match.end() :]
        )

    # Try to inject inside <html>
    html_match = re.search(r"(<html[^>]*>)", content, re.IGNORECASE)
    if html_match:
        return (
            content[: html_match.end()]
            + "\n<head>\n"
            + import_str
            + "\n</head>\n"
            + content[html_match.end() :]
        )

    # Fallback: prepend
    return import_str + "\n" + content


def get_recent_test_files(
    target_dir: str | Path,
    file_extension: str,
    limit: int = 3,
    max_tokens: int = 15000,
    token_counter: Callable[[str], int] | None = None,
    allowed_files: list[str] | set[str] | None = None,
) -> list[tuple[str, str]]:
    """Queries the Git repo for the most recently modified files.

    Args:
      target_dir: The directory to search within.
      file_extension: The required file extension (e.g., ".html", "-ref.html").
      limit: The maximum number of files to return. Default is 3.
      max_tokens: The maximum allowed tokens for a file to be included.
      token_counter: An optional callable to count tokens. If None, uses a
        character-based heuristic (len(content) / 4).
      allowed_files: An optional list/set of absolute file paths to filter by.

    Returns:
      A list of tuples containing (filename, file_content) for the matched
      files.
    """
    target_path = Path(target_dir)
    if not target_path.exists() or not target_path.is_dir():
        return []

    try:
        result = subprocess.run(
            [
                "git",
                "log",
                "--name-only",
                "--pretty=format:",
                "--diff-filter=d",
            ],
            cwd=str(target_path),
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        return []

    seen = set()
    files = []

    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue

        if line in seen:
            continue
        seen.add(line)

        if not line.endswith(file_extension):
            continue

        # git log returns paths relative to the repo root
        filepath = target_path / line
        if not filepath.exists() or not filepath.is_file():
            continue

        if allowed_files is not None:
            abs_path = str(filepath.resolve())
            if abs_path not in allowed_files:
                continue

        try:
            content = filepath.read_text(encoding="utf-8")
        except Exception:
            continue

        if token_counter:
            tokens = token_counter(content)
        else:
            tokens = len(content) // 4

        if tokens > max_tokens:
            continue

        files.append((filepath.name, content))

        if len(files) >= limit:
            break

    return files


def directory_listing(wpt_root: Path, directory: str | None) -> str | None:
    """A directory's entries, one per line, directories with a `/`. None if
    it isn't a directory in the checkout."""
    if not directory:
        return None
    target = (wpt_root / directory).resolve()
    if not target.is_relative_to(wpt_root.resolve()) or not target.is_dir():
        return None
    names = sorted(
        e.name + ("/" if e.is_dir() else "") for e in target.iterdir()
    )
    if len(names) > MAX_LISTING_ENTRIES:
        rest = len(names) - MAX_LISTING_ENTRIES
        names = names[:MAX_LISTING_ENTRIES] + [f"... and {rest} more"]
    return "\n".join(names)


def determine_output_directory(
    context: WorkflowContext, config: Config, ui: UIProvider
) -> str:
    """Infers or prompts the user for the test output directory."""
    if not config.wpt_path:
        if config.library_mode:
            ui.info("Skipping output directory inference (Library Mode).")
            return ""
        ui.warning("Cannot infer output directory without a WPT path.")
        if config.output_dir:
            return config.output_dir
        raise ValueError("WPT path is required to generate tests.")

    wpt_path = Path(config.wpt_path).resolve()

    # 1. Infer from existing tests. A resumed run can also have related tests,
    # which aren't mapped to the feature.
    if context.wpt_context and context.wpt_context.test_contents:
        dirs = [
            Path(p).parent
            for p in context.wpt_context.test_contents
            if p not in context.wpt_context.related_tests
        ]
        if dirs:
            most_common = Counter(dirs).most_common(1)[0][0]
            try:
                rel_path = most_common.relative_to(wpt_path)
            except ValueError:
                rel_path = most_common
            ui.success(
                f"Inferred output directory from existing tests: {rel_path}"
            )
            return str(most_common.resolve())

    # 2. Infer from Spec URLs
    if context.metadata and context.metadata.specs:
        for url in context.metadata.specs:
            css_pattern = (
                r"(?:csswg\.org|csswg-drafts)/"
                r"(css-[a-z0-9-]+?)(?:-\d+)?/?(?:#.*)?$"
            )
            css_match = re.search(css_pattern, url)
            if css_match:
                candidate = wpt_path / "css" / css_match.group(1)
                if candidate.exists():
                    ui.success(
                        f"Inferred output directory from spec URL: "
                        f"css/{css_match.group(1)}"
                    )
                    return str(candidate.resolve())

            for prefix in ["w3c.github.io", "wicg.github.io"]:
                match = re.search(rf"{prefix}/([a-z0-9-]+)/?", url)
                if match:
                    shortname = match.group(1)
                    candidates = [wpt_path / shortname]
                    if shortname.endswith("-api"):
                        candidates.append(wpt_path / shortname[:-4])
                    for cand in candidates:
                        if cand.exists() and cand.is_dir():
                            ui.success(
                                "Inferred output directory from spec URL: "
                                f"{cand.relative_to(wpt_path)}"
                            )
                            return str(cand.resolve())

            if "html.spec.whatwg.org" in url:
                candidate = wpt_path / "html"
                if candidate.exists():
                    ui.success("Inferred output directory from HTML spec: html")
                    return str(candidate.resolve())

    # 3. Prompt user / Fallback to landing zone
    ui.warning(
        "Could not automatically determine a specific target directory for "
        "generated tests."
    )
    choice = ""
    if not config.yes_tests:
        ui.print(
            "Please specify a directory relative to the WPT root, or press "
            'Enter to use the "incubations" landing zone.'
        )
        choice = ui.prompt("Target directory", default="incubations")

    from wptgen.config import validate_output_dir

    if choice and choice.strip() != "incubations":
        final_path = wpt_path / choice.strip()
    else:
        final_path = wpt_path / "incubations"

    validated_path = validate_output_dir(str(final_path))
    ui.info(
        f"Using target directory: {Path(validated_path).relative_to(wpt_path)}"
    )
    return validated_path
