"""DeepSeek provider adapter over the OpenAI-compatible chat API.

Structural counterpart of ``packages/llm/llm-deepseek/src/{adapter,translate,sse}.ts``
targeting ``POST {base_url}/chat/completions`` with ``stream: true``, which is the
protocol ``docs/02-BACKEND-INTERFACES.md`` §3 specifies for the port.

Deviation: the TypeScript adapter speaks the Messages protocol (``/messages``,
``content_block_delta`` events, native thinking signatures, Files API uploads).
This port speaks the OpenAI SSE dialect — ``delta.content``,
``delta.reasoning_content``, ``delta.tool_calls[]``, a final ``usage`` object — so
image attachments, file uploads, request extensions, and replay signatures do not
exist here; those blocks project to their durable handle text in
:mod:`dsh.llm.translate`.
"""

from __future__ import annotations

import asyncio
import email.utils
import json
import math
import os
import re
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import httpx

from ..contracts.errors import HarnessError
from ..contracts.llm import (
    AbortedFinishReason,
    BlockEndChunk,
    BlockStartChunk,
    ErrorFinishReason,
    FinishChunk,
    FinishReason,
    GenerateOptions,
    LlmFailure,
    LlmModelContext,
    LlmModelInfo,
    LlmModelReasoningInfo,
    LlmReasoningEffortInfo,
    LlmResolvedModelInfo,
    MaxTokensFinishReason,
    ReasoningDeltaChunk,
    StopFinishReason,
    StreamChunk,
    TextDeltaChunk,
    ToolCallDeltaChunk,
    ToolCallsFinishReason,
    TokenUsage,
    UsageChunk,
)
from ..contracts.messages import ReasoningBlock, TextBlock, ToolCallBlock
from .abort import is_aborted, signal_of, wait_aborted
from .schema_wire import to_openai_parameters
from .sse import SseParser
from .translate import ImageResolver, translate

__all__ = ["DEFAULT_BASE_URL", "DEFAULT_MODELS", "DeepSeekAdapter"]

DEFAULT_BASE_URL = "https://api.deepseek.com"
"""Public chat-completions root used when no endpoint is configured."""

BASE_URL_ENV = "DEEPSEEK_BASE_URL"
"""Environment variable overriding the endpoint."""

API_KEY_ENV = "DEEPSEEK_API_KEY"
"""Environment variable naming the bearer credential."""

_ALLOWED_REASONING_EFFORTS: tuple[str, ...] = ("off", "low", "high", "max")

_REASONING_EFFORTS: list[LlmReasoningEffortInfo] = [
    LlmReasoningEffortInfo(
        id="off",
        name="Off",
        description="Use for simple tasks that do not need reasoning.",
    ),
    LlmReasoningEffortInfo(
        id="low",
        name="Low",
        description="Prefer for routine or latency-sensitive tasks.",
    ),
    LlmReasoningEffortInfo(
        id="high",
        name="High",
        description="The default balance for most tasks.",
    ),
    LlmReasoningEffortInfo(
        id="max",
        name="Max",
        description="Reserve for the hardest quality-first tasks.",
    ),
]

_OFF_ONLY_REASONING_EFFORTS: list[LlmReasoningEffortInfo] = [_REASONING_EFFORTS[0]]

DEFAULT_MODELS: list[dict[str, Any]] = [
    {
        "id": "deepseek-flash",
        "name": "DeepSeek-V4.1-Flash",
        "description": "General chat, coding, and tool-calling model with a 1M-token context window.",
        "contextWindow": 1_048_576,
        "defaultMaxTokens": 8_192,
        "inputModalities": ["text", "image"],
        "systemPromptUpdate": "in-history",
        "toolUpdate": "addition-only",
    },
    {
        "id": "deepseek-v4-pro",
        "name": "DeepSeek-V4-Pro",
        "description": "Higher-effort reasoning model with a 1M-token context window.",
        "contextWindow": 1_048_576,
        "defaultMaxTokens": 8_192,
    },
    {
        "id": "deepseek-chat",
        "name": "DeepSeek Chat (legacy alias)",
        "description": "Retired alias still routed by the API; kept so existing sessions keep resolving.",
        "contextWindow": 131_072,
        "defaultMaxTokens": 8_192,
    },
    {
        "id": "deepseek-reasoner",
        "name": "DeepSeek Reasoner (legacy alias)",
        "description": "Retired thinking-model alias; kept so existing sessions keep resolving.",
        "contextWindow": 131_072,
        "defaultMaxTokens": 8_192,
    },
]
"""Advisory model catalogue, mirroring ``GET /models``; deployments may pass their own."""


