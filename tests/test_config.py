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

"""Tests for config.py."""

import sys
from pathlib import Path

import pytest

from wptgen.config import Config, load_config


def test_load_config_default_gemini_happy_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the happy path: default provider (gemini) with a valid API key."""
    # Mock the environment variable
    monkeypatch.setenv("GEMINI_API_KEY", "mock-gemini-key-123")

    # Pass a non-existent config path so it relies purely on the code's defaults
    config = load_config(config_path="non_existent_dummy.yaml")

    assert isinstance(config, Config)
    assert config.provider == "gemini"
    assert config.default_model == "gemini-3.7-flash"
    assert config.api_key == "mock-gemini-key-123"
    assert config.categories == {
        "lightweight": "gemini-3.7-flash",
        "reasoning": "gemini-3.7-flash",
    }
    assert config.phase_model_mapping == {
        "requirements_extraction": "reasoning",
        "spec_expansion": "reasoning",
        "related_tests": "reasoning",
        "coverage_audit": "reasoning",
        "planning": "reasoning",
        "generation": "lightweight",
        "evaluation": "reasoning",
        "conformance_evaluation": "reasoning",
    }


def test_load_config_provider_override_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test overriding the provider via the CLI flag to openai."""
    # Mock the OpenAI key instead
    monkeypatch.setenv("OPENAI_API_KEY", "mock-openai-key-456")

    # Force the provider to openai
    config = load_config(
        config_path="non_existent_dummy.yaml", provider_override="openai"
    )

    assert config.provider == "openai"
    assert config.default_model == "gpt-5.2-high"
    assert config.api_key == "mock-openai-key-456"
    assert config.categories == {
        "lightweight": "gpt-5-mini",
        "reasoning": "gpt-5.2-high",
    }


