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

"""LLM client implementations for various providers."""

import logging
import os
import time
from abc import ABC, abstractmethod
from typing import Any

import anthropic
import httpx
import openai
import tiktoken
from google import genai
from google.genai import types
from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam

from wptgen.config import DEFAULT_LLM_TIMEOUT, Config
from wptgen.observability import Tracer
from wptgen.utils import retry

# Default retry configuration for LLM calls
MAX_RETRIES = 3


def _build_http_options(
    timeout: int = DEFAULT_LLM_TIMEOUT,
    retry_options: types.HttpRetryOptions | None = None,
) -> types.HttpOptions:
    """Converts timeout to milliseconds for the Google GenAI SDK and adds
    retry options."""
    if retry_options is None:
        retry_options = types.HttpRetryOptions(
            attempts=5,
            initial_delay=2.0,
            max_delay=30.0,
            exp_base=2.0,
            jitter=0.5,
            http_status_codes=[429, 500, 503, 504],
        )
    return types.HttpOptions(
        timeout=int(timeout * 1000),
        retry_options=retry_options,
    )


class LLMTimeoutError(Exception):
    """Raised when an LLM request times out."""

    pass


class InvalidModelError(Exception):
    """Raised when the provided model is invalid or inaccessible."""

    pass


class LLMClient(ABC):
    """Abstract base class for all LLM providers."""

    def __init__(
        self,
        api_key: str | None,
        model: str,
        max_retries: int = MAX_RETRIES,
        timeout: int = DEFAULT_LLM_TIMEOUT,
        tracer: Tracer | None = None,
    ):
        self.api_key = api_key
        self.model = model
        self.max_retries = max_retries
        self.timeout = timeout
        self.tracer = tracer

    @abstractmethod
    def verify_model(self) -> None:
        """Verifies that the requested model is valid and accessible."""
        pass

    @abstractmethod
    def count_tokens(self, prompt: str, model: str | None = None) -> int:
        """Returns the total number of tokens for the given prompt."""
        pass

    @abstractmethod
    def generate_content(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        """Generates a response from the LLM."""
        pass

    @abstractmethod
    def prompt_exceeds_input_token_limit(
        self, prompt: str, model: str | None = None
    ) -> bool:
        """Checks if the prompt exceeds the model's input token limit."""
        pass


class GeminiClient(LLMClient):
    """Client for interacting with Google's Gemini API."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str = "",
        project: str | None = None,
        location: str | None = None,
        max_retries: int = MAX_RETRIES,
        timeout: int = DEFAULT_LLM_TIMEOUT,
        tracer: Tracer | None = None,
    ):
        super().__init__(
            api_key=api_key,
            model=model,
            max_retries=max_retries,
            timeout=timeout,
            tracer=tracer,
        )
        self.project = project
        self.location = location
        http_options = _build_http_options(self.timeout)

        if self.api_key:
            self.client = genai.Client(
                api_key=self.api_key,
                http_options=http_options,
            )
        else:
            self.client = genai.Client(
                vertexai=True,
                project=self.project or os.environ.get("GOOGLE_CLOUD_PROJECT"),
                location=self.location
                or os.environ.get("GOOGLE_CLOUD_LOCATION"),
                http_options=http_options,
            )
        self.verify_model()

    @classmethod
    def from_api_key(
        cls,
        api_key: str,
        model: str,
        max_retries: int = MAX_RETRIES,
        timeout: int = DEFAULT_LLM_TIMEOUT,
        tracer: Tracer | None = None,
    ) -> "GeminiClient":
        """Constructs a GeminiClient using explicit API Key authentication."""
        if not api_key:
            raise ValueError(
                "api_key must be non-empty when using from_api_key()."
            )
        return cls(
            api_key=api_key,
            model=model,
            max_retries=max_retries,
            timeout=timeout,
            tracer=tracer,
        )

    @classmethod
    def from_adc(
        cls,
        model: str,
        project: str | None = None,
        location: str | None = None,
        max_retries: int = MAX_RETRIES,
        timeout: int = DEFAULT_LLM_TIMEOUT,
        tracer: Tracer | None = None,
    ) -> "GeminiClient":
        """Constructs a GeminiClient using ambient Google Cloud ADC
        authentication.
        """
        return cls(
            api_key=None,
            model=model,
            project=project,
            location=location,
            max_retries=max_retries,
            timeout=timeout,
            tracer=tracer,
        )

    def verify_model(self) -> None:
        try:
            self.client.models.get(model=self.model)
        except Exception as e:
            raise InvalidModelError(
                f"Failed to verify Gemini model '{self.model}': {e}"
            ) from e

    @retry(exceptions=Exception, max_attempts_attr="max_retries")
    def count_tokens(self, prompt: str, model: str | None = None) -> int:
        target_model = model or self.model
        try:
            response = self.client.models.count_tokens(
                model=target_model, contents=prompt
            )
        except httpx.TimeoutException as e:
            raise LLMTimeoutError(
                f"Gemini API request timed out after {self.timeout}s: {e}"
            ) from e
        if response.total_tokens is None:
            raise ValueError("Gemini API returned no token count.")
        return response.total_tokens

    @retry(exceptions=Exception, max_attempts_attr="max_retries")
    def generate_content(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        target_model = model or self.model
        config = types.GenerateContentConfig()
        if system_instruction:
            config.system_instruction = system_instruction
        if temperature is not None:
            config.temperature = temperature

        try:
            start_time = time.time()
            response = self.client.models.generate_content(
                model=target_model, contents=prompt, config=config
            )
            latency = time.time() - start_time
        except httpx.TimeoutException as e:
            raise LLMTimeoutError(
                f"Gemini API request timed out after {self.timeout}s: {e}"
            ) from e

        if response.text is None:
            raise ValueError("Gemini API returned no text.")

        token_usage = (
            response.usage_metadata.total_token_count
            if hasattr(response, "usage_metadata") and response.usage_metadata
            else None
        )
        if self.tracer:
            self.tracer.record(
                prompt=prompt,
                system_instruction=system_instruction,
                model=target_model,
                temperature=temperature,
                raw_response=response.text,
                token_usage=token_usage,
                latency=latency,
            )

        return response.text

    def prompt_exceeds_input_token_limit(
        self, prompt: str, model: str | None = None
    ) -> bool:
        """Checks the token size of a prompt and checks if it exceeds the input
           limit of the Gemini model.

        Args:
          prompt: The input prompt string.
          model: Optional model override.

        Returns:
          Boolean value of whether the input token limit is exceeded.
        """
        target_model = model or self.model
        token_count = self.count_tokens(prompt, model=target_model)
        try:
            model_info = self.client.models.get(model=target_model)
        except httpx.TimeoutException as e:
            raise LLMTimeoutError(
                f"Gemini API request timed out after {self.timeout}s: {e}"
            ) from e
        limit = (
            model_info.input_token_limit or 1_000_000
        )  # Fallback to 1M if not specified

        logging.info(f"Prompt token count: {token_count}")
        logging.info(f"Model's context limit token count: {limit}")

        return token_count > limit


class OpenAIClient(LLMClient):
    """Client for interacting with OpenAI's API."""

    def __init__(
        self,
        api_key: str,
        model: str,
        max_retries: int = MAX_RETRIES,
        timeout: int = DEFAULT_LLM_TIMEOUT,
        tracer: Tracer | None = None,
    ):
        super().__init__(api_key, model, max_retries, timeout, tracer)
        if not self.api_key:
            raise ValueError("OpenAI API key must not be empty.")
        self.client = OpenAI(api_key=self.api_key, timeout=float(self.timeout))
        self.verify_model()

    def verify_model(self) -> None:
        try:
            self.client.models.retrieve(self.model)
        except Exception as e:
            raise InvalidModelError(
                f"Failed to verify OpenAI model '{self.model}': {e}"
            ) from e

    def count_tokens(self, prompt: str, model: str | None = None) -> int:
        """Returns the total number of tokens for the given prompt using
        tiktoken.
        """
        target_model = model or self.model
        try:
            encoding = tiktoken.encoding_for_model(target_model)
        except KeyError:
            # Fallback for unknown models
            encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(prompt))

    @retry(exceptions=Exception, max_attempts_attr="max_retries")
    def generate_content(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        target_model = model or self.model
        messages: list[ChatCompletionMessageParam] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        try:
            start_time = time.time()
            response = self.client.chat.completions.create(
                model=target_model, messages=messages, temperature=temperature
            )
            latency = time.time() - start_time
        except openai.APITimeoutError as e:
            raise LLMTimeoutError(
                f"OpenAI API request timed out after {self.timeout}s: {e}"
            ) from e

        content = response.choices[0].message.content
        if content is None:
            raise ValueError("OpenAI API returned no content.")

        token_usage = (
            response.usage.total_tokens
            if hasattr(response, "usage") and response.usage
            else None
        )
        if self.tracer:
            self.tracer.record(
                prompt=prompt,
                system_instruction=system_instruction,
                model=target_model,
                temperature=temperature,
                raw_response=content,
                token_usage=token_usage,
                latency=latency,
            )

        return content

    def prompt_exceeds_input_token_limit(
        self, prompt: str, model: str | None = None
    ) -> bool:
        """Checks the token size of a prompt and checks if it exceeds the input
           limit of the OpenAI model.

        Args:
          prompt: The input prompt string.
          model: Optional model override.

        Returns:
          Boolean value of whether the input token limit is exceeded.
        """
        target_model = model or self.model
        token_count = self.count_tokens(prompt, model=target_model)

        # There is no way to programmatically check model token limits for
        # OpenAI models. GPT-5.2 has a 400,000 token context limit according to:
        # https://developers.openai.com/api/docs/models/gpt-5.2
        limit = 400_000

        logging.info(f"Prompt token count (estimated): {token_count}")
        logging.info(f"Model's assumed context limit token count: {limit}")

        return token_count > limit


class AnthropicClient(LLMClient):
    """Client for interacting with Anthropic's API."""

    # The SDK requires streaming above about 21,000.
    DEFAULT_MAX_TOKENS = 16384

    def __init__(
        self,
        api_key: str,
        model: str,
        max_retries: int = MAX_RETRIES,
        timeout: int = DEFAULT_LLM_TIMEOUT,
        tracer: Tracer | None = None,
    ):
        super().__init__(api_key, model, max_retries, timeout, tracer)
        if not self.api_key:
            raise ValueError("Anthropic API key must not be empty.")
        self.client = anthropic.Anthropic(
            api_key=self.api_key, timeout=float(self.timeout)
        )
        self.verify_model()

    def verify_model(self) -> None:
        try:
            self.client.models.retrieve(self.model)
        except Exception as e:
            raise InvalidModelError(
                f"Failed to verify Anthropic model '{self.model}': {e}"
            ) from e

    @retry(exceptions=Exception, max_attempts_attr="max_retries")
    def count_tokens(self, prompt: str, model: str | None = None) -> int:
        """Returns the total number of tokens for the given prompt using
        Anthropic SDK.
        """
        target_model = model or self.model
        try:
            response = self.client.messages.count_tokens(
                model=target_model,
                messages=[{"role": "user", "content": prompt}],
            )
            return response.input_tokens
        except anthropic.APITimeoutError as e:
            raise LLMTimeoutError(
                f"Anthropic API request timed out after {self.timeout}s: {e}"
            ) from e

    @retry(exceptions=Exception, max_attempts_attr="max_retries")
    def generate_content(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        target_model = model or self.model
        kwargs: dict[str, Any] = {
            "model": target_model,
            "max_tokens": self.DEFAULT_MAX_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
        }

        if system_instruction:
            kwargs["system"] = system_instruction
        if temperature is not None:
            kwargs["temperature"] = temperature

        try:
            start_time = time.time()
            response = self.client.messages.create(**kwargs)
            latency = time.time() - start_time
        except anthropic.APITimeoutError as e:
            raise LLMTimeoutError(
                f"Anthropic API request timed out after {self.timeout}s: {e}"
            ) from e

        # Anthropic returns a list of content blocks. We assume the first
        # block is text.
        if not response.content:
            raise ValueError("Anthropic API returned no content.")

        content = response.content[0].text
        if not isinstance(content, str):
            raise ValueError("Anthropic API returned no text.")

        token_usage = (
            response.usage.input_tokens + response.usage.output_tokens
            if hasattr(response, "usage") and response.usage
            else None
        )
        if self.tracer:
            self.tracer.record(
                prompt=prompt,
                system_instruction=system_instruction,
                model=target_model,
                temperature=temperature,
                raw_response=content,
                token_usage=token_usage,
                latency=latency,
            )

        return content

    def prompt_exceeds_input_token_limit(
        self, prompt: str, model: str | None = None
    ) -> bool:
        """Checks the token size of a prompt and checks if it exceeds the input
           limit of the Anthropic model.

        Args:
          prompt: The input prompt string.
          model: Optional model override.

        Returns:
          Boolean value of whether the input token limit is exceeded.
        """
        target_model = model or self.model
        token_count = self.count_tokens(prompt, model=target_model)

        # Claude 4 models have a 200,000 token context limit.
        limit = 200_000

        logging.info(f"Prompt token count: {token_count}")
        logging.info(f"Model's context limit token count: {limit}")

        return token_count > limit


def get_llm_client(config: Config) -> LLMClient:
    """Factory function to instantiate the correct LLM provider."""
    tracer = (
        Tracer(save_traces=config.save_traces)
        if getattr(config, "save_traces", False)
        else None
    )

    if config.provider == "gemini":
        if config.api_key:
            return GeminiClient.from_api_key(
                api_key=config.api_key,
                model=config.default_model,
                max_retries=config.max_retries,
                timeout=config.timeout,
                tracer=tracer,
            )
        else:
            return GeminiClient.from_adc(
                model=config.default_model,
                max_retries=config.max_retries,
                timeout=config.timeout,
                tracer=tracer,
            )
    elif config.provider == "openai":
        assert (
            config.api_key is not None
        ), "api_key must be set in configuration"
        return OpenAIClient(
            api_key=config.api_key,
            model=config.default_model,
            max_retries=config.max_retries,
            timeout=config.timeout,
            tracer=tracer,
        )
    elif config.provider == "anthropic":
        assert (
            config.api_key is not None
        ), "api_key must be set in configuration"
        return AnthropicClient(
            api_key=config.api_key,
            model=config.default_model,
            max_retries=config.max_retries,
            timeout=config.timeout,
            tracer=tracer,
        )
    else:
        raise ValueError(f"Unsupported provider: {config.provider}")
