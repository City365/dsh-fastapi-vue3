"""Project provider-neutral messages onto the OpenAI chat-completions wire.

Structural counterpart of ``packages/llm/llm-deepseek/src/serialize.ts`` and
``translate.ts`` reduced to the OpenAI-compatible ``/chat/completions`` protocol
that the port targets (``docs/02-BACKEND-INTERFACES.md`` §3).

Deviation: the TypeScript adapter speaks the Messages protocol (``tool_use`` /
``tool_result`` content blocks, in-history system updates, per-block replay
signatures). The OpenAI chat protocol has:
``system``/``user``/``assistant``/``tool`` roles, an assistant ``tool_calls``
array, and one ``tool`` message per call id. Reasoning blocks are never re-sent
(the provider does not accept prior reasoning), developer messages collapse into
plain ``system`` messages, and image blocks carry resolved data URLs when available.
Generic files contribute their name and size.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import TypeAdapter

from ..contracts.errors import HarnessError
from ..contracts.llm import GenerateOptions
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

__all__ = ["ImageResolver", "project", "translate", "validate_tool_call_pairing"]

ImageResolver = Callable[[ImageAttachmentRef], str | None]
"""Callback resolving an :class:`ImageAttachmentRef` to raw base64 or a ``data:`` URL."""

_JOIN = "\n\n"
_MESSAGE: TypeAdapter[Message] = TypeAdapter(Message)


def file_handle_text(block: FileBlock) -> str:
    """Keep the file reference visible even on text-only transports."""
    ref = block.attachment
    return f"[file: {ref.name} ({ref.bytes} bytes)]"


def _image_handle_text(block: ImageBlock) -> str:
    ref = block.attachment
    label = ref.name or ref.attachmentId
    dims = f", {ref.width}x{ref.height}" if ref.width and ref.height else ""
    return f"[image: {label} ({ref.mediaType}{dims})]"


def _resolve_image_data_url(
    block: ImageBlock,
    image_resolver: ImageResolver | None = None,
) -> str | None:
    if block.offloaded:
        return None
    media_type = block.attachment.mediaType or getattr(block, "mediaType", None) or "image/png"
    raw_data = getattr(block, "data", None) or getattr(block.attachment, "data", None)
    if not raw_data and image_resolver is not None:
        raw_data = image_resolver(block.attachment)
    if not isinstance(raw_data, str) or not raw_data.strip():
        return None
    stripped = raw_data.strip()
    if stripped.startswith("data:"):
        return stripped
    return f"data:{media_type};base64,{stripped}"


def _multimodal_parts(
    content: Sequence[ContentBlock],
    *,
    image_resolver: ImageResolver | None = None,
    file_ids: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, TextBlock):
            if block.text != "":
                parts.append({"type": "text", "text": block.text})
        elif isinstance(block, ImageBlock):
            parts.append({"type": "text", "text": _image_handle_text(block)})
            if not block.offloaded:
                file_id = file_ids.get(block.attachment.attachmentId) if file_ids is not None else None
                if file_id:
                    parts.append({"type": "image", "source": {"type": "file", "file_id": file_id}})
                else:
                    data_url = _resolve_image_data_url(block, image_resolver=image_resolver)
                    if data_url:
                        parts.append({"type": "image_url", "image_url": {"url": data_url}})
        elif isinstance(block, FileBlock):
            parts.append({"type": "text", "text": file_handle_text(block)})
    return parts


def _tool_arguments(raw: str) -> str:
    """Normalize one historical tool-call argument string for the wire.

    :param raw: the durable argument JSON text.
    :returns: valid JSON text; ``"{}"`` when the durable text is not a JSON object.
    """
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return "{}"
    return raw if isinstance(value, dict) else "{}"


def _text_of(content: list[ContentBlock]) -> str:
    """Collect the model-facing text of one block list.

    :param content: source blocks in order.
    :returns: joined text, or ``""`` when the list carries none.
    """
    return extract_text_content(content, separator="\n", trim=True)


def _assistant_message(message: AssistantMessage) -> dict[str, Any] | None:
    """Project one assistant message, including its tool calls.

    :param message: durable assistant message.
    :returns: the wire message, or ``None`` when it carries nothing to send.
    """
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            if block.text != "":
                texts.append(block.text)
        elif isinstance(block, ToolCallBlock):
            calls.append(
                {
                    "id": block.id,
                    "type": "function",
                    "function": {"name": block.name, "arguments": _tool_arguments(block.arguments)},
                }
            )
        elif isinstance(block, ReasoningBlock):
            continue
    if not texts and not calls:
        return None
    projected: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None}
    if calls:
        projected["tool_calls"] = calls
    return projected


def _user_message(
    message: UserMessage,
    *,
    image_resolver: ImageResolver | None = None,
    file_ids: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Project one user-role message, preserving multimodal image and file blocks.

    :param message: durable user message.
    :param image_resolver: optional attachment-store resolver for ``ImageBlock`` bytes.
    :param file_ids: optional pre-uploaded file-id map keyed by ``attachmentId``.
    :returns: the wire message, or ``None`` when it carries no renderable blocks.
    """
    has_rich = any(isinstance(b, (ImageBlock, FileBlock)) for b in message.content)
    if not has_rich:
        text = _text_of(message.content)
        if text == "":
            return None
        return {"role": "user", "content": text}

    parts = _multimodal_parts(message.content, image_resolver=image_resolver, file_ids=file_ids)
    if not parts:
        return None
    return {"role": "user", "content": parts}