def test_load_config_missing_api_key_raises_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that missing the required environment variable raises a
    ValueError.
    """
    # Ensure the environment variable is explicitly removed for this test
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    # Verify the exact error is raised
    with pytest.raises(
        ValueError, match="GEMINI_API_KEY environment variable is missing"
    ):
        load_config(config_path="non_existent_dummy.yaml")


def test_load_config_gemini_vertex_ai_adc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that GEMINI_API_KEY is not required when GOOGLE_GENAI_USE_VERTEXAI is set."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")

    config = load_config(config_path="non_existent_dummy.yaml")
    assert config.provider == "gemini"
    assert config.api_key is None


def test_load_config_unsupported_provider() -> None:
    """Test that requesting a random/unsupported provider raises an error."""
    with pytest.raises(ValueError, match="CRITICAL: Unsupported provider"):
        load_config(
            config_path="non_existent_dummy.yaml", provider_override="sillyLLM"
        )


def test_load_config_spec_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that spec_urls are correctly loaded into the Config object."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")
    spec_urls = ["https://example.com/spec1", "https://example.com/spec2"]

    config = load_config(
        config_path="non_existent_dummy.yaml", spec_urls_override=spec_urls
    )

    assert config.spec_urls == spec_urls


    def test_load_config_web_features_ref_default(
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Test the web-features ref defaults to main."""
        monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

        config = load_config(config_path="non_existent_dummy.yaml")

        assert config.web_features_ref == "main"


    def test_load_config_web_features_ref_from_yaml(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test that web_features_ref is read from the config file."""
        monkeypatch.setenv("GEMINI_API_KEY", "mock-key")
        config_file = tmp_path / "wpt-gen.yml"
        config_file.write_text("web_features_ref: abc123", encoding="utf-8")

        config = load_config(config_path=str(config_file))

        assert config.web_features_ref == "abc123"


    def test_load_config_web_features_ref_override_wins(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test that the CLI override beats the config file value."""
        monkeypatch.setenv("GEMINI_API_KEY", "mock-key")
        config_file = tmp_path / "wpt-gen.yml"
        config_file.write_text("web_features_ref: abc123", encoding="utf-8")

        config = load_config(
            config_path=str(config_file), web_features_ref_override="def456"
        )

        assert config.web_features_ref == "def456"


    @pytest.mark.parametrize("blank", ["", "   "])
    def test_load_config_web_features_ref_blank_falls_back_to_main(
        blank: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test that blank refs fall back to main."""
        monkeypatch.setenv("GEMINI_API_KEY", "mock-key")
        config_file = tmp_path / "wpt-gen.yml"
        config_file.write_text(f'web_features_ref: "{blank}"', encoding="utf-8")

        config = load_config(config_path=str(config_file))

        assert config.web_features_ref == "main"


def test_load_config_output_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that output_dir is correctly loaded and validated."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    # Case 1: Default (None)
    config = load_config(config_path="non_existent_dummy.yaml")
    assert config.output_dir is None

    # Case 2: Override with existing directory
    test_dir = tmp_path / "existing_dir"
    test_dir.mkdir()
    config = load_config(
        config_path="non_existent_dummy.yaml", output_dir_override=str(test_dir)
    )
    assert config.output_dir == str(test_dir.resolve())

    # Case 3: Override with non-existent directory (should be created)
    new_dir = tmp_path / "new_dir"
    config = load_config(
        config_path="non_existent_dummy.yaml", output_dir_override=str(new_dir)
    )
    assert config.output_dir == str(new_dir.resolve())
    assert new_dir.exists()


def test_validate_output_dir_handles_home_expansion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that validate_output_dir expands ~."""
    from wptgen.config import validate_output_dir

    # Mock HOME and USERPROFILE environment variables to cover all platforms
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    validated = validate_output_dir("~/my_tests")

    assert Path(validated).resolve() == (fake_home / "my_tests").resolve()
    assert (fake_home / "my_tests").exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="chmod 0o555 does not prevent writes on Windows",
)
def test_validate_output_dir_permission_error(tmp_path: Path) -> None:
    """Test that validate_output_dir raises ValueError on permission issues."""
    from wptgen.config import validate_output_dir

    restricted_dir = tmp_path / "restricted"
    restricted_dir.mkdir(mode=0o555)  # Read and execute, no write

    try:
        with pytest.raises(
            ValueError, match="CRITICAL: Cannot write to output directory"
        ):
            validate_output_dir(str(restricted_dir / "subdir"))
    finally:
        restricted_dir.chmod(0o777)  # Clean up


def test_load_config_detailed_requirements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that detailed_requirements flag is correctly loaded."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    # Case 1: Default (False)
    config = load_config(config_path="non_existent_dummy.yaml")
    assert config.detailed_requirements is False

    # Case 2: Override to True
    config = load_config(
        config_path="non_existent_dummy.yaml",
        detailed_requirements_override=True,
    )
    assert config.detailed_requirements is True


def test_config_get_model_for_phase_overrides() -> None:
    """Test that use_lightweight and use_reasoning override phase-specific
    models.
    """
    config = Config(
        provider="gemini",
        default_model="default",
        api_key="key",
        wpt_path=".",
        categories={"lightweight": "light-model", "reasoning": "heavy-model"},
        phase_model_mapping={"phase1": "lightweight", "phase2": "reasoning"},
    )

    # Default behavior
    assert config.get_model_for_phase("phase1") == "light-model"
    assert config.get_model_for_phase("phase2") == "heavy-model"

    # Lightweight override
    config.use_lightweight = True
    assert config.get_model_for_phase("phase1") == "light-model"
    assert config.get_model_for_phase("phase2") == "light-model"

    # Reasoning override (takes precedence if we set it, but we should test
    # independently)
    config.use_lightweight = False
    config.use_reasoning = True
    assert config.get_model_for_phase("phase1") == "heavy-model"
    assert config.get_model_for_phase("phase2") == "heavy-model"

    # An explicit model_override wins over everything, including the
    # category flags and the phase mapping.
    config.model_override = "pinned-model"
    assert config.get_model_for_phase("phase1") == "pinned-model"
    assert config.get_model_for_phase("phase2") == "pinned-model"


def test_load_config_model_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that load_config correctly sets default_model based on flags."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    # Case 1: use_lightweight_override
    config = load_config(
        config_path="non_existent_dummy.yaml", use_lightweight_override=True
    )
    assert config.use_lightweight is True
    assert config.default_model == "gemini-3.7-flash"

    # Case 2: use_reasoning_override
    config = load_config(
        config_path="non_existent_dummy.yaml", use_reasoning_override=True
    )
    assert config.use_reasoning is True
    assert config.default_model == "gemini-3.7-flash"


def test_get_default_cache_path_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test default cache path on Windows."""
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", "C:\\AppData\\Local")
    from wptgen.config import _get_default_cache_path

    path = _get_default_cache_path()
    assert "C:" in path
    assert "AppData" in path
    assert "Local" in path
    assert "wpt-gen" in path
    assert "Cache" in path


def test_get_default_cache_path_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test default cache path on Darwin (macOS)."""
    monkeypatch.setattr("sys.platform", "darwin")
    from wptgen.config import _get_default_cache_path

    path = _get_default_cache_path()
    # Use Path for platform-agnostic comparison
    expected_part = Path("Library/Caches/wpt-gen")
    assert str(expected_part) in path


def test_get_default_cache_path_xdg(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test default cache path with XDG_CACHE_HOME."""
    monkeypatch.setattr("sys.platform", "linux")
    # Use a path that works on all platforms for the mock
    custom_cache = str(Path("/tmp/custom_cache").resolve())
    monkeypatch.setenv("XDG_CACHE_HOME", custom_cache)
    from wptgen.config import _get_default_cache_path

    expected = Path(custom_cache) / "wpt-gen"
    assert Path(_get_default_cache_path()) == expected


def test_load_config_timeout_minimum(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that load_config enforces a minimum timeout of 10s."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    # Case 1: Timeout less than minimum (e.g., 1s) should be corrected to 10s
    config = load_config(
        config_path="non_existent_dummy.yaml", timeout_override=1
    )
    assert config.timeout == 10
    assert (
        "Requested timeout 1s is less than the minimum allowed" in caplog.text
    )

    # Case 2: Timeout equal to minimum (10s) should remain 10s
    config = load_config(
        config_path="non_existent_dummy.yaml", timeout_override=10
    )
    assert config.timeout == 10

    # Case 3: Timeout greater than minimum (e.g., 60s) should remain 60s
    config = load_config(
        config_path="non_existent_dummy.yaml", timeout_override=60
    )
    assert config.timeout == 60


def test_load_config_max_parallel_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that max_parallel_requests is correctly loaded."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    # Case 1: Default (10)
    config = load_config(config_path="non_existent_dummy.yaml")
    assert config.max_parallel_requests == 10

    # Case 2: Override to 20
    config = load_config(
        config_path="non_existent_dummy.yaml", max_parallel_requests_override=20
    )
    assert config.max_parallel_requests == 20


def test_load_config_yes_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that yes_tests flag is correctly loaded."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    # Case 1: Default (False)
    config = load_config(config_path="non_existent_dummy.yaml")
    assert config.yes_tests is False

    # Case 2: Override to True
    config = load_config(
        config_path="non_existent_dummy.yaml", yes_tests_override=True
    )
    assert config.yes_tests is True


def test_load_config_loaded_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that loaded_from is correctly set when a config file exists."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    config_file = tmp_path / "wpt-gen.yml"
    config_file.write_text("provider: openai", encoding="utf-8")

    config = load_config(config_path=str(config_file), require_api_key=False)
    assert config.loaded_from == str(config_file.resolve())


def test_load_config_loaded_from_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that loaded_from is None when no config file exists."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    config = load_config(config_path="non_existent.yml", require_api_key=False)
    assert config.loaded_from is None


def test_deep_merge_utility() -> None:
    """Test the _deep_merge helper handles nested objects correctly."""
    from wptgen.config import _deep_merge

    target = {"a": 1, "b": {"x": 10, "y": 20}, "c": {"z": 30}}
    source = {"b": {"x": 100}, "c": 40, "d": 50}

    merged = _deep_merge(target, source)
    assert merged == {"a": 1, "b": {"x": 100, "y": 20}, "c": 40, "d": 50}
    # Ensure original target is not mutated
    assert target == {"a": 1, "b": {"x": 10, "y": 20}, "c": {"z": 30}}


def test_load_config_deep_merges_phase_mapping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that setting a single nested property preserves sibling defaults."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    config_file = tmp_path / "wpt-gen.yml"
    # Simulate the YAML created by
    # `config set phase_model_mapping.generation reasoning`
    # when no other config exists.
    config_file.write_text(
        "phase_model_mapping:\n  generation: reasoning\n", encoding="utf-8"
    )

    config = load_config(config_path=str(config_file))

    # The generation property should be overridden
    assert config.phase_model_mapping["generation"] == "reasoning"
    # Default sibling properties should be preserved
    assert config.phase_model_mapping["requirements_extraction"] == "reasoning"
    assert config.phase_model_mapping["coverage_audit"] == "reasoning"


def test_load_config_deep_merges_categories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that overriding a single category preserves other default
    categories.
    """
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    config_file = tmp_path / "wpt-gen.yml"
    config_file.write_text(
        """
providers:
  gemini:
    categories:
      lightweight: gemini-custom-flash
""",
        encoding="utf-8",
    )

    config = load_config(config_path=str(config_file))

    # The lightweight category should be overridden
    assert config.categories["lightweight"] == "gemini-custom-flash"
    # The reasoning default category should be preserved
    assert config.categories["reasoning"] == "gemini-3.7-flash"


def test_load_config_audit_partition_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that audit_partition_size is correctly loaded."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    # Case 1: Default (40)
    config = load_config(config_path="non_existent_dummy.yaml")
    assert config.audit_partition_size == 40

    # Case 2: Override to 20
    config = load_config(
        config_path="non_existent_dummy.yaml", audit_partition_size_override=20
    )
    assert config.audit_partition_size == 20


def test_load_config_audit_partition_size_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that an invalid audit_partition_size raises ValueError."""
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")

    with pytest.raises(
        ValueError,
        match="CRITICAL: audit_partition_size must be strictly greater than 0",
    ):
        load_config(
            config_path="non_existent_dummy.yaml",
            audit_partition_size_override=0,
        )

    with pytest.raises(
        ValueError,
        match="CRITICAL: audit_partition_size must be strictly greater than 0",
    ):
        load_config(
            config_path="non_existent_dummy.yaml",
            audit_partition_size_override=-5,
        )


def test_get_model_info_for_phase() -> None:
    """Test get_model_info_for_phase override text formatting."""
    config = Config(
        provider="gemini",
        default_model="default",
        api_key="key",
        wpt_path=".",
        categories={"lightweight": "light-model", "reasoning": "heavy-model"},
        phase_model_mapping={"phase1": "lightweight", "phase2": "reasoning"},
    )

    # Base case - no overrides
    assert (
        config.get_model_info_for_phase("phase1") == "lightweight [light-model]"
    )
    assert (
        config.get_model_info_for_phase("phase2") == "reasoning [heavy-model]"
    )

    # Default fallback
    assert (
        config.get_model_info_for_phase("phase_unknown") == "default [default]"
    )

    # Lightweight override
    config.use_lightweight = True
    assert (
        config.get_model_info_for_phase("phase1") == "lightweight [light-model]"
    )
    assert (
        config.get_model_info_for_phase("phase2")
        == "lightweight [light-model] (Overridden by --use-lightweight)"
    )
    assert (
        config.get_model_info_for_phase("phase_unknown")
        == "lightweight [light-model] (Overridden by --use-lightweight)"
    )

    # Reasoning override
    config.use_lightweight = False
    config.use_reasoning = True
    assert (
        config.get_model_info_for_phase("phase1")
        == "reasoning [heavy-model] (Overridden by --use-reasoning)"
    )
    assert (
        config.get_model_info_for_phase("phase2") == "reasoning [heavy-model]"
    )
    assert (
        config.get_model_info_for_phase("phase_unknown")
        == "reasoning [heavy-model] (Overridden by --use-reasoning)"
    )


def test_cloudbuild_yaml_structure() -> None:
    """Verifies that cloudbuild.yaml is valid YAML and correctly configured."""
    import yaml

    cloudbuild_path = Path("cloudbuild.yaml")
    assert cloudbuild_path.is_file()

    data = yaml.safe_load(cloudbuild_path.read_text())
    assert isinstance(data, dict)
    assert "steps" in data

    step_ids = [s.get("id") for s in data["steps"] if isinstance(s, dict)]
    assert "clone-wpt" in step_ids
    assert "run-benchmark" in step_ids

    run_step = next(s for s in data["steps"] if s.get("id") == "run-benchmark")
    script = "".join(run_step.get("args", []))
    assert "run_benchmark.py" in script
    assert "provider_arg=" in script
    assert "recall_arg=" in script
    assert "--manifest benchmarks/manifest.yaml" in script
    assert "gh pr comment" in script
    env_vars = run_step.get("env", [])
    assert any("COMMIT_SHA" in v for v in env_vars)