def _status_code(status: int) -> str:
    """Map one HTTP status onto a stable failure code.

    :param status: observed HTTP status.
    :returns: the routable failure code.
    """
    if status in (401, 403):
        return "AUTH"
    if status == 402:
        return "INSUFFICIENT_QUOTA"
    if status == 404:
        return "NOT_FOUND"
    if status == 408:
        return "TIMEOUT"
    if status == 429:
        return "RATE_LIMIT"
    if 500 <= status <= 599:
        return "PROVIDER_ERROR"
    return "HTTP_ERROR"


_CONTEXT_OVERFLOW_MARKERS = (
    "maximum context length",
    "context_length_exceeded",
    "context length exceeded",
    "context window",
    "too many tokens",
    "input is too long",
    "prompt is too long",
    "exceeds the maximum",
    "exceeded model token limit",
)

_QUOTA_MARKERS = (
    "insufficient balance",
    "insufficient_quota",
    "insufficient quota",
    "quota exceeded",
)


_NUMERIC_RETRY_AFTER_RE = re.compile(r"^\d+(?:\.\d+)?$")


def _retry_after_ms(headers: httpx.Headers | None) -> int | None:
    """Parse ``Retry-After`` header (numeric seconds or HTTP-date) into positive ms.

    Mirrors ``packages/llm/llm-deepseek/src/transport.ts:retryAfterMs``.
    """
    if headers is None:
        return None
    raw = headers.get("retry-after")
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if _NUMERIC_RETRY_AFTER_RE.match(text):
        delay_ms = float(text) * 1000.0
    else:
        try:
            dt = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delay_ms = (dt - datetime.now(timezone.utc)).total_seconds() * 1000.0
    if not math.isfinite(delay_ms) or delay_ms <= 0:
        return None
    return max(1, int(round(delay_ms)))


def _request_id_of(headers: httpx.Headers | None) -> str | None:
    """Extract provider request id from HTTP response headers."""
    if headers is None:
        return None
    for name in ("request-id", "x-request-id", "x-deepseek-request-id"):
        value = headers.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _http_error_details(response: httpx.Response) -> dict[str, Any]:
    """Collect status, Retry-After, and provider request id from a failed response."""
    details: dict[str, Any] = {"status": response.status_code}
    retry_after = _retry_after_ms(response.headers)
    if retry_after is not None:
        details["providerRetryAfterMs"] = retry_after
    req_id = _request_id_of(response.headers)
    if req_id is not None:
        details["requestId"] = req_id
    return details


def _classify_error(status: int | None, message: str, raw_body: str = "") -> str:
    """Classify a provider error into a stable harness failure code.

    Inspects both the HTTP status and structured error text/code so context
    overflow, quota, rate-limit, and overloaded/server failures route accurately.

    :param status: HTTP status when available.
    :param message: extracted provider error message.
    :param raw_body: raw error body for secondary code matching.
    :returns: the routable failure code.
    """
    haystack = f"{message}\n{raw_body}".lower()
    if any(marker in haystack for marker in _CONTEXT_OVERFLOW_MARKERS):
        return "CONTEXT_WINDOW_EXCEEDED"
    if any(marker in haystack for marker in _QUOTA_MARKERS):
        return "INSUFFICIENT_QUOTA"
    if "rate_limit_error" in haystack:
        return "RATE_LIMIT"
    if "overloaded_error" in haystack or "api_error" in haystack:
        return "SERVER"
    if status is not None:
        return _status_code(status)
    return "PROVIDER_ERROR"