def _tool_result_message(
    message: ToolResultMessage,
    *,
    image_resolver: ImageResolver | None = None,
    file_ids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Project one tool-role message carrying a single call result.

    :param message: durable tool-result message.
    :param image_resolver: optional attachment-store resolver for ``ImageBlock`` bytes.
    :param file_ids: optional pre-uploaded file-id map keyed by ``attachmentId``.
    :returns: the OpenAI ``tool`` message.
    """
    has_image = any(isinstance(b, ImageBlock) for b in message.content)
    if not has_image:
        text = _text_of(message.content)
        if message.isError:
            text = f"Error: {text}" if text else "Error: tool call failed"
        return {"role": "tool", "tool_call_id": message.toolCallId, "content": text}

    parts = _multimodal_parts(message.content, image_resolver=image_resolver, file_ids=file_ids)
    if message.isError:
        parts.insert(0, {"type": "text", "text": "Error:"})
    return {"role": "tool", "tool_call_id": message.toolCallId, "content": parts}


def _system_text(message: SystemMessage | DeveloperMessage) -> str:
    """Collect the text of one system or developer message.

    :param message: durable system/developer message.
    :returns: joined text; ``""`` when the message only carries tool changes.
    """
    return extract_text_content(message.content, separator=_JOIN, trim=True)


def validate_tool_call_pairing(messages: Sequence[dict[str, Any]]) -> None:
    """Validate tool-call / tool-result pairing before sending a request.

    Mirrors 0.2.2-rc.5 ``packages/llm/llm-deepseek/src/serialize.ts:131-146``:
    rejects duplicate tool-call ids, unmatched tool results, missing immediate
    results after an assistant tool-call turn, and trailing unresolved calls
    with ``HarnessError(..., "INVALID_REQUEST")``.

    :param messages: serialized wire messages in request order.
    :raises HarnessError: ``INVALID_REQUEST`` on any pairing violation.
    """
    pending: set[str] = set()
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            if pending:
                raise HarnessError("DeepSeek Messages tool calls need immediate results", "INVALID_REQUEST")
            calls = message.get("tool_calls") or []
            call_ids = [str(call.get("id") or "") for call in calls if isinstance(call, dict)]
            pending = set(call_ids)
            if len(pending) != len(call_ids):
                raise HarnessError("DeepSeek Messages duplicate tool call id", "INVALID_REQUEST")
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if call_id not in pending:
                raise HarnessError("DeepSeek Messages tool result has no matching call", "INVALID_REQUEST")
            pending.remove(call_id)
        elif role in ("user", "system"):
            if pending:
                raise HarnessError("DeepSeek Messages tool calls need immediate results", "INVALID_REQUEST")
    if pending:
        raise HarnessError("DeepSeek Messages history ends with unresolved tools", "INVALID_REQUEST")


def project(
    messages: Sequence[Message],
    system: str | None = None,
    *,
    image_resolver: ImageResolver | None = None,
    file_ids: Mapping[str, str] | None = None,
    system_prompt_update: str | None = None,
) -> list[dict[str, Any]]:
    """Project one conversation onto OpenAI chat messages.

    System-prompt updates and tool-call pairing mirror 0.2.2-rc.5
    ``packages/llm/llm-deepseek/src/serialize.ts``:

    * When ``system_prompt_update == "in-history"``, mid-conversation system
      messages are placed in history after the preceding user/tool turn and
      before the next assistant turn (or at the end).
    * Otherwise, later ``SystemMessage`` snapshots overwrite the leading
      ``history_system`` snapshot instead of concatenating stale and new rules.
    * Before returning, :func:`validate_tool_call_pairing` enforces strict
      tool-call / tool-result pairing.

    :param messages: provider-neutral messages in conversation order.
    :param system: the assembled system prompt, when the caller supplied one.
    :param image_resolver: optional callback resolving ``ImageAttachmentRef`` to base64/data URL.
    :param file_ids: optional map of ``attachmentId`` to provider ``file_id``.
    :param system_prompt_update: route capability (``"in-history"`` or ``None``).
    :returns: wire messages; the system prompt is a leading ``system`` message.
    """
    in_history = system_prompt_update == "in-history"
    projected: list[dict[str, Any]] = []
    history_system: str | None = None
    system_updates: list[dict[str, Any]] = []

    def flush_system_updates() -> None:
        if not system_updates:
            return
        if not projected or projected[-1].get("role") not in ("user", "tool"):
            raise HarnessError(
                "DeepSeek Messages cannot represent system update without a preceding user or tool-result turn",
                "UNSUPPORTED_CONTENT",
            )
        projected.extend(system_updates)
        system_updates.clear()

    for candidate in messages:
        message = candidate if not isinstance(candidate, dict) else _MESSAGE.validate_python(candidate)
        if isinstance(message, DeveloperMessage):
            text = _system_text(message)
            if text:
                system_updates.append({"role": "system", "content": text})
            continue
        if any(getattr(block, "type", None) in ("tool-addition", "tool-removal") for block in message.content):
            raise HarnessError(
                "DeepSeek Messages cannot represent tool-change blocks outside developer messages",
                "UNSUPPORTED_CONTENT",
            )
        if isinstance(message, SystemMessage):
            if any(not isinstance(block, TextBlock) for block in message.content):
                raise HarnessError(
                    "DeepSeek Messages cannot represent non-text system message",
                    "UNSUPPORTED_CONTENT",
                )
            text = "".join(block.text for block in message.content)
            if in_history and projected:
                if text == "":
                    raise HarnessError(
                        "DeepSeek Messages cannot represent empty in-history system update",
                        "UNSUPPORTED_CONTENT",
                    )
                system_updates.append({"role": "system", "content": text})
            else:
                history_system = text
            continue
        if isinstance(message, AssistantMessage):
            wire = _assistant_message(message)
            if wire is not None:
                flush_system_updates()
                projected.append(wire)
            continue
        if isinstance(message, ToolResultMessage):
            projected.append(
                _tool_result_message(message, image_resolver=image_resolver, file_ids=file_ids)
            )
            continue
        if isinstance(message, UserMessage):
            wire = _user_message(message, image_resolver=image_resolver, file_ids=file_ids)
            if wire is not None:
                projected.append(wire)
            continue

    flush_system_updates()
    validate_tool_call_pairing(projected)

    leading_parts = [
        part
        for part in (
            system.strip() if isinstance(system, str) else "",
            history_system if history_system else "",
        )
        if part
    ]
    if leading_parts:
        projected.insert(0, {"role": "system", "content": _JOIN.join(leading_parts)})
    return projected


def translate(
    options: GenerateOptions,
    *,
    image_resolver: ImageResolver | None = None,
    file_ids: Mapping[str, str] | None = None,
    system_prompt_update: str | None = None,
) -> list[dict[str, Any]]:
    """Project one assembled request onto OpenAI chat messages.

    :param options: the fully assembled model request.
    :param image_resolver: optional callback resolving ``ImageAttachmentRef`` to base64/data URL.
    :param file_ids: optional map of ``attachmentId`` to provider ``file_id``.
    :param system_prompt_update: route capability (``"in-history"`` or ``None``).
    :returns: wire messages ready for the ``messages`` field.
    """
    messages = options.messages or []
    return project(
        messages,
        options.system,
        image_resolver=image_resolver,
        file_ids=file_ids,
        system_prompt_update=system_prompt_update,
    )
