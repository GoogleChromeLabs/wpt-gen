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

"""Tests for utils.py."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

from wptgen.utils import locate_snippet, retry

_SRC = "a\n  <b>x</b>\nc\n  <b>x</b>\n"


def test_locate_snippet_finds_and_returns_exact_text() -> None:
    assert locate_snippet("<b>x</b>", _SRC) == [
        (2, "  <b>x</b>"),
        (4, "  <b>x</b>"),
    ]


def test_locate_snippet_normalizes_whitespace() -> None:
    # A snippet re-indented by the model still matches the file's own line.
    assert locate_snippet("<b>x</b>", _SRC)[0][0] == 2


def test_locate_snippet_missing_is_empty() -> None:
    assert locate_snippet("nope", _SRC) == []


def test_locate_snippet_blank_is_empty() -> None:
    assert locate_snippet("   \n  ", _SRC) == []


def test_retry_success() -> None:
    """Test that retry doesn't interfere with successful calls."""
    call_count = 0

    @retry(exceptions=ValueError, max_attempts=3)
    def success_func() -> str:
        nonlocal call_count
        call_count += 1
        return "success"

    result = success_func()
    assert result == "success"
    assert call_count == 1


def test_retry_eventual_success(mocker: MockerFixture) -> None:
    """Test that retry succeeds if the function eventually succeeds."""
    mocker.patch("time.sleep")  # Speed up tests
    call_count = 0

    @retry(exceptions=ValueError, max_attempts=3)
    def eventual_success() -> str:
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise ValueError("Fail")
        return "success"

    result = eventual_success()
    assert result == "success"
    assert call_count == 3


def test_retry_max_attempts_reached(mocker: MockerFixture) -> None:
    """Test that retry raises the last exception after max attempts."""
    mocker.patch("time.sleep")
    call_count = 0

    @retry(exceptions=ValueError, max_attempts=3)
    def always_fail() -> None:
        nonlocal call_count
        call_count += 1
        raise ValueError(f"Fail {call_count}")

    with pytest.raises(ValueError, match="Fail 3"):
        always_fail()

    assert call_count == 3


def test_retry_unhandled_exception(mocker: MockerFixture) -> None:
    """Test that retry doesn't catch exceptions not in the list."""
    mocker.patch("time.sleep")
    call_count = 0

    @retry(exceptions=ValueError, max_attempts=3)
    def unhandled_fail() -> None:
        nonlocal call_count
        call_count += 1
        raise TypeError("Unhandled")

    with pytest.raises(TypeError, match="Unhandled"):
        unhandled_fail()

    assert call_count == 1


def test_retry_max_attempts_attr(mocker: MockerFixture) -> None:
    """Test that retry correctly looks up max attempts from an instance
    attribute.
    """
    mocker.patch("time.sleep")

    class TestClass:

        def __init__(self, retries: int):
            self.retries = retries
            self.calls = 0

        @retry(exceptions=ValueError, max_attempts_attr="retries")
        def do_something(self) -> str:
            self.calls += 1
            raise ValueError("Fail")

    # Case 1: 2 retries
    obj2 = TestClass(retries=2)
    with pytest.raises(ValueError, match="Fail"):
        obj2.do_something()
    assert obj2.calls == 2

    # Case 2: 4 retries
    obj4 = TestClass(retries=4)
    with pytest.raises(ValueError, match="Fail"):
        obj4.do_something()
    assert obj4.calls == 4


def test_retry_multiple_exceptions(mocker: MockerFixture) -> None:
    """Test that retry catches any exception in the provided tuple."""
    mocker.patch("time.sleep")
    call_count = 0

    @retry(exceptions=(ValueError, KeyError), max_attempts=3)
    def multiple_fail() -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ValueError("Value")
        raise KeyError("Key")

    with pytest.raises(KeyError, match="Key"):
        multiple_fail()

    assert call_count == 3


