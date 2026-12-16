"""Concrete LLM backend implementations.

Each backend registers itself with :class:`LLMBackendRegistry` at module load
time so that ``resolve_backend`` can discover it by name.

Supported backends
------------------
* :class:`OllamaBackend` — local LLMs via Ollama (no API key required)
* :class:`OpenAIBackend` — OpenAI API (GPT-4o, GPT-4o-mini, etc.)
* :class:`OpenAILikeBackend` — any OpenAI-compatible HTTP endpoint
* :class:`AzureBackend` — Azure OpenAI service
* :class:`AnthropicBackend` — Anthropic API (Claude models)
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, ClassVar

import httpx

from core.exceptions import ExternalServiceError, LLMConfigurationError
from core.llm import (
    ChatResponse,
    LLMBackend,
    LLMBackendRegistry,
    LLMConfig,
    LLMProvider,
    PromptCachingConfig,
    TokenUsage,
)

logger = logging.getLogger(__name__)


#: Per-provider field requirements over :class:`LLMConfig` unified names:
#: ``{provider: (required, optional)}``.  ``temperature`` / ``max_tokens``
#: are ``chat()`` kwargs for every provider — never construction gates.
PROVIDER_REQUIREMENTS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "openai": (frozenset({"api_key"}), frozenset({"model"})),
    "anthropic": (frozenset({"api_key"}), frozenset({"model"})),
    "azure": (
        frozenset({"api_key", "base_url", "deployment"}),
        frozenset(),
    ),
    "ollama": (frozenset({"base_url"}), frozenset({"model"})),
    "openai_like": (frozenset({"base_url"}), frozenset({"api_key", "model"})),
}


def validate_llm_config(cfg: LLMConfig) -> None:
    """Fail-closed gate: every required field for the provider must be set.

    Args:
        cfg: Unified LLM configuration to check.

    Raises:
        TypeError: If *cfg* is a ``dict`` — construct :class:`LLMConfig`.
        LLMConfigurationError: If the provider is unknown or any required
            field is missing/empty.
    """
    if isinstance(cfg, dict):  # type: ignore[unreachable]
        raise TypeError(
            "validate_llm_config() no longer accepts a config dict — "
            "pass core.llm.LLMConfig instead."
        )
    provider_name = (
        cfg.provider.value
        if isinstance(cfg.provider, LLMProvider)
        else str(cfg.provider)
    )
    try:
        required, _optional = PROVIDER_REQUIREMENTS[provider_name]
    except KeyError:
        raise LLMConfigurationError(
            f"Unknown LLM provider: {provider_name!r}. Expected one of: "
            f"{', '.join(sorted(PROVIDER_REQUIREMENTS))}."
        ) from None
    missing = sorted(f for f in required if not getattr(cfg, f, None))
    if missing:
        # Report stored platform-config key names so the message is directly
        # actionable (azure's endpoint URL lives in ``llm_base_url``).
        display = {
            "api_key": "llm_api_key",
            "base_url": "llm_base_url",
            "model": "llm_model",
            "deployment": "azure_deployment",
        }
        names = ", ".join(display.get(f, f) for f in missing)
        raise LLMConfigurationError(
            f"{provider_name} backend requires {names} in per-user "
            "configuration.  Set it via PATCH /v1/me/config."
        )


def _parse_openai_usage(usage_data: Any) -> TokenUsage:
    """Build a TokenUsage from an OpenAI-style usage object, best-effort.

    Reasoning tokens come from ``completion_tokens_details.reasoning_tokens``
    (folded into ``completion_tokens`` by providers, so ``total_tokens``
    stays prompt + completion). Missing attributes read as zero.
    """
    if usage_data is None:
        return TokenUsage()
    prompt_details = getattr(usage_data, "prompt_tokens_details", None)
    completion_details = getattr(usage_data, "completion_tokens_details", None)
    return TokenUsage(
        prompt_tokens=getattr(usage_data, "prompt_tokens", 0) or 0,
        completion_tokens=getattr(usage_data, "completion_tokens", 0) or 0,
        reasoning_tokens=(
            getattr(completion_details, "reasoning_tokens", 0) or 0
            if completion_details
            else 0
        ),
        cache_read_input_tokens=(
            getattr(prompt_details, "cached_tokens", 0) or 0 if prompt_details else 0
        ),
        cache_creation_input_tokens=(
            getattr(prompt_details, "cache_write_tokens", 0) or 0
            if prompt_details
            else 0
        ),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Ollama
# ═══════════════════════════════════════════════════════════════════════════════


class OllamaBackend(LLMBackend):
    """LLM backend powered by a local Ollama instance.

    Requires no API key.  Connects to the Ollama REST API at the configured
    base URL (default ``http://localhost:11434``).

    Default chat model: ``llama3.2:3b``.  Embeddings are not served by any
    LLM backend — they come from ``core.embeddings`` (local ONNX model).
    """

    DEFAULT_CHAT_MODEL: ClassVar[str] = "llama3.2:3b"

    def __init__(
        self, base_url: str = "http://localhost:11434", model: str | None = None
    ) -> None:
        """Create an Ollama backend.

        Args:
            base_url: Base URL of the Ollama REST API.
            model: Chat model name.  Defaults to
                :attr:`DEFAULT_CHAT_MODEL` when ``None`` or empty.
        """
        self._base_url = base_url.rstrip("/")
        # Model defaults are class constants — no env-var fallback.
        self._chat_model = model or self.DEFAULT_CHAT_MODEL

    # ── LLMBackend ─────────────────────────────────────────────────────────

    @property
    def model_name(self) -> str:
        """The model identifier currently in use (e.g. ``"gpt-4o"``)."""
        return self._chat_model

    @property
    def provider_name(self) -> str:
        """Return the registry key for this backend."""
        return "ollama"

    async def _chat(
        self,
        messages: list[dict],
        cache_config: PromptCachingConfig | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        """Send a chat completion request to Ollama's ``/api/chat``.

        Sampling/token-limit kwargs are mapped into Ollama's native
        ``options`` object: ``temperature`` → ``options["temperature"]``,
        ``top_p`` → ``options["top_p"]``, ``max_tokens``/``num_predict``
        → ``options["num_predict"]`` (``max_tokens`` wins when both are
        given; defaults to 2048 when neither is).  The payload is exactly
        ``model``/``messages``/``stream``/``options`` — any other kwargs
        are dropped, never passed through at the top level.

        Raises:
            RuntimeError: On HTTP error, chained from the original
                :class:`httpx.HTTPStatusError` with the model name,
                status code, and first 500 chars of the response body.
        """
        model = kwargs.pop("model", self._chat_model)
        temperature = kwargs.pop("temperature", None)
        top_p = kwargs.pop("top_p", None)
        max_tokens = kwargs.pop("max_tokens", None)
        num_predict = kwargs.pop("num_predict", None)

        if cache_config and cache_config.enabled:
            logger.debug("ollama.cache_unsupported", extra={"model": model})

        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        if top_p is not None:
            options["top_p"] = top_p
        # max_tokens takes precedence over an explicit num_predict.
        if max_tokens is not None:
            options["num_predict"] = max_tokens
        elif num_predict is not None:
            options["num_predict"] = num_predict
        else:
            options["num_predict"] = 2048

        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": options,
        }

        start = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                resp = await client.post(f"{self._base_url}/api/chat", json=payload)
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPStatusError as exc:
            body = exc.response.text[:500]
            logger.error(
                "ollama.chat_http_error",
                extra={
                    "status_code": exc.response.status_code,
                    "detail": body,
                    "model": model,
                },
            )
            raise RuntimeError(
                f"Ollama chat failed for model {model}: "
                f"{exc.response.status_code} {body}"
            ) from exc
        except httpx.TimeoutException:
            logger.error("ollama.chat_timeout", extra={"model": model})
            raise

        elapsed = time.monotonic() - start
        content: str = data.get("message", {}).get("content", "")

        usage_data = data.get("metrics", {})
        if not usage_data:
            logger.debug("ollama.chat_metrics_missing", extra={"model": model})
        usage = TokenUsage(
            prompt_tokens=usage_data.get("prompt_eval_count", 0),
            completion_tokens=usage_data.get("eval_count", 0),
        )

        logger.info(
            "llm.chat_completed",
            extra={
                "provider": "ollama",
                "model": model,
                "duration_ms": round(elapsed * 1000),
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
            },
        )

        return ChatResponse(
            content=content, model=data.get("model", model), usage=usage
        )


# ═══════════════════════════════════════════════════════════════════════════════
# OpenAI
# ═══════════════════════════════════════════════════════════════════════════════


class OpenAIBackend(LLMBackend):
    """LLM backend for the OpenAI API.

    Uses the official ``openai`` library with ``AsyncOpenAI`` client.
    Supports GPT-4o, GPT-4o-mini, GPT-4-turbo, and all OpenAI chat models.

    Handles 429 rate limits with exponential backoff (up to 3 retries).
    """

    DEFAULT_MODEL: ClassVar[str] = "gpt-4o-mini"
    MAX_RETRIES: ClassVar[int] = 3

    def __init__(self, api_key: str, model: str | None = None) -> None:
        if not api_key:
            raise ValueError("OpenAI API key is required")

        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key)
        self._chat_model: str = model or self.DEFAULT_MODEL

    # ── LLMBackend ─────────────────────────────────────────────────────────

    @property
    def model_name(self) -> str:
        """The model identifier currently in use (e.g. ``"gpt-4o"``)."""
        return self._chat_model

    @property
    def provider_name(self) -> str:
        """Return the registry key for this backend."""
        return "openai"

    async def _chat(
        self,
        messages: list[dict],
        cache_config: PromptCachingConfig | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        """Send a chat completion request.

        Supported kwargs: ``temperature``, ``max_tokens``, ``top_p``,
        ``frequency_penalty``, ``presence_penalty``, ``stop``, ``model``.
        """
        model = kwargs.pop("model", self._chat_model)
        temperature = kwargs.pop("temperature", 0.0)

        last_exception: Exception | None = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                start = time.monotonic()
                response = await self._client.chat.completions.create(
                    model=model,
                    messages=messages,  # type: ignore[arg-type]
                    temperature=temperature,
                    **kwargs,
                )
                elapsed = time.monotonic() - start

                if not response.choices:
                    logger.error(
                        "llm.empty_choices",
                        extra={"provider": "openai", "model": model},
                    )
                    raise ExternalServiceError(
                        message=f"OpenAI returned no choices for model {model}",
                        detail={"provider": "openai", "model": model},
                    )
                choice = response.choices[0]
                content = choice.message.content
                if content is None:
                    if (
                        choice.message.tool_calls
                        and choice.message.tool_calls[0].function
                        and choice.message.tool_calls[0].function.arguments
                    ):
                        tool_call = choice.message.tool_calls[0]
                        content = tool_call.function.arguments
                        logger.info(
                            "llm.tool_call_extracted",
                            extra={
                                "function": tool_call.function.name,
                                "model": model,
                                "tool_calls_count": len(choice.message.tool_calls),
                                "args_length": len(tool_call.function.arguments),
                            },
                        )
                    else:
                        raise ValueError(
                            "OpenAI response content is None and no tool calls present"
                        )
                usage_data = response.usage
                usage = _parse_openai_usage(usage_data)

                logger.info(
                    "llm.chat_completed",
                    extra={
                        "provider": "openai",
                        "model": model,
                        "duration_ms": round(elapsed * 1000),
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                        "reasoning_tokens": usage.reasoning_tokens,
                        "cached_tokens": usage.cache_read_input_tokens,
                        "cache_write_tokens": usage.cache_creation_input_tokens,
                    },
                )

                return ChatResponse(content=content, model=model, usage=usage)

            except ExternalServiceError:
                # Guard failure (e.g. empty choices) is deterministic — retrying
                # cannot help, so fail fast instead of burning backoff retries.
                raise
            except Exception as exc:
                last_exception = exc
                # Retry on 429 (rate limit) or 5xx server errors.
                if hasattr(exc, "status_code") and exc.status_code in (
                    429,
                    500,
                    502,
                    503,
                ):
                    wait = 2**attempt  # exponential backoff: 2, 4, 8s
                    logger.warning(
                        "openai.retrying",
                        extra={
                            "attempt": attempt,
                            "status": getattr(exc, "status_code", None),
                            "wait_seconds": wait,
                        },
                    )
                    await asyncio.sleep(wait)
                    continue
                # Non-retryable error — raise immediately.
                logger.error(
                    "openai.chat_error",
                    extra={"error": str(exc), "model": model},
                )
                raise

        # All retries exhausted.
        logger.error(
            "openai.chat_retries_exhausted",
            extra={"model": model, "last_error": str(last_exception)},
        )
        raise RuntimeError(
            f"OpenAI chat failed after {self.MAX_RETRIES} retries: {last_exception}"
        ) from last_exception


# ═══════════════════════════════════════════════════════════════════════════════
# Azure OpenAI
# ═══════════════════════════════════════════════════════════════════════════════


class AzureBackend(LLMBackend):
    """LLM backend for Azure OpenAI Service.

    Uses the ``AzureOpenAI`` client from the ``openai`` library.
    Configured via endpoint URL, API key, and deployment name.
    """

    MAX_RETRIES: ClassVar[int] = 3

    def __init__(
        self,
        endpoint: str,
        api_key: str,
        deployment: str,
    ) -> None:
        if not endpoint:
            raise ValueError("Azure OpenAI endpoint is required")
        if not api_key:
            raise ValueError("Azure OpenAI API key is required")
        if not deployment:
            raise ValueError("Azure OpenAI deployment name is required")

        from openai import AsyncAzureOpenAI

        self._client = AsyncAzureOpenAI(
            azure_endpoint=endpoint,
            api_key=api_key,
            api_version="2024-08-01-preview",
        )
        self._chat_model: str = deployment

    # ── LLMBackend ─────────────────────────────────────────────────────────

    @property
    def model_name(self) -> str:
        """The model identifier currently in use (e.g. ``"gpt-4o"``)."""
        return self._chat_model

    @property
    def provider_name(self) -> str:
        """Return the registry key for this backend."""
        return "azure"

    async def _chat(
        self,
        messages: list[dict],
        cache_config: PromptCachingConfig | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        """Send a chat completion request to Azure OpenAI.

        Supported kwargs: ``temperature``, ``max_tokens``, ``top_p``, etc.
        The model parameter is mapped to the Azure deployment name.
        """
        deployment = kwargs.pop("model", self._chat_model)
        temperature = kwargs.pop("temperature", 0.0)

        last_exception: Exception | None = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                start = time.monotonic()
                response = await self._client.chat.completions.create(
                    model=deployment,
                    messages=messages,  # type: ignore[arg-type]
                    temperature=temperature,
                    **kwargs,
                )
                elapsed = time.monotonic() - start

                if not response.choices:
                    logger.error(
                        "llm.empty_choices",
                        extra={"provider": "azure", "model": deployment},
                    )
                    raise ExternalServiceError(
                        message=(
                            "Azure OpenAI returned no choices "
                            f"for deployment {deployment}"
                        ),
                        detail={"provider": "azure", "model": deployment},
                    )
                choice = response.choices[0]
                content = choice.message.content
                if content is None:
                    if (
                        choice.message.tool_calls
                        and choice.message.tool_calls[0].function
                        and choice.message.tool_calls[0].function.arguments
                    ):
                        tool_call = choice.message.tool_calls[0]
                        content = tool_call.function.arguments
                        logger.info(
                            "llm.tool_call_extracted",
                            extra={
                                "function": tool_call.function.name,
                                "model": deployment,
                                "tool_calls_count": len(choice.message.tool_calls),
                                "args_length": len(tool_call.function.arguments),
                            },
                        )
                    else:
                        raise ValueError(
                            "Azure OpenAI response content is None "
                            "and no tool calls present"
                        )
                usage_data = response.usage
                usage = _parse_openai_usage(usage_data)

                logger.info(
                    "llm.chat_completed",
                    extra={
                        "provider": "azure",
                        "model": deployment,
                        "duration_ms": round(elapsed * 1000),
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                        "reasoning_tokens": usage.reasoning_tokens,
                        "cached_tokens": usage.cache_read_input_tokens,
                        "cache_write_tokens": usage.cache_creation_input_tokens,
                    },
                )

                return ChatResponse(content=content, model=deployment, usage=usage)

            except ExternalServiceError:
                # Guard failure (e.g. empty choices) is deterministic — retrying
                # cannot help, so fail fast instead of burning backoff retries.
                raise
            except Exception as exc:
                last_exception = exc
                if hasattr(exc, "status_code") and exc.status_code in (
                    429,
                    500,
                    502,
                    503,
                ):
                    wait = 2**attempt
                    logger.warning(
                        "azure.retrying",
                        extra={"attempt": attempt, "wait_seconds": wait},
                    )
                    await asyncio.sleep(wait)
                    continue
                logger.error("azure.chat_error", extra={"error": str(exc)})
                raise

        raise RuntimeError(
            f"Azure OpenAI chat failed after {self.MAX_RETRIES} retries: "
            f"{last_exception}"
        ) from last_exception


# ═══════════════════════════════════════════════════════════════════════════════
# Anthropic
# ═══════════════════════════════════════════════════════════════════════════════


class AnthropicBackend(LLMBackend):
    """LLM backend for the Anthropic API (Claude models).

    Uses the official ``anthropic`` library.
    """

    DEFAULT_MODEL: ClassVar[str] = "claude-sonnet-4-20250514"
    MAX_RETRIES: ClassVar[int] = 3

    def __init__(self, api_key: str, model: str | None = None) -> None:
        if not api_key:
            raise ValueError("Anthropic API key is required")

        from anthropic import AsyncAnthropic

        self._client = AsyncAnthropic(api_key=api_key)
        self._model: str = model or self.DEFAULT_MODEL

    # ── LLMBackend ─────────────────────────────────────────────────────────

    @property
    def model_name(self) -> str:
        """The model identifier currently in use (e.g. ``"gpt-4o"``)."""
        return self._model

    @property
    def provider_name(self) -> str:
        """Return the registry key for this backend."""
        return "anthropic"

    async def _chat(
        self,
        messages: list[dict],
        cache_config: PromptCachingConfig | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        """Send a chat completion request to the Anthropic API.

        Handles Anthropic's ``system`` message convention: if the first
        message has ``role == "system"``, it is extracted and passed as the
        ``system`` parameter (omitted from the messages array).

        When ``cache_config`` is provided with caching enabled, the system
        block is sent as a list-of-blocks format with ``cache_control`` markers
        to enable prompt caching.

        Supported kwargs: ``max_tokens``, ``temperature``, ``top_p``,
        ``top_k``, ``stop_sequences``, ``model``.
        """
        model = kwargs.pop("model", self._model)
        max_tokens = kwargs.pop("max_tokens", 4096)
        temperature = kwargs.pop("temperature", 0.0)

        # Anthropic requires a separate ``system`` parameter.
        system: str | list[dict] | None = None
        anthropic_messages = messages
        if messages and messages[0].get("role") == "system":
            system_text = messages[0]["content"]
            anthropic_messages = messages[1:]

            if cache_config and cache_config.enabled:
                # Use list-of-blocks format to enable cache_control.
                system_block: dict[str, Any] = {"type": "text", "text": system_text}
                approx_tokens = len(system_text) // 4
                if approx_tokens >= cache_config.anthropic_min_tokens:
                    cache_kw: dict[str, Any] = {"type": "ephemeral"}
                    if cache_config.anthropic_cache_ttl == "1h":
                        cache_kw["ttl"] = "1h"
                    system_block["cache_control"] = cache_kw
                else:
                    logger.debug(
                        "anthropic.cache_skipped_small_prompt",
                        extra={
                            "approx_tokens": approx_tokens,
                            "min_tokens": cache_config.anthropic_min_tokens,
                        },
                    )
                system = [system_block]
            else:
                system = system_text

        last_exception: Exception | None = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                start = time.monotonic()
                response = await self._client.messages.create(
                    model=model,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    system=system,
                    messages=anthropic_messages,  # type: ignore[arg-type]
                    **kwargs,
                )
                elapsed = time.monotonic() - start

                # Extract text from content blocks.
                content_parts = [
                    block.text for block in response.content if block.type == "text"
                ]
                content = "\n".join(content_parts)

                usage = TokenUsage(
                    prompt_tokens=response.usage.input_tokens,
                    completion_tokens=response.usage.output_tokens,
                    # Thinking/output detail is folded into output_tokens by
                    # the API; read a split best-effort, defaulting to zero.
                    reasoning_tokens=getattr(response.usage, "thinking_tokens", 0) or 0,
                    cache_read_input_tokens=getattr(
                        response.usage, "cache_read_input_tokens", 0
                    )
                    or 0,
                    cache_creation_input_tokens=getattr(
                        response.usage, "cache_creation_input_tokens", 0
                    )
                    or 0,
                )

                logger.info(
                    "llm.chat_completed",
                    extra={
                        "provider": "anthropic",
                        "model": model,
                        "duration_ms": round(elapsed * 1000),
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                        "cache_read_tokens": usage.cache_read_input_tokens,
                        "cache_creation_tokens": usage.cache_creation_input_tokens,
                        "cache_hit": usage.cache_read_input_tokens > 0,
                    },
                )

                return ChatResponse(content=content, model=model, usage=usage)

            except Exception as exc:
                last_exception = exc
                # Anthropic SDK raises `anthropic.RateLimitError` and
                # `anthropic.APIStatusError` for 5xx.
                exc_name = type(exc).__name__
                if "RateLimit" in exc_name or "APIStatusError" in exc_name:
                    status = getattr(exc, "status_code", None)
                    if status in (429, 500, 502, 503):
                        wait = 2**attempt
                        logger.warning(
                            "anthropic.retrying",
                            extra={"attempt": attempt, "wait_seconds": wait},
                        )
                        await asyncio.sleep(wait)
                        continue
                logger.error("anthropic.chat_error", extra={"error": str(exc)})
                raise

        raise RuntimeError(
            f"Anthropic chat failed after {self.MAX_RETRIES} retries: {last_exception}"
        ) from last_exception


# ═══════════════════════════════════════════════════════════════════════════════
# OpenAI-compatible (generic)
# ═══════════════════════════════════════════════════════════════════════════════


class OpenAILikeBackend(LLMBackend):
    """LLM backend for any OpenAI-compatible HTTP endpoint.

    Uses the official ``openai`` library with ``AsyncOpenAI`` pointed at a
    custom ``base_url`` (self-hosted vLLM, Ollama OpenAI endpoint,
    LiteLLM proxy, …).  API key is optional — providers without auth use the
    ``"not-needed"`` placeholder.

    Handles 429 rate limits with exponential backoff (up to 3 retries).
    """

    DEFAULT_MODEL: ClassVar[str] = "gpt-4o-mini"
    MAX_RETRIES: ClassVar[int] = 3

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        model: str | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("OpenAI-like backend requires a base_url")

        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(
            base_url=base_url.rstrip("/"),
            api_key=api_key or "not-needed",
        )
        self._chat_model: str = model or self.DEFAULT_MODEL

    # ── LLMBackend ─────────────────────────────────────────────────────────

    @property
    def model_name(self) -> str:
        """The model identifier currently in use (e.g. ``"gpt-4o"``)."""
        return self._chat_model

    @property
    def provider_name(self) -> str:
        """Return the registry key for this backend."""
        return "openai_like"

    async def _chat(
        self,
        messages: list[dict],
        cache_config: PromptCachingConfig | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        """Send a chat completion request.

        Supported kwargs: ``temperature``, ``max_tokens``, ``top_p``,
        ``frequency_penalty``, ``presence_penalty``, ``stop``, ``model``.
        """
        model = kwargs.pop("model", self._chat_model)
        temperature = kwargs.pop("temperature", 0.0)

        last_exception: Exception | None = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                start = time.monotonic()
                response = await self._client.chat.completions.create(
                    model=model,
                    messages=messages,  # type: ignore[arg-type]
                    temperature=temperature,
                    **kwargs,
                )
                elapsed = time.monotonic() - start

                if not response.choices:
                    logger.error(
                        "llm.empty_choices",
                        extra={"provider": "openai_like", "model": model},
                    )
                    raise ExternalServiceError(
                        message=(
                            f"OpenAI-like backend returned no choices for model {model}"
                        ),
                        detail={"provider": "openai_like", "model": model},
                    )
                choice = response.choices[0]
                content = choice.message.content
                if content is None:
                    if (
                        choice.message.tool_calls
                        and choice.message.tool_calls[0].function
                        and choice.message.tool_calls[0].function.arguments
                    ):
                        tool_call = choice.message.tool_calls[0]
                        content = tool_call.function.arguments
                        logger.info(
                            "llm.tool_call_extracted",
                            extra={
                                "function": tool_call.function.name,
                                "model": model,
                                "tool_calls_count": len(choice.message.tool_calls),
                                "args_length": len(tool_call.function.arguments),
                            },
                        )
                    else:
                        raise ValueError(
                            "OpenAI-like response content is None "
                            "and no tool calls present"
                        )
                usage_data = response.usage
                usage = _parse_openai_usage(usage_data)

                logger.info(
                    "llm.chat_completed",
                    extra={
                        "provider": "openai_like",
                        "model": model,
                        "duration_ms": round(elapsed * 1000),
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                        "reasoning_tokens": usage.reasoning_tokens,
                        "cached_tokens": usage.cache_read_input_tokens,
                        "cache_write_tokens": usage.cache_creation_input_tokens,
                    },
                )

                return ChatResponse(content=content, model=model, usage=usage)

            except ExternalServiceError:
                # Guard failure (e.g. empty choices) is deterministic — retrying
                # cannot help, so fail fast instead of burning backoff retries.
                raise
            except Exception as exc:
                last_exception = exc
                # Retry on 429 (rate limit) or 5xx server errors.
                if hasattr(exc, "status_code") and exc.status_code in (
                    429,
                    500,
                    502,
                    503,
                ):
                    wait = 2**attempt  # exponential backoff: 2, 4, 8s
                    logger.warning(
                        "openai_like.retrying",
                        extra={
                            "attempt": attempt,
                            "status": getattr(exc, "status_code", None),
                            "wait_seconds": wait,
                        },
                    )
                    await asyncio.sleep(wait)
                    continue
                # Non-retryable error — raise immediately.
                logger.error(
                    "openai_like.chat_error",
                    extra={"error": str(exc), "model": model},
                )
                raise

        # All retries exhausted.
        logger.error(
            "openai_like.chat_retries_exhausted",
            extra={"model": model, "last_error": str(last_exception)},
        )
        raise RuntimeError(
            f"OpenAI-like chat failed after {self.MAX_RETRIES} retries: "
            f"{last_exception}"
        ) from last_exception


# ═══════════════════════════════════════════════════════════════════════════════
# Auto-registration with the global registry
# ═══════════════════════════════════════════════════════════════════════════════

LLMBackendRegistry.register("ollama", OllamaBackend)
LLMBackendRegistry.register("openai", OpenAIBackend)
LLMBackendRegistry.register("openai_like", OpenAILikeBackend)
LLMBackendRegistry.register("azure", AzureBackend)
LLMBackendRegistry.register("anthropic", AnthropicBackend)
