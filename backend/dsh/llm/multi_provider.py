"""Multi-provider LLM adapters (OpenAI-compatible, Anthropic Messages) and dynamic manager.

Counterpart of ``packages/llm/llm-pi-ai`` and DeepSeek Messages protocol extensions:

* :class:`OpenAICompatibleAdapter` — streams ``POST <base_url>/chat/completions``
  with ``reasoning_effort``, multimodal ``image_url`` data URLs, tool calls,
  runtime ``set_api_key``, and ``CONTEXT_WINDOW_EXCEEDED`` /
  ``INSUFFICIENT_QUOTA`` error classification.
* :class:`AnthropicAdapter` — streams ``POST <base_url>/v1/messages`` SSE
  (``message_start``, ``content_block_start``, ``content_block_delta`` for
  ``text_delta`` / ``thinking_delta`` / ``input_json_delta``,
  ``content_block_stop``, ``message_delta``, ``message_stop``) including
  ``cache_read_input_tokens`` and ``cache_creation_input_tokens`` accounting.
* :class:`MultiProviderManager` — dynamically registers and reloads user-defined
  provider profiles against :class:`~dsh.llm.runtime.LlmRuntime` using its
  ``register()`` disposers and resolves API keys from
  :class:`~dsh.credentials.store.CredentialStore`.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import TypeAdapter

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
    TokenUsage,
    ToolCallDeltaChunk,
    ToolCallsFinishReason,
    UsageChunk,
)
from ..contracts.messages import (
    AssistantMessage,
    ContentBlock,
    DeveloperMessage,
    FileBlock,
    ImageAttachmentRef,
    ImageBlock,
    Message,
    ReasoningBlock,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
    extract_text_content,
)
from .abort import is_aborted, signal_of, wait_aborted
from .deepseek import (
    DeepSeekAdapter,
    _classify_error,
    _error_message,
    _finish_reason as _openai_finish_reason,
    _http_error_details,
    _usage_of as _deepseek_usage_of,
    _validate_tool_arguments,
)
from .runtime import LlmRuntime
from .schema_wire import to_openai_parameters
from .sse import SseParser
from .translate import ImageResolver, file_handle_text, validate_tool_call_pairing

__all__ = [
    "ANTHROPIC_DEFAULT_BASE_URL",
    "ANTHROPIC_DEFAULT_VERSION",
    "AnthropicAdapter",
    "MultiProviderManager",
    "OpenAICompatibleAdapter",
    "ProviderProfile",
    "classify_provider_error",
]

ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_DEFAULT_VERSION = "2023-06-01"

_MESSAGE_ADAPTER: TypeAdapter[Message] = TypeAdapter(Message)
_THINKING_BUDGETS: dict[str, int] = {
    "low": 2_048,
    "medium": 8_192,
    "high": 16_384,
    "max": 32_768,
}


def classify_provider_error(status: int | None, message: str, raw_body: str = "") -> str:
    """Classify an HTTP status and error payload into a stable harness failure code.

    Detects ``CONTEXT_WINDOW_EXCEEDED`` and ``INSUFFICIENT_QUOTA`` across
    OpenAI, DeepSeek, and Anthropic error formats before falling back to
    HTTP status routing.
    """
    return _classify_error(status, message, raw_body)


def _extract_image_base64(
    block: ImageBlock,
    image_resolver: Callable[[ImageAttachmentRef], str | None] | None = None,
) -> tuple[str, str] | None:
    """Extract ``(media_type, base64_data)`` from an :class:`ImageBlock` if available."""
    if block.offloaded:
        return None
    media_type = block.attachment.mediaType or getattr(block, "mediaType", None) or "image/png"
    raw_data = getattr(block, "data", None) or getattr(block.attachment, "data", None)
    if not raw_data and image_resolver is not None:
        raw_data = image_resolver(block.attachment)
    if not isinstance(raw_data, str) or not raw_data:
        return None
    if raw_data.startswith("data:"):
        # Strip data URL prefix so callers get consistent raw base64.
        header, _, payload = raw_data.partition(",")
        if ";base64" in header and payload:
            detected = header[5:].split(";", 1)[0]
            return detected or media_type, payload
    return media_type, raw_data


def _image_fallback_text(block: ImageBlock) -> str:
    ref = block.attachment
    label = ref.name or ref.attachmentId
    return f"[image: {label} ({ref.mediaType}, {ref.width}x{ref.height})]"


def _coerce_message(candidate: Any) -> Message:
    if isinstance(candidate, dict):
        return _MESSAGE_ADAPTER.validate_python(candidate)
    return candidate


def _parse_tool_json(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _normalize_tool_arguments(raw: str) -> str:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return "{}"
    return raw if isinstance(parsed, dict) else "{}"


def _build_reasoning_info(entry: dict[str, Any]) -> LlmModelReasoningInfo | None:
    raw = entry.get("reasoning")
    if isinstance(raw, dict):
        efforts = [
            LlmReasoningEffortInfo(
                id=str(item["id"]),
                name=str(item.get("name") or item["id"]),
                description=item.get("description"),
            )
            for item in (raw.get("efforts") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        if efforts:
            return LlmModelReasoningInfo(efforts=efforts, defaultEffort=raw.get("defaultEffort"))
    efforts_list = entry.get("reasoningEfforts")
    if isinstance(efforts_list, list) and efforts_list:
        efforts = [LlmReasoningEffortInfo(id=str(val), name=str(val).capitalize()) for val in efforts_list]
        return LlmModelReasoningInfo(efforts=efforts, defaultEffort=entry.get("defaultReasoningEffort"))
    return None


def _list_models_from_entries(provider: str, entries: Sequence[dict[str, Any]]) -> list[LlmModelInfo]:
    result: list[LlmModelInfo] = []
    for entry in entries:
        model_id = str(entry["id"])
        result.append(
            LlmModelInfo(
                provider=provider,
                id=model_id,
                name=str(entry.get("name") or model_id),
                description=entry.get("description"),
                inputModalities=list(entry["inputModalities"]) if entry.get("inputModalities") else ["text"],
            )
        )
    return result


def _resolve_model_from_entries(
    provider: str,
    model: str,
    entries: Sequence[dict[str, Any]],
    default_max_tokens: int | None,
) -> LlmResolvedModelInfo:
    for entry in entries:
        if entry.get("id") != model:
            continue
        ctx_win = entry.get("contextWindow")
        def_max = entry.get("defaultMaxTokens")
        return LlmResolvedModelInfo(
            provider=provider,
            id=model,
            name=str(entry.get("name") or model),
            description=entry.get("description"),
            inputModalities=list(entry["inputModalities"]) if entry.get("inputModalities") else ["text"],
            context=LlmModelContext(contextWindow=int(ctx_win)) if ctx_win else None,
            defaultMaxTokens=int(def_max) if def_max else default_max_tokens,
            reasoning=_build_reasoning_info(entry),
        )
    return LlmResolvedModelInfo(provider=provider, id=model, name=model, defaultMaxTokens=default_max_tokens)


async def _close_on_abort(signal: Any, response: httpx.Response) -> None:
    if signal is None:
        return
    await wait_aborted(signal)
    await response.aclose()


# ---------------------------------------------------------------------------
# OpenAI-compatible adapter
# ---------------------------------------------------------------------------


def _openai_user_content(
    blocks: Sequence[ContentBlock],
    image_resolver: Callable[[ImageAttachmentRef], str | None] | None,
) -> str | list[dict[str, Any]] | None:
    if not any(isinstance(b, (ImageBlock, FileBlock)) for b in blocks):
        text = extract_text_content(list(blocks), separator="\n", trim=True)
        return text if text != "" else None

    parts: list[dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            if block.text != "":
                parts.append({"type": "text", "text": block.text})
        elif isinstance(block, FileBlock):
            parts.append({"type": "text", "text": file_handle_text(block)})
        elif isinstance(block, ImageBlock):
            extracted = _extract_image_base64(block, image_resolver)
            if extracted is not None:
                media_type, b64 = extracted
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{media_type};base64,{b64}"},
                    }
                )
            else:
                parts.append({"type": "text", "text": _image_fallback_text(block)})
    return parts if parts else None


def _translate_openai_messages(
    options: GenerateOptions,
    image_resolver: Callable[[ImageAttachmentRef], str | None] | None = None,
    *,
    system_prompt_update: str | None = None,
) -> list[dict[str, Any]]:
    in_history = system_prompt_update == "in-history"
    projected: list[dict[str, Any]] = []
    history_system: str | None = None
    system_updates: list[dict[str, Any]] = []

    def flush_system_updates() -> None:
        if not system_updates:
            return
        if not projected or projected[-1].get("role") not in ("user", "tool"):
            raise HarnessError(
                "system update requires a preceding user or tool-result turn",
                "UNSUPPORTED_CONTENT",
            )
        projected.extend(system_updates)
        system_updates.clear()

    for candidate in options.messages or []:
        message = _coerce_message(candidate)
        if isinstance(message, SystemMessage):
            if any(not isinstance(block, TextBlock) for block in message.content):
                raise HarnessError("non-text system message is unsupported", "UNSUPPORTED_CONTENT")
            text = "".join(block.text for block in message.content)
            if in_history and projected:
                if text == "":
                    raise HarnessError("empty in-history system update is unsupported", "UNSUPPORTED_CONTENT")
                system_updates.append({"role": "system", "content": text})
            else:
                history_system = text
        elif isinstance(message, DeveloperMessage):
            text = extract_text_content(message.content, separator="\n\n", trim=True)
            if text:
                system_updates.append({"role": "system", "content": text})
        elif isinstance(message, UserMessage):
            content = _openai_user_content(message.content, image_resolver)
            if content is not None:
                projected.append({"role": "user", "content": content})
        elif isinstance(message, AssistantMessage):
            texts: list[str] = []
            calls: list[dict[str, Any]] = []
            for block in message.content:
                if isinstance(block, TextBlock) and block.text != "":
                    texts.append(block.text)
                elif isinstance(block, ToolCallBlock):
                    calls.append(
                        {
                            "id": block.id,
                            "type": "function",
                            "function": {
                                "name": block.name,
                                "arguments": _normalize_tool_arguments(block.arguments),
                            },
                        }
                    )
            if texts or calls:
                flush_system_updates()
                wire: dict[str, Any] = {
                    "role": "assistant",
                    "content": "\n".join(texts) if texts else None,
                }
                if calls:
                    wire["tool_calls"] = calls
                projected.append(wire)
        elif isinstance(message, ToolResultMessage):
            content = _openai_user_content(message.content, image_resolver)
            if isinstance(content, str):
                text = f"Error: {content}" if message.isError else content
                projected.append({"role": "tool", "tool_call_id": message.toolCallId, "content": text})
            elif isinstance(content, list):
                if message.isError:
                    content = [{"type": "text", "text": "Error:"}] + content
                projected.append({"role": "tool", "tool_call_id": message.toolCallId, "content": content})
            else:
                text = "Error: tool call failed" if message.isError else ""
                projected.append({"role": "tool", "tool_call_id": message.toolCallId, "content": text})

    flush_system_updates()
    validate_tool_call_pairing(projected)

    leading_parts = [
        part
        for part in (
            options.system.strip() if isinstance(options.system, str) else "",
            history_system if history_system else "",
        )
        if part
    ]
    if leading_parts:
        projected.insert(0, {"role": "system", "content": "\n\n".join(leading_parts)})
    return projected


def _openai_usage_of(raw: Any) -> TokenUsage | None:
    return _deepseek_usage_of(raw)


class _OpenAIStreamState:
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
        idx = self._next_index
        self._next_index += 1
        return idx


class OpenAICompatibleAdapter:
    """OpenAI-compatible ``/chat/completions`` SSE adapter supporting reasoning and images.

    :param provider: registered route id (e.g. ``"openai"``, ``"openrouter"``).
    :param name: display name shown in catalogues.
    :param base_url: endpoint root (``/chat/completions`` is appended if absent).
    :param api_key: bearer token credential.
    :param models: model catalogue entries.
    :param timeout_ms: HTTP read timeout in milliseconds.
    :param max_tokens: fallback output token limit.
    :param extra_headers: optional additional HTTP headers.
    :param image_resolver: optional callback returning base64 bytes for off-payload images.
    :param client: optional injected ``httpx.AsyncClient`` for tests.
    """

    def __init__(
        self,
        provider: str,
        name: str,
        base_url: str,
        api_key: str | None = None,
        models: Sequence[dict[str, Any]] | None = None,
        *,
        timeout_ms: int = 120_000,
        max_tokens: int | None = None,
        extra_headers: dict[str, str] | None = None,
        image_resolver: Callable[[ImageAttachmentRef], str | None] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.provider = provider
        self.name = name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key if (isinstance(api_key, str) and api_key.strip()) else None
        self._models = [dict(m) for m in (models or [])]
        self._timeout_ms = timeout_ms
        self._max_tokens = max_tokens
        self._extra_headers = dict(extra_headers or {})
        self._image_resolver = image_resolver
        self._client = client

    @property
    def available(self) -> bool:
        return bool(self._api_key)

    @property
    def api_key(self) -> str | None:
        return self._api_key

    @api_key.setter
    def api_key(self, value: str | None) -> None:
        self._api_key = value if (isinstance(value, str) and value.strip()) else None

    def set_api_key(self, value: str | None) -> None:
        """Update or clear the bearer credential at runtime."""
        self.api_key = value

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url(self, value: str) -> None:
        self._base_url = value.rstrip("/")

    def provider_info(self, provider: str) -> dict[str, Any]:
        return {"id": provider, "name": self.name}

    def list_models(self) -> list[LlmModelInfo]:
        return _list_models_from_entries(self.provider, self._models)

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        return _resolve_model_from_entries(provider, model, self._models, self._max_tokens)

    def _url(self) -> str:
        if self._base_url.endswith("/chat/completions"):
            return self._base_url
        return f"{self._base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {
            "authorization": f"Bearer {self._api_key}",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        headers.update(self._extra_headers)
        return headers

    def build_request_body(self, options: GenerateOptions) -> dict[str, Any]:
        """Build the OpenAI chat-completions JSON request payload."""
        model_entry = next((entry for entry in self._models if entry.get("id") == options.model), None)
        spu = model_entry.get("systemPromptUpdate") if isinstance(model_entry, dict) else None
        body: dict[str, Any] = {
            "model": options.model,
            "messages": _translate_openai_messages(
                options,
                self._image_resolver,
                system_prompt_update=spu,
            ),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if options.reasoningEffort:
            body["reasoning_effort"] = options.reasoningEffort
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

    def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        return self._generate(options)

    async def _generate(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        if not self._api_key:
            raise HarnessError(
                f'{self.provider}: no credential configured for provider route "{options.provider}"',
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
        state = _OpenAIStreamState()
        try:
            async with client.stream(
                "POST",
                self._url(),
                json=self.build_request_body(options),
                headers=self._headers(),
            ) as response:
                if response.status_code >= 400:
                    raw_body = (await response.aread()).decode("utf-8", "replace")
                    message = _error_message(raw_body)
                    raise HarnessError(
                        f"{self.name} returned HTTP {response.status_code}: {message}",
                        classify_provider_error(response.status_code, message, raw_body),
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
                            state.saw_done = True
                            break
                        try:
                            frame = json.loads(payload)
                        except ValueError as error:
                            raise HarnessError(
                                f"{self.name} SSE contains invalid JSON", "MALFORMED_RESPONSE"
                            ) from error
                        if not isinstance(frame, dict):
                            raise HarnessError(
                                f"{self.name} SSE event must be a JSON object", "MALFORMED_RESPONSE"
                            )
                        for chunk in self._translate_frame(frame, state):
                            yield chunk
                finally:
                    watcher.cancel()
        except httpx.HTTPError as error:
            raise HarnessError(f"{self.name} transport failed: {error}", "TRANSPORT") from error
        finally:
            if owned:
                await client.aclose()

        for chunk in self._settle(state):
            yield chunk

    def _translate_frame(self, frame: dict[str, Any], state: _OpenAIStreamState) -> list[StreamChunk]:
        emitted: list[StreamChunk] = []
        if isinstance(frame.get("error"), dict):
            error = frame["error"]
            message = str(error.get("message") or f"{self.name} stream error")
            raw_code = str(error.get("code") or error.get("type") or "")
            raise HarnessError(message, classify_provider_error(None, message, raw_code))

        choices = frame.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        delta = choice.get("delta") if choice is not None else None
        if isinstance(delta, dict):
            reasoning = delta.get("reasoning_content")
            if not isinstance(reasoning, str) or not reasoning:
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                if state.reasoning_index is None:
                    state.reasoning_index = state.allocate()
                    emitted.append(BlockStartChunk(index=state.reasoning_index, blockType="reasoning"))
                state.reasoning_parts.append(reasoning)
                emitted.append(ReasoningDeltaChunk(index=state.reasoning_index, text=reasoning))

            content = delta.get("content")
            if isinstance(content, str) and content:
                if state.text_index is None:
                    state.text_index = state.allocate()
                    emitted.append(BlockStartChunk(index=state.text_index, blockType="text"))
                state.text_parts.append(content)
                emitted.append(TextDeltaChunk(index=state.text_index, text=content))

            calls = delta.get("tool_calls")
            if isinstance(calls, list):
                for raw_call in calls:
                    if not isinstance(raw_call, dict):
                        continue
                    pos = raw_call.get("index")
                    pos = pos if isinstance(pos, int) else 0
                    if pos not in state.tool_blocks:
                        state.tool_blocks[pos] = state.allocate()
                        state.tool_parts[pos] = []
                        state.tool_ids[pos] = ""
                        state.tool_names[pos] = ""
                        emitted.append(BlockStartChunk(index=state.tool_blocks[pos], blockType="tool-call"))
                    func = raw_call.get("function")
                    name = func.get("name") if isinstance(func, dict) else None
                    arguments = func.get("arguments") if isinstance(func, dict) else None
                    call_id = raw_call.get("id")
                    if isinstance(call_id, str) and call_id:
                        state.tool_ids[pos] = call_id
                    if isinstance(name, str) and name:
                        state.tool_names[pos] = name
                    fragment = arguments if isinstance(arguments, str) else ""
                    state.tool_parts[pos].append(fragment)
                    idx = state.tool_blocks[pos]
                    emitted.append(
                        ToolCallDeltaChunk(
                            index=idx,
                            id=state.tool_ids[pos] or f"call-{idx}",
                            name=state.tool_names[pos] or None,
                            argumentsDelta=fragment,
                        )
                    )

        reason = _openai_finish_reason(choice.get("finish_reason") if choice is not None else None)
        if reason is not None:
            state.reason = reason
        usage = _openai_usage_of(frame.get("usage"))
        if usage is not None:
            state.usage = usage
        return emitted

    def _settle(self, state: _OpenAIStreamState) -> list[StreamChunk]:
        if not state.saw_done or state.reason is None:
            return [
                FinishChunk(
                    reason=ErrorFinishReason(
                        failure=LlmFailure(
                            message=f"{self.name} stream ended before [DONE]",
                            code="STREAM_CLOSED",
                        )
                    )
                )
            ]
        has_content = (
            state.reasoning_index is not None
            or state.text_index is not None
            or bool(state.tool_blocks)
        )
        if isinstance(state.reason, StopFinishReason) and not has_content:
            emitted_empty: list[StreamChunk] = []
            if state.usage is not None:
                emitted_empty.append(UsageChunk(usage=state.usage))
            emitted_empty.append(
                FinishChunk(
                    reason=ErrorFinishReason(
                        failure=LlmFailure(
                            message=f"{self.name} returned no content",
                            code="EMPTY_RESPONSE",
                        )
                    )
                )
            )
            return emitted_empty
        emitted: list[StreamChunk] = []
        if state.reasoning_index is not None:
            emitted.append(
                BlockEndChunk(
                    index=state.reasoning_index,
                    block=ReasoningBlock(text="".join(state.reasoning_parts)),
                )
            )
        if state.text_index is not None:
            emitted.append(
                BlockEndChunk(index=state.text_index, block=TextBlock(text="".join(state.text_parts)))
            )
        tool_args_list: list[str] = []
        for pos, idx in state.tool_blocks.items():
            raw_args = "".join(state.tool_parts.get(pos, []))
            tool_args_list.append(raw_args)
            emitted.append(
                BlockEndChunk(
                    index=idx,
                    block=ToolCallBlock(
                        id=state.tool_ids.get(pos) or f"call-{idx}",
                        name=state.tool_names.get(pos) or "",
                        arguments=raw_args,
                    ),
                )
            )
        if not isinstance(state.reason, (MaxTokensFinishReason, ErrorFinishReason)):
            for raw_args in tool_args_list:
                bad = _validate_tool_arguments(raw_args, provider_label=self.name)
                if bad is not None:
                    emitted.append(FinishChunk(reason=ErrorFinishReason(failure=bad)))
                    return emitted
        if state.usage is not None:
            emitted.append(UsageChunk(usage=state.usage))
        emitted.append(FinishChunk(reason=state.reason))
        return emitted


# ---------------------------------------------------------------------------
# Anthropic /v1/messages adapter
# ---------------------------------------------------------------------------


def _anthropic_content_blocks(
    blocks: Sequence[ContentBlock],
    image_resolver: Callable[[ImageAttachmentRef], str | None] | None,
) -> list[dict[str, Any]]:
    wire: list[dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            if block.text != "":
                wire.append({"type": "text", "text": block.text})
        elif isinstance(block, FileBlock):
            wire.append({"type": "text", "text": file_handle_text(block)})
        elif isinstance(block, ImageBlock):
            extracted = _extract_image_base64(block, image_resolver)
            if extracted is not None:
                media_type, b64 = extracted
                wire.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": b64,
                        },
                    }
                )
            else:
                wire.append({"type": "text", "text": _image_fallback_text(block)})
    return wire


def _append_merged_message(
    messages: list[dict[str, Any]],
    role: str,
    blocks: list[dict[str, Any]],
) -> None:
    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        existing = messages[-1]["content"]
        if isinstance(existing, list):
            existing.extend(blocks)
            return
    messages.append({"role": role, "content": list(blocks)})


def _validate_anthropic_tool_pairing(messages: Sequence[dict[str, Any]]) -> None:
    """Validate Anthropic Messages tool_use / tool_result pairing (mirrors serialize.ts:131-146)."""
    pending: set[str] = set()
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        if role == "assistant":
            if pending:
                raise HarnessError("Anthropic Messages tool calls need immediate results", "INVALID_REQUEST")
            calls = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
            call_ids = [str(b.get("id") or "") for b in calls]
            pending = set(call_ids)
            if len(pending) != len(call_ids):
                raise HarnessError("Anthropic Messages duplicate tool call id", "INVALID_REQUEST")
        elif role == "user":
            results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
            for res in results:
                call_id = str(res.get("tool_use_id") or "")
                if call_id not in pending:
                    raise HarnessError("Anthropic Messages tool result has no matching call", "INVALID_REQUEST")
                pending.remove(call_id)
            if pending:
                raise HarnessError("Anthropic Messages tool calls need immediate results", "INVALID_REQUEST")
            if results:
                other = [b for b in blocks if not (isinstance(b, dict) and b.get("type") == "tool_result")]
                message["content"] = [*results, *other]
    if pending:
        raise HarnessError("Anthropic Messages history ends with unresolved tools", "INVALID_REQUEST")


def _translate_anthropic_messages(
    options: GenerateOptions,
    image_resolver: Callable[[ImageAttachmentRef], str | None] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    history_system: str | None = None
    wire_messages: list[dict[str, Any]] = []
    for candidate in options.messages or []:
        message = _coerce_message(candidate)
        if isinstance(message, SystemMessage):
            if any(not isinstance(block, TextBlock) for block in message.content):
                raise HarnessError("Anthropic Messages cannot represent non-text system message", "UNSUPPORTED_CONTENT")
            history_system = "".join(block.text for block in message.content)
        elif isinstance(message, DeveloperMessage):
            text = extract_text_content(message.content, separator="\n\n", trim=True)
            if text:
                _append_merged_message(wire_messages, "user", [{"type": "text", "text": text}])
        elif isinstance(message, UserMessage):
            blocks = _anthropic_content_blocks(message.content, image_resolver)
            _append_merged_message(wire_messages, "user", blocks)
        elif isinstance(message, AssistantMessage):
            blocks: list[dict[str, Any]] = []
            for block in message.content:
                if isinstance(block, TextBlock) and block.text != "":
                    blocks.append({"type": "text", "text": block.text})
                elif isinstance(block, ToolCallBlock):
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": block.id,
                            "name": block.name,
                            "input": _parse_tool_json(block.arguments),
                        }
                    )
            _append_merged_message(wire_messages, "assistant", blocks)
        elif isinstance(message, ToolResultMessage):
            inner = _anthropic_content_blocks(message.content, image_resolver)
            tool_result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": message.toolCallId,
                "content": inner if inner else ("" if not message.isError else "Tool call failed"),
            }
            if message.isError:
                tool_result["is_error"] = True
            _append_merged_message(wire_messages, "user", [tool_result])

    _validate_anthropic_tool_pairing(wire_messages)
    leading_parts = [
        part
        for part in (
            options.system.strip() if isinstance(options.system, str) else "",
            history_system if history_system else "",
        )
        if part
    ]
    system_text = "\n\n".join(leading_parts) if leading_parts else None
    return system_text, wire_messages


def _anthropic_stop_reason(raw: Any) -> FinishReason | None:
    if raw is None:
        return None
    if raw in ("end_turn", "stop_sequence", "pause_turn"):
        return StopFinishReason()
    if raw == "tool_use":
        return ToolCallsFinishReason()
    if raw == "max_tokens":
        return MaxTokensFinishReason()
    if raw in ("refusal", "content_filter"):
        return ErrorFinishReason(
            failure=LlmFailure(
                message="Provider refused to answer under its content safety review",
                code="CONTENT_REFUSED",
            )
        )
    return ErrorFinishReason(
        failure=LlmFailure(message=f"unsupported stop_reason {raw!r}", code="UNSUPPORTED_STOP_REASON")
    )


@dataclass
class _AnthropicOpenBlock:
    stream_index: int
    kind: str  # "text" | "reasoning" | "tool-call"
    parts: list[str]
    tool_id: str = ""
    tool_name: str = ""
    signature_parts: list[str] | None = None
    closed: bool = False


class _AnthropicStreamState:
    def __init__(self) -> None:
        self.blocks: dict[int, _AnthropicOpenBlock] = {}
        self.input_tokens: int = 0
        self.output_tokens: int = 0
        self.cache_read_tokens: int | None = None
        self.cache_write_tokens: int | None = None
        self.saw_usage: bool = False
        self.saw_message_stop: bool = False
        self.reason: FinishReason | None = None

    def merge_usage(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        self.saw_usage = True
        if isinstance(raw.get("input_tokens"), int):
            self.input_tokens = int(raw["input_tokens"])
        if isinstance(raw.get("output_tokens"), int):
            self.output_tokens = int(raw["output_tokens"])
        if isinstance(raw.get("cache_read_input_tokens"), int):
            self.cache_read_tokens = int(raw["cache_read_input_tokens"])
        if isinstance(raw.get("cache_creation_input_tokens"), int):
            self.cache_write_tokens = int(raw["cache_creation_input_tokens"])

    def build_usage(self) -> TokenUsage | None:
        if not self.saw_usage:
            return None
        total = (
            self.input_tokens
            + self.output_tokens
            + (self.cache_read_tokens or 0)
            + (self.cache_write_tokens or 0)
        )
        return TokenUsage(
            inputTokens=self.input_tokens,
            outputTokens=self.output_tokens,
            totalTokens=total,
            cacheReadTokens=self.cache_read_tokens,
            cacheWriteTokens=self.cache_write_tokens,
        )


class AnthropicAdapter:
    """Anthropic Messages API (``/v1/messages``) SSE adapter.

    Supports ``text_delta``, ``thinking_delta``, ``input_json_delta``,
    ``message_delta``, prompt-cache token accounting
    (``cache_read_input_tokens`` and ``cache_creation_input_tokens``),
    multimodal base64 images, tool use, and error classification.
    """

    def __init__(
        self,
        provider: str,
        name: str,
        base_url: str = ANTHROPIC_DEFAULT_BASE_URL,
        api_key: str | None = None,
        models: Sequence[dict[str, Any]] | None = None,
        *,
        api_version: str = ANTHROPIC_DEFAULT_VERSION,
        timeout_ms: int = 120_000,
        max_tokens: int = 8_192,
        extra_headers: dict[str, str] | None = None,
        image_resolver: Callable[[ImageAttachmentRef], str | None] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.provider = provider
        self.name = name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key if (isinstance(api_key, str) and api_key.strip()) else None
        self._models = [dict(m) for m in (models or [])]
        self._api_version = api_version
        self._timeout_ms = timeout_ms
        self._max_tokens = max_tokens
        self._extra_headers = dict(extra_headers or {})
        self._image_resolver = image_resolver
        self._client = client

    @property
    def available(self) -> bool:
        return bool(self._api_key)

    @property
    def api_key(self) -> str | None:
        return self._api_key

    @api_key.setter
    def api_key(self, value: str | None) -> None:
        self._api_key = value if (isinstance(value, str) and value.strip()) else None

    def set_api_key(self, value: str | None) -> None:
        """Update or clear the API key at runtime."""
        self.api_key = value

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url(self, value: str) -> None:
        self._base_url = value.rstrip("/")

    def provider_info(self, provider: str) -> dict[str, Any]:
        return {"id": provider, "name": self.name}

    def list_models(self) -> list[LlmModelInfo]:
        return _list_models_from_entries(self.provider, self._models)

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        return _resolve_model_from_entries(provider, model, self._models, self._max_tokens)

    def _url(self) -> str:
        if self._base_url.endswith("/messages"):
            return self._base_url
        if self._base_url.endswith("/v1"):
            return f"{self._base_url}/messages"
        return f"{self._base_url}/v1/messages"

    def _headers(self) -> dict[str, str]:
        headers = {
            "x-api-key": str(self._api_key or ""),
            "anthropic-version": self._api_version,
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        headers.update(self._extra_headers)
        return headers

    def build_request_body(self, options: GenerateOptions) -> dict[str, Any]:
        """Build the Anthropic ``/v1/messages`` JSON request payload."""
        system_text, messages = _translate_anthropic_messages(options, self._image_resolver)
        max_tokens = options.maxTokens if options.maxTokens is not None else self._max_tokens
        body: dict[str, Any] = {
            "model": options.model,
            "max_tokens": max_tokens,
            "messages": messages,
            "stream": True,
        }
        if system_text:
            body["system"] = system_text
        if options.temperature is not None:
            body["temperature"] = options.temperature
        if options.stop:
            body["stop_sequences"] = list(options.stop)
        if options.reasoningEffort and options.reasoningEffort.lower() not in ("none", "off"):
            budget = _THINKING_BUDGETS.get(options.reasoningEffort.lower(), 8_192)
            if max_tokens <= budget:
                body["max_tokens"] = budget + 1_024
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
        if options.tools:
            body["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": to_openai_parameters(tool.parameters),
                }
                for tool in options.tools
            ]
        return body

    def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        return self._generate(options)

    async def _generate(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        if not self._api_key:
            raise HarnessError(
                f'{self.provider}: no credential configured for provider route "{options.provider}"',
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
        state = _AnthropicStreamState()
        try:
            async with client.stream(
                "POST",
                self._url(),
                json=self.build_request_body(options),
                headers=self._headers(),
            ) as response:
                if response.status_code >= 400:
                    raw_body = (await response.aread()).decode("utf-8", "replace")
                    message = _error_message(raw_body)
                    raise HarnessError(
                        f"{self.name} returned HTTP {response.status_code}: {message}",
                        classify_provider_error(response.status_code, message, raw_body),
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
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            frame = json.loads(payload)
                        except ValueError as error:
                            raise HarnessError(
                                f"{self.name} SSE contains invalid JSON", "MALFORMED_RESPONSE"
                            ) from error
                        if not isinstance(frame, dict):
                            raise HarnessError(
                                f"{self.name} SSE event must be a JSON object", "MALFORMED_RESPONSE"
                            )
                        event_type = str(frame.get("type") or event.event or "")
                        for chunk in self._translate_event(event_type, frame, state):
                            yield chunk
                        if event_type == "message_stop":
                            state.saw_message_stop = True
                            break
                finally:
                    watcher.cancel()
        except httpx.HTTPError as error:
            raise HarnessError(f"{self.name} transport failed: {error}", "TRANSPORT") from error
        finally:
            if owned:
                await client.aclose()

        for chunk in self._settle(state):
            yield chunk

    def _close_block(self, entry: _AnthropicOpenBlock) -> BlockEndChunk:
        entry.closed = True
        if entry.kind == "reasoning":
            return BlockEndChunk(index=entry.stream_index, block=ReasoningBlock(text="".join(entry.parts)))
        if entry.kind == "tool-call":
            raw_args = "".join(entry.parts)
            return BlockEndChunk(
                index=entry.stream_index,
                block=ToolCallBlock(
                    id=entry.tool_id or f"call-{entry.stream_index}",
                    name=entry.tool_name,
                    arguments=raw_args if raw_args else "{}",
                ),
            )
        return BlockEndChunk(index=entry.stream_index, block=TextBlock(text="".join(entry.parts)))

    def _translate_event(
        self,
        event_type: str,
        frame: dict[str, Any],
        state: _AnthropicStreamState,
    ) -> list[StreamChunk]:
        emitted: list[StreamChunk] = []

        if event_type == "error":
            err = frame.get("error") if isinstance(frame.get("error"), dict) else {}
            message = str(err.get("message") or frame.get("message") or f"{self.name} stream error")
            raw_code = str(err.get("type") or err.get("code") or "")
            raise HarnessError(message, classify_provider_error(None, message, raw_code))

        if event_type == "message_start":
            msg = frame.get("message")
            if isinstance(msg, dict):
                state.merge_usage(msg.get("usage"))
            return emitted

        if event_type == "content_block_start":
            idx = int(frame.get("index", len(state.blocks)))
            block = frame.get("content_block")
            if not isinstance(block, dict):
                return emitted
            btype = str(block.get("type") or "text")
            if btype == "thinking":
                entry = _AnthropicOpenBlock(stream_index=idx, kind="reasoning", parts=[], signature_parts=[])
                state.blocks[idx] = entry
                emitted.append(BlockStartChunk(index=idx, blockType="reasoning"))
                initial = block.get("thinking")
                if isinstance(initial, str) and initial:
                    entry.parts.append(initial)
                    emitted.append(ReasoningDeltaChunk(index=idx, text=initial))
            elif btype == "tool_use":
                call_id = str(block.get("id") or f"call-{idx}")
                tool_name = str(block.get("name") or "")
                entry = _AnthropicOpenBlock(
                    stream_index=idx,
                    kind="tool-call",
                    parts=[],
                    tool_id=call_id,
                    tool_name=tool_name,
                )
                state.blocks[idx] = entry
                emitted.append(BlockStartChunk(index=idx, blockType="tool-call"))
                initial_input = block.get("input")
                if isinstance(initial_input, dict) and initial_input:
                    serialized = json.dumps(initial_input, ensure_ascii=False, separators=(",", ":"))
                    entry.parts.append(serialized)
                    emitted.append(
                        ToolCallDeltaChunk(index=idx, id=call_id, name=tool_name or None, argumentsDelta=serialized)
                    )
            else:
                entry = _AnthropicOpenBlock(stream_index=idx, kind="text", parts=[])
                state.blocks[idx] = entry
                emitted.append(BlockStartChunk(index=idx, blockType="text"))
                initial_text = block.get("text")
                if isinstance(initial_text, str) and initial_text:
                    entry.parts.append(initial_text)
                    emitted.append(TextDeltaChunk(index=idx, text=initial_text))
            return emitted

        if event_type == "content_block_delta":
            idx = int(frame.get("index", 0))
            delta = frame.get("delta")
            if not isinstance(delta, dict):
                return emitted
            dtype = str(delta.get("type") or "")
            entry = state.blocks.get(idx)
            if dtype == "text_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    if entry is None:
                        entry = _AnthropicOpenBlock(stream_index=idx, kind="text", parts=[])
                        state.blocks[idx] = entry
                        emitted.append(BlockStartChunk(index=idx, blockType="text"))
                    entry.parts.append(text)
                    emitted.append(TextDeltaChunk(index=idx, text=text))
            elif dtype == "thinking_delta":
                thinking = delta.get("thinking")
                if isinstance(thinking, str) and thinking:
                    if entry is None:
                        entry = _AnthropicOpenBlock(stream_index=idx, kind="reasoning", parts=[], signature_parts=[])
                        state.blocks[idx] = entry
                        emitted.append(BlockStartChunk(index=idx, blockType="reasoning"))
                    entry.parts.append(thinking)
                    emitted.append(ReasoningDeltaChunk(index=idx, text=thinking))
            elif dtype == "signature_delta":
                sig = delta.get("signature")
                if entry is not None and entry.signature_parts is not None and isinstance(sig, str):
                    entry.signature_parts.append(sig)
            elif dtype == "input_json_delta":
                fragment = delta.get("partial_json")
                if isinstance(fragment, str) and entry is not None:
                    entry.parts.append(fragment)
                    emitted.append(
                        ToolCallDeltaChunk(
                            index=idx,
                            id=entry.tool_id or f"call-{idx}",
                            name=entry.tool_name or None,
                            argumentsDelta=fragment,
                        )
                    )
            return emitted

        if event_type == "content_block_stop":
            idx = int(frame.get("index", 0))
            entry = state.blocks.get(idx)
            if entry is not None and not entry.closed:
                emitted.append(self._close_block(entry))
            return emitted

        if event_type == "message_delta":
            delta = frame.get("delta")
            if isinstance(delta, dict):
                reason = _anthropic_stop_reason(delta.get("stop_reason"))
                if reason is not None:
                    state.reason = reason
            state.merge_usage(frame.get("usage"))
            return emitted

        return emitted

    def _settle(self, state: _AnthropicStreamState) -> list[StreamChunk]:
        if not state.saw_message_stop or state.reason is None:
            return [
                FinishChunk(
                    reason=ErrorFinishReason(
                        failure=LlmFailure(
                            message=f"{self.name} stream ended before message_stop",
                            code="STREAM_CLOSED",
                        )
                    )
                )
            ]
        if isinstance(state.reason, StopFinishReason) and not state.blocks:
            emitted_empty: list[StreamChunk] = []
            usage = state.build_usage()
            if usage is not None:
                emitted_empty.append(UsageChunk(usage=usage))
            emitted_empty.append(
                FinishChunk(
                    reason=ErrorFinishReason(
                        failure=LlmFailure(
                            message=f"{self.name} returned no content",
                            code="EMPTY_RESPONSE",
                        )
                    )
                )
            )
            return emitted_empty
        emitted: list[StreamChunk] = []
        for idx in sorted(state.blocks):
            entry = state.blocks[idx]
            if not entry.closed:
                emitted.append(self._close_block(entry))
        if not isinstance(state.reason, (MaxTokensFinishReason, ErrorFinishReason)):
            for idx in sorted(state.blocks):
                entry = state.blocks[idx]
                if entry.kind != "tool-call":
                    continue
                raw_args = "".join(entry.parts)
                effective_args = raw_args if raw_args else "{}"
                bad = _validate_tool_arguments(effective_args, provider_label=self.name)
                if bad is not None:
                    emitted.append(FinishChunk(reason=ErrorFinishReason(failure=bad)))
                    return emitted
        usage = state.build_usage()
        if usage is not None:
            emitted.append(UsageChunk(usage=usage))
        emitted.append(FinishChunk(reason=state.reason))
        return emitted


# ---------------------------------------------------------------------------
# Dynamic multi-provider manager
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderProfile:
    """Normalized user-defined provider profile."""

    id: str
    name: str
    protocol: str  # "openai" | "anthropic" | "deepseek"
    base_url: str
    api_key_ref: str | None = None
    api_key: str | None = None
    models: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ProviderProfile:
        """Validate and normalize one camelCase or snake_case profile dict."""
        if not isinstance(raw, dict):
            raise HarnessError("provider profile must be a mapping", "INVALID_PROVIDER_PROFILE")
        provider_id = str(raw.get("id") or "").strip()
        if not provider_id:
            raise HarnessError("provider profile requires a non-empty id", "INVALID_PROVIDER_PROFILE")
        name = str(raw.get("name") or provider_id).strip()
        protocol = str(raw.get("protocol") or "openai").strip().lower()
        if protocol not in ("openai", "anthropic", "deepseek"):
            raise HarnessError(
                f'provider "{provider_id}" has unsupported protocol {protocol!r}; '
                'expected "openai", "anthropic", or "deepseek"',
                "INVALID_PROVIDER_PROFILE",
            )
        default_url = (
            ANTHROPIC_DEFAULT_BASE_URL
            if protocol == "anthropic"
            else ("https://api.deepseek.com" if protocol == "deepseek" else "https://api.openai.com/v1")
        )
        base_url = str(raw.get("baseUrl") or raw.get("base_url") or default_url).strip()
        api_key_ref = raw.get("apiKeyRef") if "apiKeyRef" in raw else raw.get("api_key_ref")
        api_key_ref_str = str(api_key_ref).strip() if isinstance(api_key_ref, str) and api_key_ref.strip() else None
        api_key = raw.get("apiKey") if "apiKey" in raw else raw.get("api_key")
        api_key_str = str(api_key).strip() if isinstance(api_key, str) and api_key.strip() else None
        raw_models = raw.get("models") or []
        if not isinstance(raw_models, (list, tuple)):
            raise HarnessError(f'provider "{provider_id}" models must be a list', "INVALID_PROVIDER_PROFILE")
        models: list[dict[str, Any]] = []
        for item in raw_models:
            if isinstance(item, str) and item.strip():
                models.append({"id": item.strip(), "name": item.strip()})
            elif isinstance(item, dict) and item.get("id"):
                window = item.get("contextWindow")
                if window is not None and (type(window) is not int or window <= 0):
                    raise HarnessError("contextWindow must be a positive integer", "INVALID_PROVIDER_PROFILE")
                models.append(dict(item))
            else:
                raise HarnessError(
                    f'provider "{provider_id}" contains an invalid model entry',
                    "INVALID_PROVIDER_PROFILE",
                )
        return cls(
            id=provider_id,
            name=name,
            protocol=protocol,
            base_url=base_url,
            api_key_ref=api_key_ref_str,
            api_key=api_key_str,
            models=tuple(models),
        )


@dataclass
class _ManagedEntry:
    profile: ProviderProfile
    adapter: Any
    dispose: Callable[[], None]


class MultiProviderManager:
    """Dynamically registers and reloads user-defined provider profiles on :class:`LlmRuntime`.

    Every registration's disposer returned by :meth:`LlmRuntime.register` is
    tracked and invoked cleanly when reloading, unregistering, or disposing.

    :param llm_runtime: target :class:`LlmRuntime` registry.
    :param credential_store: optional :class:`~dsh.credentials.store.CredentialStore`
        (or any object implementing ``get(ref) -> str | None``) used to resolve
        ``apiKeyRef`` values.
    :param client: optional shared ``httpx.AsyncClient`` passed to constructed
        adapters (primarily for tests).
    """

    def __init__(
        self,
        llm_runtime: LlmRuntime,
        credential_store: Any = None,
        *,
        client: httpx.AsyncClient | None = None,
        image_resolver: ImageResolver | None = None,
    ) -> None:
        self._runtime = llm_runtime
        self._credentials = credential_store
        self._client = client
        self._image_resolver = image_resolver
        self._managed: dict[str, _ManagedEntry] = {}

    @property
    def registered_ids(self) -> list[str]:
        """Provider ids currently registered by this manager."""
        return list(self._managed.keys())

    def _resolve_api_key(self, profile: ProviderProfile) -> str | None:
        if profile.api_key_ref:
            if self._credentials is not None:
                resolved = self._credentials.get(profile.api_key_ref)
                if resolved:
                    return str(resolved)
            else:
                env_val = os.environ.get(profile.api_key_ref)
                if env_val:
                    return env_val
        return profile.api_key

    def _build_adapter(self, profile: ProviderProfile) -> Any:
        api_key = self._resolve_api_key(profile)
        models = [dict(m) for m in profile.models]
        if profile.protocol == "anthropic":
            return AnthropicAdapter(
                provider=profile.id,
                name=profile.name,
                base_url=profile.base_url,
                api_key=api_key,
                models=models,
                image_resolver=self._image_resolver,
                client=self._client,
            )
        if profile.protocol == "deepseek":
            adapter = DeepSeekAdapter(
                api_key=api_key if api_key is not None else "",
                base_url=profile.base_url,
                models=models if models else None,
                image_resolver=self._image_resolver,
                client=self._client,
            )
            adapter.provider = profile.id
            adapter.name = profile.name
            if not api_key:
                adapter.set_api_key(None)
            return adapter
        return OpenAICompatibleAdapter(
            provider=profile.id,
            name=profile.name,
            base_url=profile.base_url,
            api_key=api_key,
            models=models,
            image_resolver=self._image_resolver,
            client=self._client,
        )

    def reload(
        self,
        profiles: Sequence[dict[str, Any] | ProviderProfile],
        *,
        persist: Callable[[], None] | None = None,
    ) -> list[str]:
        """Replace all manager-owned provider registrations with ``profiles``.

        Validates every profile first, disposes previous manager-owned
        registrations via their :meth:`LlmRuntime.register` disposers, and
        registers the new adapters cleanly (rolling back on registration error).

        :param profiles: sequence of profile dicts or :class:`ProviderProfile` objects.
        :returns: list of newly registered provider ids in order.
        """
        parsed: list[ProviderProfile] = []
        seen_ids: set[str] = set()
        for item in profiles:
            profile = item if isinstance(item, ProviderProfile) else ProviderProfile.from_dict(item)
            if profile.id in seen_ids:
                raise HarnessError(
                    f'duplicate provider id "{profile.id}" in provider profiles',
                    "DUPLICATE_ADAPTER",
                )
            seen_ids.add(profile.id)
            parsed.append(profile)

        prepared = [(profile, self._build_adapter(profile)) for profile in parsed]
        previous = list(self._managed.values())
        self.dispose()
        try:
            for profile, adapter in prepared:
                dispose = self._runtime.register(adapter)
                self._managed[profile.id] = _ManagedEntry(profile, adapter, dispose)
            if persist is not None:
                persist()
        except BaseException:
            self.dispose()
            for entry in previous:
                entry.dispose = self._runtime.register(entry.adapter)
                self._managed[entry.profile.id] = entry
            raise
        return self.registered_ids

    def refresh_credentials(self) -> None:
        """Re-resolve ``apiKeyRef`` for every managed adapter and update it in place."""
        for entry in self._managed.values():
            key = self._resolve_api_key(entry.profile)
            setter = getattr(entry.adapter, "set_api_key", None)
            if callable(setter):
                setter(key)

    def unregister(self, provider_id: str) -> bool:
        """Dispose and remove one manager-owned provider registration."""
        entry = self._managed.pop(provider_id, None)
        if entry is None:
            return False
        entry.dispose()
        return True

    def dispose(self) -> None:
        """Dispose every provider registration owned by this manager."""
        for provider_id in list(self._managed.keys()):
            entry = self._managed.pop(provider_id)
            entry.dispose()

    def list_profiles(self) -> list[dict[str, Any]]:
        """Return safe summaries (without raw API keys) of managed providers."""
        return [
            {
                "id": entry.profile.id,
                "name": entry.profile.name,
                "protocol": entry.profile.protocol,
                "baseUrl": entry.profile.base_url,
                "apiKeyRef": entry.profile.api_key_ref,
                "available": bool(getattr(entry.adapter, "available", False)),
                "models": [dict(m) for m in entry.profile.models],
            }
            for entry in self._managed.values()
        ]