def _finish_reason(raw: Any) -> FinishReason | None:
    """Map one provider ``finish_reason`` onto the harness vocabulary.

    :param raw: the provider value; ``None`` until the stream settles.
    :returns: the mapped reason, ``None`` while generation continues, and an
        ``error`` reason for refusal or unsupported values.
    """
    if raw is None:
        return None
    if raw in ("stop", "eos"):
        return StopFinishReason()
    if raw in ("tool_calls", "function_call"):
        return ToolCallsFinishReason()
    if raw in ("length", "max_tokens"):
        return MaxTokensFinishReason()
    if raw in ("content_filter", "refusal"):
        return ErrorFinishReason(
            failure=LlmFailure(
                message="DeepSeek refused to answer under its content safety review",
                code="CONTENT_REFUSED",
            )
        )
    return ErrorFinishReason(
        failure=LlmFailure(message=f"unsupported finish_reason {raw!r}", code="UNSUPPORTED_STOP_REASON")
    )


def _opt_nonneg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _usage_of(raw: Any) -> TokenUsage | None:
    """Project one provider usage object onto disjoint harness token counts.

    Counts are disjoint: ``inputTokens`` excludes both ``cacheReadTokens`` and
    ``cacheWriteTokens``, and ``totalTokens`` is their sum plus ``outputTokens``.

    :param raw: the provider ``usage`` object.
    :returns: the accounting record, or ``None`` when the provider sent none.
    """
    if not isinstance(raw, dict):
        return None
    prompt_details = raw.get("prompt_tokens_details")
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    comp_details = raw.get("completion_tokens_details")
    comp_details = comp_details if isinstance(comp_details, dict) else {}

    cache_read = (
        _opt_nonneg_int(raw.get("prompt_cache_hit_tokens"))
        if raw.get("prompt_cache_hit_tokens") is not None
        else _opt_nonneg_int(raw.get("cache_read_input_tokens"))
        if raw.get("cache_read_input_tokens") is not None
        else _opt_nonneg_int(prompt_details.get("cached_tokens"))
    )
    cache_write = (
        _opt_nonneg_int(raw.get("cache_creation_input_tokens"))
        if raw.get("cache_creation_input_tokens") is not None
        else _opt_nonneg_int(raw.get("prompt_cache_write_tokens"))
        if raw.get("prompt_cache_write_tokens") is not None
        else _opt_nonneg_int(prompt_details.get("cache_write_tokens"))
        if prompt_details.get("cache_write_tokens") is not None
        else _opt_nonneg_int(prompt_details.get("cache_creation_tokens"))
        if prompt_details.get("cache_creation_tokens") is not None
        else _opt_nonneg_int(prompt_details.get("cache_creation_input_tokens"))
    )
    reasoning = _opt_nonneg_int(comp_details.get("reasoning_tokens"))

    if "prompt_tokens" in raw:
        prompt = int(raw.get("prompt_tokens") or 0)
        completion = int(raw.get("completion_tokens") or raw.get("output_tokens") or 0)
        cached_total = (cache_read or 0) + (cache_write or 0)
        input_tokens = max(prompt - cached_total, 0)
        default_total = prompt + completion
    else:
        input_tokens = int(raw.get("input_tokens") or 0)
        completion = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
        default_total = input_tokens + completion + (cache_read or 0) + (cache_write or 0)

    explicit_total = _opt_nonneg_int(raw.get("total_tokens"))
    total_tokens = explicit_total if explicit_total is not None else default_total
    return TokenUsage(
        inputTokens=input_tokens,
        outputTokens=completion,
        totalTokens=total_tokens,
        cacheReadTokens=cache_read,
        cacheWriteTokens=cache_write,
        reasoningTokens=reasoning,
    )