def test_retry_backoff_timing(mocker: MockerFixture) -> None:
    """Test that the delay increases exponentially without jitter."""
    mock_sleep = mocker.patch("time.sleep")
    call_count = 0

    @retry(
        exceptions=ValueError,
        max_attempts=4,
        initial_delay=1.0,
        backoff_factor=2.0,
        jitter=False,
    )
    def backoff_fail() -> None:
        nonlocal call_count
        call_count += 1
        raise ValueError("Fail")

    with pytest.raises(ValueError, match="Fail"):
        backoff_fail()

    # Expected sleeps: 1.0, 2.0, 4.0
    assert mock_sleep.call_count == 3
    mock_sleep.assert_has_calls(
        [
            mocker.call(1.0),
            mocker.call(2.0),
            mocker.call(4.0),
        ]
    )


def test_retry_max_delay(mocker: MockerFixture) -> None:
    """Test that the delay is capped by the global MAX_DELAY."""
    from wptgen.utils import MAX_DELAY

    mock_sleep = mocker.patch("time.sleep")

    @retry(
        exceptions=ValueError,
        max_attempts=3,
        initial_delay=MAX_DELAY + 10.0,  # Start above limit
        backoff_factor=2.0,
        jitter=False,
    )
    def huge_delay_fail() -> None:
        raise ValueError("Fail")

    with pytest.raises(ValueError, match="Fail"):
        huge_delay_fail()

    # Each sleep should be capped at MAX_DELAY
    assert mock_sleep.call_count == 2
    mock_sleep.assert_has_calls(
        [
            mocker.call(MAX_DELAY),
            mocker.call(MAX_DELAY),
        ]
    )


def test_retry_max_attempts_cap(mocker: MockerFixture) -> None:
    """Test that max_attempts is capped by the global MAX_RETRIES."""
    from wptgen.utils import MAX_RETRIES

    mocker.patch("time.sleep")
    call_count = 0

    # Set max_attempts higher than the global MAX_RETRIES
    @retry(exceptions=ValueError, max_attempts=MAX_RETRIES + 10)
    def capped_fail() -> None:
        nonlocal call_count
        call_count += 1
        raise ValueError("Fail")

    with pytest.raises(ValueError, match="Fail"):
        capped_fail()

    # Should only have attempted MAX_RETRIES times
    assert call_count == MAX_RETRIES


def test_retry_errors() -> None:
    """Test error conditions in the retry decorator."""

    # 1. max_attempts_attr used without 'self' (args empty)
    @retry(exceptions=Exception, max_attempts_attr="retries")
    def no_self() -> None:
        pass

    with pytest.raises(
        ValueError,
        match="Cannot find attribute 'retries' because 'self' is missing",
    ):
        no_self()

    # 2. max_attempts_attr missing from 'self'
    class BadClass:

        @retry(exceptions=Exception, max_attempts_attr="truly_missing_attr")
        def missing_attr(self) -> None:
            pass

    with pytest.raises(
        ValueError, match="has no attribute 'truly_missing_attr'"
    ):
        BadClass().missing_attr()

    # 3. max_attempts < 1
    @retry(exceptions=Exception, max_attempts=0)
    def invalid_attempts() -> None:
        pass

    with pytest.raises(
        ValueError, match="max_attempts must be an integer >= 1"
    ):
        invalid_attempts()


def test_parse_suggestions_empty() -> None:
    from wptgen.utils import parse_suggestions

    assert not parse_suggestions("no suggestions")


def test_parse_multi_file_response() -> None:
    from wptgen.utils import parse_multi_file_response

    raw_text = """
[FILE_1: test.html]
test content
[/FILE_1]
Random text
[FILE_2: ref.html]
ref content
[/FILE_2]
"""
    expected = [(".html", "test content"), (".html", "ref content")]
    assert parse_multi_file_response(raw_text) == expected


def test_parse_multi_file_response_complex_suffixes() -> None:
    from wptgen.utils import parse_multi_file_response

    raw_text = """
[FILE_1: .https.any.js]
js content
[/FILE_1]
[FILE_2: .sub.html]
html content
[/FILE_2]
"""
    expected = [(".https.any.js", "js content"), (".sub.html", "html content")]
    assert parse_multi_file_response(raw_text) == expected


