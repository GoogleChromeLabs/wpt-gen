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

"""Tests for provider.py."""

import os

import pytest
from pytest_mock import MockerFixture

from wptgen.agents.provider import qualify_adk_model, setup_adk_environment
from wptgen.config import Config


@pytest.fixture(autouse=True)
def _mock_env(mocker: MockerFixture) -> None:
    mocker.patch.dict(os.environ, {}, clear=True)


def _create_config(provider: str, api_key: str, default_model: str) -> Config:
    return Config(
        provider=provider,
        api_key=api_key,
        default_model=default_model,
        wpt_path="/dummy/path",
        categories={},
        phase_model_mapping={},
    )


@pytest.mark.parametrize(
    ("provider", "expected_env_var", "expected_model"),
    [
        ("gemini", "GOOGLE_API_KEY", "gemini-3.7-flash"),
        ("google", "GOOGLE_API_KEY", "gemini-3.7-flash"),
        ("anthropic", "ANTHROPIC_API_KEY", "claude-opus-4-6"),
        ("openai", "OPENAI_API_KEY", "gpt-5.2-high"),
    ],
)
def test_setup_adk_environment_providers(
    provider: str, expected_env_var: str, expected_model: str
) -> None:
    config = _create_config(provider, f"test-key-{provider}", "")
    model = setup_adk_environment(config)

    assert os.environ.get(expected_env_var) == f"test-key-{provider}"
    assert model == expected_model


def test_setup_adk_environment_custom_model() -> None:
    config = _create_config("gemini", "test-key", "custom-model-123")
    model = setup_adk_environment(config)

    assert model == "custom-model-123"


def test_setup_adk_environment_missing_api_key() -> None:
    config = _create_config("gemini", "", "")
    with pytest.raises(
        ValueError, match="An API key is required for the gemini provider."
    ):
        setup_adk_environment(config)


def test_setup_adk_environment_unsupported_provider() -> None:
    config = _create_config("unknown", "test-key", "")
    with pytest.raises(ValueError, match="Unsupported ADK provider: unknown"):
        setup_adk_environment(config)


def _phase_config() -> Config:
    return Config(
        provider="gemini",
        api_key="test-key",
        default_model="default-model",
        wpt_path="/dummy/path",
        categories={"lightweight": "light-model", "reasoning": "reason-model"},
        phase_model_mapping={"evaluation": "reasoning"},
    )


def test_explicit_model_overrides_default() -> None:
    """A model passed in wins over the config's default_model."""
    model = setup_adk_environment(_phase_config(), "reason-model")
    assert model == "reason-model"


def test_none_model_falls_back_to_default() -> None:
    """Omitting the model keeps the config's flat default."""
    model = setup_adk_environment(_phase_config(), None)
    assert model == "default-model"


@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [
        ("anthropic", "claude-opus", "anthropic/claude-opus"),
        ("anthropic", "anthropic/claude-opus", "anthropic/claude-opus"),
        ("openai", "gpt-5", "openai/gpt-5"),
        ("openai", "openai/gpt-5", "openai/gpt-5"),
        ("gemini", "gemini-3.7", "gemini-3.7"),
    ],
)
def test_qualify_adk_model(provider: str, model: str, expected: str) -> None:
    config = _create_config(provider, "test-key", model)
    assert qualify_adk_model(config, model) == expected