class _Blocks:
    """Block bookkeeping for one OpenAI stream."""

    def __init__(self) -> None:
        self.reasoning_index: int | None = None
        self.reasoning_parts: list[str] = []
        self.text_index: int | None = None
        self.text_parts: list[str] = []
        self.tool_blocks: dict[int, int] = {}
        self.tool_parts: dict[int, list[str]] = {}
        self.tool_ids: dict[int, str] = {}
        self.tool_names: dict[int, str] = {}
        self.usage: TokenUsage | None = None
        self.reason: FinishReason | None = None
        self.saw_done: bool = False
        self._next_index = 0

    def allocate(self) -> int:
        """Allocate the next stream block index.

        :returns: the allocated zero-based index.
        """
        index = self._next_index
        self._next_index += 1
        return index


def _image_prefix_count(lengths: list[int]) -> int:
    """Apply DSH's inline base64 budget in 20-image and 10 MiB quanta."""
    quantum = 10 << 20
    count = (max(0, len(lengths) - 600) + 19) // 20 * 20
    excess = max(0, sum(lengths) - (20 << 20))
    target = (excess + quantum - 1) // quantum * quantum
    removed = 0
    for index, length in enumerate(lengths):
        if index >= count and (not target or removed > target):
            return index
        removed += length
    return len(lengths)