def test_parse_multi_file_response_shave_suffixes() -> None:
    from wptgen.utils import parse_multi_file_response

    raw_text = """
[FILE_1: my-test-001.https.html]
content 1
[/FILE_1]
[FILE_2: ref-file.html]
content 2
[/FILE_2]
[FILE_3: just_extension]
content 3
[/FILE_3]
"""
    expected = [
        (".https.html", "content 1"),
        (".html", "content 2"),
        (".just_extension", "content 3"),
    ]
    assert parse_multi_file_response(raw_text) == expected


def test_parse_multi_file_response_strip_tentative() -> None:
    from wptgen.utils import parse_multi_file_response

    raw_text = """
[FILE_1: .tentative.https.html]
content 1
[/FILE_1]
[FILE_2: my-test.tentative.any.js]
content 2
[/FILE_2]
"""
    # Default behavior (strip_tentative=False)
    expected_no_strip = [
        (".tentative.https.html", "content 1"),
        (".tentative.any.js", "content 2"),
    ]
    assert parse_multi_file_response(raw_text) == expected_no_strip

    # Stripped behavior (strip_tentative=True)
    expected_stripped = [
        (".https.html", "content 1"),
        (".any.js", "content 2"),
    ]
    assert (
        parse_multi_file_response(raw_text, strip_tentative=True)
        == expected_stripped
    )


def test_parse_multi_file_response_empty() -> None:
    from wptgen.utils import parse_multi_file_response

    assert not parse_multi_file_response("no files")


def test_get_next_available_root_basic(tmp_path: Path) -> None:
    from wptgen.utils import get_next_available_root

    used_names: set[str] = set()
    root = get_next_available_root("feat", tmp_path, used_names)

    assert root == "feat-001"
    assert "feat-001" in used_names


def test_get_next_available_root_increment(tmp_path: Path) -> None:
    from wptgen.utils import get_next_available_root

    # Existing file feat-001.html
    (tmp_path / "feat-001.html").touch()

    used_names: set[str] = set()
    root = get_next_available_root("feat", tmp_path, used_names)
    assert root == "feat-002"

    # Add feat-002 manually to used_names
    root_3 = get_next_available_root("feat", tmp_path, used_names)
    assert root_3 == "feat-003"


def test_get_next_available_root_collision_with_other_ext(
    tmp_path: Path,
) -> None:
    from wptgen.utils import get_next_available_root

    # Existing JS file feat-001.any.js
    (tmp_path / "feat-001.any.js").touch()

    used_names: set[str] = set()
    root = get_next_available_root("feat", tmp_path, used_names)
    assert root == "feat-002"


def test_get_next_available_root_max_length(tmp_path: Path) -> None:
    from wptgen.utils import get_next_available_root

    long_feat = "a" * 200
    used_names: set[str] = set()
    # Max length 150. Suffix buffer is 35. -4 for -001.
    # 150 - 35 - 4 = 111 chars for feature id.
    root = get_next_available_root(long_feat, tmp_path, used_names)

    assert len(root) <= 150
    assert root.startswith("a" * 111)
    assert root.endswith("-001")


def test_get_next_available_root_large_number(tmp_path: Path) -> None:
    from wptgen.utils import get_next_available_root

    used_names: set[str] = set()
    # Manually simulate 999 tests existing
    for n in range(1, 1000):
        used_names.add(f"feat-{n:03d}")

    root = get_next_available_root("feat", tmp_path, used_names)
    assert root == "feat-1000"


def test_fix_reftest_link_update_existing() -> None:
    from wptgen.utils import fix_reftest_link

    content = '<link rel="match" href="old-ref.html">'
    result = fix_reftest_link(content, "new-ref.html")
    assert result == '<link rel="match" href="new-ref.html">'

    content = '<link href="old-ref.html" rel="match">'
    result = fix_reftest_link(content, "new-ref.html")
    assert result == '<link rel="match" href="new-ref.html">'

    content = "<html><head><link rel='match' href='old-ref.html'></head></html>"
    result = fix_reftest_link(content, "new-ref.html")
    assert (
        result
        == '<html><head><link rel="match" href="new-ref.html"></head></html>'
    )


def test_fix_reftest_link_add_to_head() -> None:
    from wptgen.utils import fix_reftest_link

    content = "<html><head><title>Test</title></head><body></body></html>"
    result = fix_reftest_link(content, "ref.html")
    assert '<head>\n<link rel="match" href="ref.html">' in result


def test_fix_reftest_link_add_to_html() -> None:
    from wptgen.utils import fix_reftest_link

    content = "<html><body></body></html>"
    result = fix_reftest_link(content, "ref.html")
    assert '<html>\n<link rel="match" href="ref.html">' in result


def test_fix_reftest_link_prepend() -> None:
    from wptgen.utils import fix_reftest_link

    content = "<div>No head or html tags here</div>"
    result = fix_reftest_link(content, "ref.html")
    assert (
        result == '<link rel="match" href="ref.html">\n'
        "<div>No head or html tags here</div>"
    )


def test_clean_file_content() -> None:
    from wptgen.utils import clean_file_content

    assert clean_file_content("") == "\n"
    assert clean_file_content("test") == "test\n"
    assert clean_file_content("test\n") == "test\n"
    assert clean_file_content("test\r\n") == "test\n"
    assert clean_file_content("test\n\n\n") == "test\n"
    assert clean_file_content("test \n") == "test\n"
    assert clean_file_content("test  ") == "test\n"
    assert clean_file_content("test \nline 2 \t") == "test\nline 2\n"
    assert clean_file_content("  test") == "  test\n"
    assert clean_file_content("line1  \nline2") == "line1\nline2\n"
    assert clean_file_content("line1 \r\nline2 \r\n") == "line1\r\nline2\n"


def test_ensure_testharness_imports_already_present() -> None:
    from wptgen.utils import ensure_testharness_imports

    content = """<!DOCTYPE html>
<html>
<head>
<script src="/resources/testharness.js"></script>
<script src="/resources/testharnessreport.js"></script>
</head>
<body></body>
</html>"""
    assert ensure_testharness_imports(content) == content


def test_ensure_testharness_imports_missing_both_with_head() -> None:
    from wptgen.utils import ensure_testharness_imports

    content = """<!DOCTYPE html>
<html>
<head>
<title>Test</title>
</head>
<body></body>
</html>"""
    result = ensure_testharness_imports(content)
    assert '<script src="/resources/testharness.js"></script>' in result
    assert '<script src="/resources/testharnessreport.js"></script>' in result
    assert "<head>\n<script" in result


def test_ensure_testharness_imports_missing_both_with_html_no_head() -> None:
    from wptgen.utils import ensure_testharness_imports

    content = "<html><body></body></html>"
    result = ensure_testharness_imports(content)
    assert (
        '<html>\n<head>\n<script src="/resources/testharness.js"></script>'
        in result
    )
    assert "</head>\n<body>" in result


def test_ensure_testharness_imports_missing_both_no_html() -> None:
    from wptgen.utils import ensure_testharness_imports

    content = "<body>Just body</body>"
    result = ensure_testharness_imports(content)
    assert result.startswith(
        '<script src="/resources/testharness.js"></script>\n'
        '<script src="/resources/testharnessreport.js"></script>\n'
        "<body>"
    )


def test_ensure_testharness_imports_partial() -> None:
    from wptgen.utils import ensure_testharness_imports

    content = """<head>
<script src="/resources/testharness.js"></script>
</head>"""
    result = ensure_testharness_imports(content)
    assert result.count("/resources/testharness.js") == 1
    assert result.count("/resources/testharnessreport.js") == 1


@pytest.fixture
def mock_config(tmp_path: Path) -> "MagicMock":
    config = MagicMock()
    wpt_dir = tmp_path / "wpt"
    config.wpt_path = str(wpt_dir)
    config.yes_tests = False
    return config


@pytest.fixture
def mock_ui() -> "MagicMock":
    ui = MagicMock()
    ui.prompt.return_value = "incubations"
    return ui


@pytest.fixture
def mock_context() -> "MagicMock":
    context = MagicMock()
    context.wpt_context.test_contents = {}
    context.metadata.specs = []
    return context