class DeepSeekAdapter:
    """DeepSeek chat-completions backend for one provider route."""

    provider = "deepseek"
    name = "DeepSeek"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        models: list[dict[str, Any]] | None = None,
        timeout_ms: int = 120_000,
        max_tokens: int | None = None,
        client: httpx.AsyncClient | None = None,
        image_resolver: ImageResolver | None = None,
        default_thinking: str | None = None,
        default_reasoning_effort: str | None = None,
    ) -> None:
        """Build one adapter.

        :param api_key: bearer credential; defaults to ``$DEEPSEEK_API_KEY``.
        :param base_url: endpoint root; defaults to ``$DEEPSEEK_BASE_URL`` then
            :data:`DEFAULT_BASE_URL`.
        :param models: advisory catalogue entries overriding :data:`DEFAULT_MODELS`.
        :param timeout_ms: per-request read timeout in milliseconds.
        :param max_tokens: default output cap when a request names none.
        :param client: injected HTTP client, for tests and host adapters.
        :param image_resolver: optional attachment resolver returning base64 or data URLs.
        :param default_thinking: deployment thinking policy (``"enabled"`` or ``"disabled"``).
        :param default_reasoning_effort: default effort (``"off"``/``"low"``/``"high"``/``"max"``).
        """
        if default_thinking not in (None, "enabled", "disabled"):
            raise ValueError(f'llm-deepseek: thinking must be "enabled" or "disabled", got {default_thinking!r}')
        if default_reasoning_effort is not None and default_reasoning_effort not in _ALLOWED_REASONING_EFFORTS:
            raise ValueError(
                f"llm-deepseek: unsupported default reasoningEffort {default_reasoning_effort!r}"
            )
        if default_thinking == "disabled" and default_reasoning_effort not in (None, "off"):
            raise ValueError('llm-deepseek: only reasoningEffort "off" can be configured when thinking is disabled')
        self._api_key = api_key if api_key is not None else os.environ.get(API_KEY_ENV)
        self._base_url = (base_url or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")
        self._models = models if models is not None else DEFAULT_MODELS
        self._timeout_ms = timeout_ms
        self._max_tokens = max_tokens
        self._client = client
        self._image_resolver = image_resolver
        self._default_thinking = default_thinking
        self._default_reasoning_effort = default_reasoning_effort

    def set_image_resolver(self, resolver: ImageResolver | None) -> None:
        """Attach or replace the attachment-store image resolver for multimodal requests."""
        self._image_resolver = resolver

    # -- catalogue --------------------------------------------------------

    @property
    def available(self) -> bool:
        """Whether a credential is configured for this route.

        :returns: ``True`` when a non-empty API key is present.
        """
        return bool(self._api_key)

    @property
    def api_key(self) -> str | None:
        """The bearer credential currently used for outbound requests."""
        return self._api_key

    @api_key.setter
    def api_key(self, value: str | None) -> None:
        self._api_key = value if (isinstance(value, str) and value.strip()) else None

    def set_api_key(self, value: str | None) -> None:
        """Replace or clear the bearer credential at runtime without restart.

        :param value: new API key, or ``None``/empty string to clear it.
        """
        self.api_key = value

    @property
    def base_url(self) -> str:
        """The API endpoint root currently targeted by this adapter."""
        return self._base_url

    def set_base_url(self, value: str | None) -> None:
        """Update the endpoint root at runtime without restart.

        :param value: new base URL, or ``None`` to restore the default root.
        """
        resolved = value or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL
        self._base_url = resolved.rstrip("/")

    def provider_info(self, provider: str) -> dict[str, Any]:
        """Describe this adapter's route.

        :param provider: the registered route id.
        :returns: detached display metadata.
        """
        return {"id": provider, "name": self.name}

    def list_models(self) -> list[LlmModelInfo]:
        """List the advisory model catalogue.

        :returns: one entry per configured model, in configuration order.
        """
        return [
            LlmModelInfo(
                provider=self.provider,
                id=str(entry["id"]),
                name=str(entry.get("name") or entry["id"]),
                description=entry.get("description"),
                inputModalities=entry.get("inputModalities") or ["text"],
            )
            for entry in self._models
        ]

    def _reasoning_info(self) -> LlmModelReasoningInfo:
        """Build adapter-owned reasoning metadata matching 0.2.2-rc.5 ``model-info.ts``."""
        if self._default_thinking == "disabled":
            return LlmModelReasoningInfo(efforts=list(_OFF_ONLY_REASONING_EFFORTS), defaultEffort="off")
        default_effort = self._default_reasoning_effort or "high"
        return LlmModelReasoningInfo(efforts=list(_REASONING_EFFORTS), defaultEffort=default_effort)

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        """Resolve exact-route metadata.

        :param provider: the registered route id.
        :param model: exact model id.
        :returns: identity plus context, default output limits, capabilities, and reasoning metadata.
        """
        reasoning = self._reasoning_info()
        for entry in self._models:
            if entry["id"] != model:
                continue
            context_window = entry.get("contextWindow")
            default_max = entry.get("defaultMaxTokens")
            return LlmResolvedModelInfo(
                provider=provider,
                id=model,
                name=str(entry.get("name") or model),
                description=entry.get("description"),
                inputModalities=entry.get("inputModalities") or ["text"],
                context=LlmModelContext(contextWindow=int(context_window)) if context_window else None,
                defaultMaxTokens=int(default_max) if default_max else self._max_tokens,
                reasoning=reasoning,
                systemPromptUpdate=entry.get("systemPromptUpdate"),
                toolUpdate=entry.get("toolUpdate"),
            )
        return LlmResolvedModelInfo(
            provider=provider,
            id=model,
            name=model,
            defaultMaxTokens=self._max_tokens,
            reasoning=reasoning,
        )

    # -- streaming --------------------------------------------------------

    def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        """Stream one chat-completions call.

        :param options: the fully assembled request.
        :returns: the chunk stream, ending in a terminal ``finish`` chunk.
        """
        return self._generate(options)

    def _resolve_reasoning_effort(self, options: GenerateOptions) -> str:
        """Resolve and validate ``reasoningEffort`` matching 0.2.2-rc.5 ``serialize.ts:147-150``."""
        default_effort = (
            self._default_reasoning_effort
            if self._default_reasoning_effort is not None
            else ("off" if self._default_thinking == "disabled" else "high")
        )
        effort = options.reasoningEffort if options.reasoningEffort is not None else default_effort
        if effort not in _ALLOWED_REASONING_EFFORTS or (self._default_thinking == "disabled" and effort != "off"):
            raise HarnessError(
                f"DeepSeek Messages does not support reasoning effort {effort}",
                "UNSUPPORTED_REASONING_EFFORT",
            )
        return effort

    def _request_body(self, options: GenerateOptions) -> dict[str, Any]:
        """Build the JSON body for one request.

        Mirrors 0.2.2-rc.5 ``packages/llm/llm-deepseek/src/serialize.ts`` for
        model-capability-aware system prompt updates, tool-call pairing
        validation, and ``thinking`` / ``output_config.effort`` serialization.

        :param options: the fully assembled request.
        :returns: the request payload.
        """
        model_entry = next((entry for entry in self._models if entry.get("id") == options.model), None)
        system_prompt_update = model_entry.get("systemPromptUpdate") if isinstance(model_entry, dict) else None
        effort = self._resolve_reasoning_effort(options)
        body: dict[str, Any] = {
            "model": options.model,
            "messages": translate(
                options,
                image_resolver=self._image_resolver,
                system_prompt_update=system_prompt_update,
            ),
            "stream": True,
            "stream_options": {"include_usage": True},
            "thinking": {"type": "disabled" if effort == "off" else "enabled"},
        }
        lengths = []
        for message in body["messages"]:
            if isinstance(message.get("content"), list):
                for part in message["content"]:
                    if part.get("type") == "image_url":
                        url = part["image_url"]["url"]
                        lengths.append(len(url) - url.find(",") - 1)
        count = _image_prefix_count(lengths)
        if count:
            raise HarnessError("DeepSeek inline image budget exceeded", "IMAGE_OFFLOAD_REQUIRED",
                               details={"offloadImages": count})
        if effort != "off":
            body["output_config"] = {"effort": effort}
        if options.maxTokens is not None:
            body["max_tokens"] = options.maxTokens
        elif self._max_tokens is not None:
            body["max_tokens"] = self._max_tokens
        if options.temperature is not None:
            body["temperature"] = options.temperature
        if options.stop:
            body["stop"] = list(options.stop)
        if options.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": to_openai_parameters(tool.parameters),
                    },
                }
                for tool in options.tools
            ]
            body["tool_choice"] = "auto"
        return body

    def _url(self) -> str:
        """Resolve the chat-completions endpoint of the configured root.

        :returns: the absolute request URL.
        """
        if self._base_url.endswith("/chat/completions"):
            return self._base_url
        return f"{self._base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        """Build the request headers.

        :returns: JSON and authorization headers.
        """
        return {
            "authorization": f"Bearer {self._api_key}",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }

    async def _generate(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        """Stream one request, translating SSE frames into harness chunks.

        :param options: the fully assembled request.
        :returns: the chunk stream.
        :raises HarnessError: ``MISSING_CREDENTIAL`` without a key, or a coded
            transport/provider failure that :class:`~dsh.llm.runtime.LlmRuntime`
            normalizes into a terminal finish chunk.
        """
        if not self._api_key:
            raise HarnessError(
                f'llm-deepseek: no credential for provider route "{options.provider}"',
                "MISSING_CREDENTIAL",
            )
        signal = signal_of(options)
        if is_aborted(signal):
            yield FinishChunk(
                reason=AbortedFinishReason(failure=LlmFailure(message="request aborted", code="ABORTED"))
            )
            return

        client = self._client or httpx.AsyncClient(timeout=self._timeout_ms / 1000)
        owned = self._client is None
        blocks = _Blocks()
        try:
            async with client.stream(
                "POST", self._url(), json=self._request_body(options), headers=self._headers()
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    message = _error_message(body)
                    raise HarnessError(
                        f"DeepSeek returned HTTP {response.status_code}: {message}",
                        _classify_error(response.status_code, message, body),
                        details=_http_error_details(response),
                    )
                watcher = asyncio.create_task(_close_on_abort(signal, response))
                sse = SseParser()
                try:
                    async for line in response.aiter_lines():
                        if is_aborted(signal):
                            yield FinishChunk(
                                reason=AbortedFinishReason(
                                    failure=LlmFailure(message="request aborted", code="ABORTED")
                                )
                            )
                            return
                        event = sse.feed_line(line)
                        if event is None:
                            continue
                        payload = event.data.strip()
                        if payload == "[DONE]":
                            blocks.saw_done = True
                            break
                        try:
                            frame = json.loads(payload)
                        except ValueError as error:
                            raise HarnessError("DeepSeek SSE contains invalid JSON", "MALFORMED_RESPONSE") from error
                        if not isinstance(frame, dict):
                            raise HarnessError("DeepSeek SSE event must be a JSON object", "MALFORMED_RESPONSE")
                        for chunk in _translate_frame(frame, blocks):
                            yield chunk
                finally:
                    watcher.cancel()
        except httpx.HTTPError as error:
            raise HarnessError(f"DeepSeek transport failed: {error}", "TRANSPORT") from error
        finally:
            if owned:
                await client.aclose()

        for chunk in _settle(blocks):
            yield chunk


def _error_message(text: str) -> str:
    """Extract the provider error message from a failure body.

    :param text: raw response body.
    :returns: the provider message, or the trimmed body.
    """
    try:
        parsed = json.loads(text)
    except ValueError:
        return text.strip()[:2000] or "(empty body)"
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
        if isinstance(parsed.get("message"), str):
            return parsed["message"]
    return text.strip()[:2000] or "(empty body)"


async def _close_on_abort(signal: Any, response: httpx.Response) -> None:
    """Close one response as soon as the caller cancels.

    :param signal: the caller's cancellation handle.
    :param response: the open streaming response.
    """
    if signal is None:
        return
    await wait_aborted(signal)
    await response.aclose()


def _translate_frame(frame: dict[str, Any], blocks: _Blocks) -> list[StreamChunk]:
    """Translate one decoded SSE frame into chunks.

    :param frame: the decoded JSON frame.
    :param blocks: block bookkeeping for this stream.
    :returns: the chunks this frame contributes.
    :raises HarnessError: when the frame itself reports a provider error.
    """
    emitted: list[StreamChunk] = []
    if isinstance(frame.get("error"), dict):
        error = frame["error"]
        message = str(error.get("message") or "DeepSeek stream error")
        raw_code = str(error.get("code") or error.get("type") or "")
        raise HarnessError(message, _classify_error(None, message, raw_code))

    choices = frame.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    delta = choice.get("delta") if choice is not None else None
    if isinstance(delta, dict):
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            if blocks.reasoning_index is None:
                blocks.reasoning_index = blocks.allocate()
                emitted.append(BlockStartChunk(index=blocks.reasoning_index, blockType="reasoning"))
            blocks.reasoning_parts.append(reasoning)
            emitted.append(ReasoningDeltaChunk(index=blocks.reasoning_index, text=reasoning))
        content = delta.get("content")
        if isinstance(content, str) and content:
            if blocks.text_index is None:
                blocks.text_index = blocks.allocate()
                emitted.append(BlockStartChunk(index=blocks.text_index, blockType="text"))
            blocks.text_parts.append(content)
            emitted.append(TextDeltaChunk(index=blocks.text_index, text=content))
        calls = delta.get("tool_calls")
        if isinstance(calls, list):
            for raw_call in calls:
                if not isinstance(raw_call, dict):
                    continue
                position = raw_call.get("index")
                position = position if isinstance(position, int) else 0
                if position not in blocks.tool_blocks:
                    blocks.tool_blocks[position] = blocks.allocate()
                    blocks.tool_parts[position] = []
                    blocks.tool_ids[position] = ""
                    blocks.tool_names[position] = ""
                    emitted.append(
                        BlockStartChunk(index=blocks.tool_blocks[position], blockType="tool-call")
                    )
                function = raw_call.get("function")
                name = function.get("name") if isinstance(function, dict) else None
                arguments = function.get("arguments") if isinstance(function, dict) else None
                call_id = raw_call.get("id")
                if isinstance(call_id, str) and call_id:
                    blocks.tool_ids[position] = call_id
                if isinstance(name, str) and name:
                    blocks.tool_names[position] = name
                fragment = arguments if isinstance(arguments, str) else ""
                blocks.tool_parts[position].append(fragment)
                index = blocks.tool_blocks[position]
                emitted.append(
                    ToolCallDeltaChunk(
                        index=index,
                        id=blocks.tool_ids[position] or f"call-{index}",
                        name=blocks.tool_names[position] or None,
                        argumentsDelta=fragment,
                    )
                )
    reason = _finish_reason(choice.get("finish_reason") if choice is not None else None)
    if reason is not None:
        blocks.reason = reason
    usage = _usage_of(frame.get("usage"))
    if usage is not None:
        blocks.usage = usage
    return emitted


def _validate_tool_arguments(arguments: str, *, provider_label: str = "DeepSeek") -> LlmFailure | None:
    """Verify one completed tool-call arguments string is a JSON object.

    Mirrors ``packages/llm/llm-deepseek/src/translate.ts:166-173``: malformed
    or non-object provider tool input is rejected as ``MALFORMED_RESPONSE``
    before committing an assistant message.
    """
    try:
        parsed = json.loads(arguments)
    except ValueError:
        return LlmFailure(
            message=f"{provider_label} stream: tool input is invalid JSON",
            code="MALFORMED_RESPONSE",
        )
    if not isinstance(parsed, dict):
        return LlmFailure(
            message=f"{provider_label} expected a JSON object for tool input",
            code="MALFORMED_RESPONSE",
        )
    return None


def _settle(blocks: _Blocks) -> list[StreamChunk]:
    """Close open blocks and emit usage plus the terminal finish chunk.

    Mirrors ``packages/llm/llm-deepseek/src/translate.ts``:
    - If the stream ended before ``[DONE]`` or without any provider stop reason,
      fails with ``STREAM_CLOSED`` without fabricating ``stop``.
    - If the provider stopped normally without emitting any content blocks,
      fails with ``EMPTY_RESPONSE``.
    - Unless the finish reason is ``max-tokens`` (truncated output) or an error,
      validates every tool-call arguments payload is a JSON object, failing with
      ``MALFORMED_RESPONSE`` before committing an assistant message.
    - On refusal/content-filter, closes blocks and emits billed usage before
      the ``CONTENT_REFUSED`` error finish.

    :param blocks: block bookkeeping for this stream.
    :returns: the closing chunks in stream order.
    """
    if not blocks.saw_done or blocks.reason is None:
        return [
            FinishChunk(
                reason=ErrorFinishReason(
                    failure=LlmFailure(
                        message="DeepSeek stream ended before [DONE]",
                        code="STREAM_CLOSED",
                    )
                )
            )
        ]

    has_content = (
        blocks.reasoning_index is not None
        or blocks.text_index is not None
        or bool(blocks.tool_blocks)
    )
    if isinstance(blocks.reason, StopFinishReason) and not has_content:
        emitted_empty: list[StreamChunk] = []
        if blocks.usage is not None:
            emitted_empty.append(UsageChunk(usage=blocks.usage))
        emitted_empty.append(
            FinishChunk(
                reason=ErrorFinishReason(
                    failure=LlmFailure(
                        message="DeepSeek returned no content",
                        code="EMPTY_RESPONSE",
                    )
                )
            )
        )
        return emitted_empty

    emitted: list[StreamChunk] = []
    if blocks.reasoning_index is not None:
        emitted.append(
            BlockEndChunk(
                index=blocks.reasoning_index,
                block=ReasoningBlock(text="".join(blocks.reasoning_parts)),
            )
        )
    if blocks.text_index is not None:
        emitted.append(
            BlockEndChunk(index=blocks.text_index, block=TextBlock(text="".join(blocks.text_parts)))
        )
    tool_args_list: list[str] = []
    for position, index in blocks.tool_blocks.items():
        raw_args = "".join(blocks.tool_parts.get(position, []))
        tool_args_list.append(raw_args)
        emitted.append(
            BlockEndChunk(
                index=index,
                block=ToolCallBlock(
                    id=blocks.tool_ids.get(position) or f"call-{index}",
                    name=blocks.tool_names.get(position) or "",
                    arguments=raw_args,
                ),
            )
        )

    if not isinstance(blocks.reason, (MaxTokensFinishReason, ErrorFinishReason)):
        for raw_args in tool_args_list:
            bad = _validate_tool_arguments(raw_args, provider_label="DeepSeek")
            if bad is not None:
                emitted.append(FinishChunk(reason=ErrorFinishReason(failure=bad)))
                return emitted

    if blocks.usage is not None:
        emitted.append(UsageChunk(usage=blocks.usage))
    emitted.append(FinishChunk(reason=blocks.reason))
    return emitted