def test_determine_output_directory_default_incubations(
    mock_context: "MagicMock",
    mock_config: "MagicMock",
    mock_ui: "MagicMock",
    mocker: MockerFixture,
) -> None:
    from wptgen.utils import determine_output_directory

    mock_ui.prompt.return_value = "incubations"
    mocker.patch(
        "wptgen.config.validate_output_dir",
        return_value=str(Path(mock_config.wpt_path).resolve() / "incubations"),
    )

    result = determine_output_directory(mock_context, mock_config, mock_ui)
    assert result == str(Path(mock_config.wpt_path).resolve() / "incubations")


def test_determine_output_directory_user_choice(
    mock_context: "MagicMock",
    mock_config: "MagicMock",
    mock_ui: "MagicMock",
    mocker: MockerFixture,
) -> None:
    from wptgen.utils import determine_output_directory

    mock_ui.prompt.return_value = "css/css-flexbox"
    expected_path = str(
        Path(mock_config.wpt_path).resolve() / "css/css-flexbox"
    )
    mocker.patch(
        "wptgen.config.validate_output_dir", return_value=expected_path
    )

    result = determine_output_directory(mock_context, mock_config, mock_ui)
    assert result == expected_path


def test_determine_output_directory_validate_fails(
    mock_context: "MagicMock",
    mock_config: "MagicMock",
    mock_ui: "MagicMock",
    mocker: MockerFixture,
) -> None:
    from wptgen.utils import determine_output_directory

    mock_ui.prompt.return_value = "invalid-dir"
    mocker.patch(
        "wptgen.config.validate_output_dir",
        side_effect=ValueError("CRITICAL: Cannot write"),
    )

    with pytest.raises(ValueError, match="CRITICAL: Cannot write"):
        determine_output_directory(mock_context, mock_config, mock_ui)


def test_determine_output_directory_inferred_from_tests(
    mock_context: "MagicMock", mock_config: "MagicMock", mock_ui: "MagicMock"
) -> None:
    from wptgen.utils import determine_output_directory

    wpt_path = Path(mock_config.wpt_path).resolve()
    css_path = wpt_path / "css" / "css-grid"
    css_path.mkdir(parents=True, exist_ok=True)

    mock_context.wpt_context.test_contents = {
        str(css_path / "test1.html"): "content",
        str(css_path / "test2.html"): "content",
    }
    mock_context.wpt_context.related_tests = [
        str(wpt_path / "other" / f"related{n}.html") for n in range(3)
    ]
    for path in mock_context.wpt_context.related_tests:
        mock_context.wpt_context.test_contents[path] = "content"

    result = determine_output_directory(mock_context, mock_config, mock_ui)
    assert result == str(css_path)


def test_determine_output_directory_inferred_from_spec_html(
    mock_context: "MagicMock", mock_config: "MagicMock", mock_ui: "MagicMock"
) -> None:
    from wptgen.utils import determine_output_directory

    wpt_path = Path(mock_config.wpt_path).resolve()
    html_path = wpt_path / "html"
    html_path.mkdir(parents=True, exist_ok=True)

    mock_context.wpt_context.test_contents = {}
    mock_context.metadata.specs = ["https://html.spec.whatwg.org/"]

    result = determine_output_directory(mock_context, mock_config, mock_ui)
    assert result == str(html_path)


def test_directory_listing(tmp_path: Path) -> None:
    """Directories are marked, the list is capped, and it stays inside WPT."""
    from wptgen.utils import MAX_LISTING_ENTRIES, directory_listing

    (tmp_path / "api" / "resources").mkdir(parents=True)
    (tmp_path / "api" / "a.html").touch()
    assert directory_listing(tmp_path, "api") == "a.html\nresources/"
    assert directory_listing(tmp_path / "api", "..") is None
    assert directory_listing(tmp_path, "gone") is None
    assert directory_listing(tmp_path, None) is None

    for n in range(MAX_LISTING_ENTRIES):
        (tmp_path / "api" / f"b{n}.html").touch()
    listing = directory_listing(tmp_path, "api")
    assert listing is not None
    assert listing.endswith("\n... and 2 more")
