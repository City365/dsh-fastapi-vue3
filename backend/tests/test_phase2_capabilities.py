"""Unit tests for Phase 2 backend capabilities.

Covers:
1. ``dsh.credentials`` (``CredentialStore``, precedence, YAML & JSON, masking)
2. ``dsh.llm.multi_provider`` (``OpenAICompatibleAdapter``, ``AnthropicAdapter``, ``MultiProviderManager``)
3. ``dsh.context`` (``load_agent_instructions``, ``build_time_context``, ``build_working_directory_context``)
4. ``dsh.spill`` (``SpillStore``, preview + canonical notice, ``has_spill_notice``)
5. ``dsh.guard`` (``RepeatToolReminder`` thresholds, exclude, restart_after, canonicalization)
6. ``dsh.tools.patch_tool`` (``ApplyPatchTool``, parser, hunks, atomic rollback, workspace confinement)
7. ``dsh.tools.read_image`` (``ReadImageTool``, PNG/JPEG/WebP/GIF stdlib header parsing, 10 MiB cap, ``ImageBlock``)
8. ``dsh.core.fork`` (``fork_session`` with full log, ``up_to_turn``, ``up_to_seq``, open turn ``ForkedTurnEnd``, JSONL persistence)
"""

from __future__ import annotations

import base64
import json
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from dsh.context import (
    build_time_context,
    build_working_directory_context,
    format_duration,
    load_agent_instruction_set,
    load_agent_instructions,
)
from dsh.contracts.errors import HarnessError
from dsh.contracts.events import (
    AssistantMessageData,
    RequestContext,
    StepEndData,
    StepStartData,
    ToolCallData,
    ToolResultData,
    TurnEndData,
    TurnStartData,
)
from dsh.contracts.llm import (
    BlockEndChunk,
    BlockStartChunk,
    ErrorFinishReason,
    FinishChunk,
    GenerateOptions,
    MaxTokensFinishReason,
    ReasoningDeltaChunk,
    StopFinishReason,
    TextDeltaChunk,
    ToolCallDeltaChunk,
    ToolCallsFinishReason,
    ToolSchema,
    UsageChunk,
)
from dsh.contracts.messages import (
    AssistantMessage,
    ImageAttachmentRef,
    ImageBlock,
    ReasoningBlock,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    ToolSource,
    UserMessage,
    create_assistant_message,
    create_tool_result_message,
    create_user_message,
)
from dsh.contracts.tools import ToolRunContext
from dsh.core.fork import fork_session
from dsh.credentials import CredentialStore, mask_credential, parse_dotenv
from dsh.guard import GENTLE_REMINDER, RepeatToolReminder, canonicalize_arguments
from dsh.llm.multi_provider import (
    AnthropicAdapter,
    MultiProviderManager,
    OpenAICompatibleAdapter,
)
from dsh.llm.runtime import LlmRuntime
from dsh.session.persistence_jsonl import JsonlSessionStore
from dsh.spill import SpillStore, format_spill_notice, has_spill_notice
from dsh.tools.errors import FsError
from dsh.tools.patch_tool import ApplyPatchTool, PatchParseError, apply_hunks, parse_patch
from dsh.tools.pipeline import ToolPipeline
from dsh.tools.read_image import (
    MAX_IMAGE_BYTES,
    ReadImageTool,
    parse_image_dimensions,
    sniff_image_media_type,
)
from dsh.tools.registry import ToolRegistry


# ===========================================================================
# Helpers for synthetic valid image headers (stdlib only)
# ===========================================================================


def _make_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _make_gif(width: int, height: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def _make_jpeg(width: int, height: int) -> bytes:
    # SOI + APP0 (minimal) + SOF0 with height/width + EOI
    app0 = b"\xff\xe0" + struct.pack(">H", 4) + b"JF"
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _make_webp_vp8x(width: int, height: int) -> bytes:
    w_bytes = (width - 1).to_bytes(3, "little")
    h_bytes = (height - 1).to_bytes(3, "little")
    payload = b"\x00\x00\x00\x00" + w_bytes + h_bytes
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload


def _make_webp_vp8l(width: int, height: int) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8L" + struct.pack("<I", len(payload)) + payload


def _make_webp_vp8(width: int, height: int) -> bytes:
    frame_header = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height)
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(frame_header)) + b"WEBP" + b"VP8 " + struct.pack("<I", len(frame_header)) + frame_header


def _mock_sse_client(
    lines: list[str],
    *,
    status_code: int = 200,
    captured: list[dict[str, Any]] | None = None,
    raw_body: str | None = None,
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(
                {
                    "url": str(request.url),
                    "headers": dict(request.headers),
                    "body": json.loads(request.content.decode("utf-8")) if request.content else None,
                }
            )
        if status_code >= 400:
            return httpx.Response(status_code=status_code, text=raw_body or "")
        body = ("\n".join(lines) + "\n").encode("utf-8")
        return httpx.Response(
            status_code=status_code,
            content=body,
            headers={"content-type": "text/event-stream"},
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ===========================================================================
# 1. Credentials store
# ===========================================================================


class TestCredentialStore:
    def test_precedence_file_over_env_over_dotenv(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        cwd = tmp_path / "project"
        home.mkdir()
        cwd.mkdir()

        (home / ".env").write_text('DEEPSEEK_API_KEY="from-home-dotenv"\nONLY_HOME=home-val\n', encoding="utf-8")
        (cwd / ".env").write_text("export DEEPSEEK_API_KEY='from-project-dotenv'\nONLY_PROJ=proj-val\n", encoding="utf-8")

        env = {"DEEPSEEK_API_KEY": "sk-from-process-env-1234567890"}
        store = CredentialStore(home=home, cwd=cwd, env=env)

        # 1. Process env beats .env files
        resolved = store.resolve("DEEPSEEK_API_KEY")
        assert resolved is not None
        assert resolved.value == "sk-from-process-env-1234567890"
        assert resolved.source == "env"

        # 2. Project .env beats user .env
        assert store.resolve("ONLY_PROJ") is not None
        assert store.resolve("ONLY_PROJ").source == "project-env"  # type: ignore[union-attr]
        assert store.resolve("ONLY_HOME").source == "user-env"  # type: ignore[union-attr]

        # 3. Managed file beats process env
        store.set("DEEPSEEK_API_KEY", "sk-managedfile1234567890abcd")
        assert store.get("DEEPSEEK_API_KEY") == "sk-managedfile1234567890abcd"
        assert store.resolve("DEEPSEEK_API_KEY").source == "file"  # type: ignore[union-attr]

        # 4. Deleting from managed file exposes env fallback again
        assert store.delete("DEEPSEEK_API_KEY") is True
        assert store.delete("DEEPSEEK_API_KEY") is False
        assert store.get("DEEPSEEK_API_KEY") == "sk-from-process-env-1234567890"
        assert store.resolve("DEEPSEEK_API_KEY").source == "env"  # type: ignore[union-attr]

    def test_yaml_and_json_roundtrip_and_masking(self, tmp_path: Path) -> None:
        yaml_path = tmp_path / ".credentials.yaml"
        yaml_store = CredentialStore(home=tmp_path, path=yaml_path, env={})
        yaml_store.set("OPENAI_API_KEY", "sk-proj1234567890abcdefghij")
        yaml_store.set("SHORT_KEY", "tiny")

        reloaded = CredentialStore(home=tmp_path, path=yaml_path, env={})
        assert reloaded.get("OPENAI_API_KEY") == "sk-proj1234567890abcdefghij"
        assert reloaded.get("SHORT_KEY") == "tiny"

        # Secret masking: long key reveals prefix+5 and last 4; short key masks all.
        masked_long = mask_credential("sk-proj1234567890abcdefghij")
        assert masked_long.startswith("sk-proj1")
        assert masked_long.endswith("ghij")
        assert "•" in masked_long
        assert len(masked_long) == len("sk-proj1234567890abcdefghij")
        assert mask_credential("tiny") == "••••"

        keys = reloaded.list_keys(extra_refs=["ANTHROPIC_API_KEY"])
        by_ref = {k.ref: k for k in keys}
        assert by_ref["OPENAI_API_KEY"].configured is True
        assert by_ref["OPENAI_API_KEY"].masked == masked_long
        assert "1234567890" not in (by_ref["OPENAI_API_KEY"].masked or "")
        assert by_ref["ANTHROPIC_API_KEY"].configured is False

        # JSON store also roundtrips cleanly
        json_path = tmp_path / ".credentials.json"
        json_store = CredentialStore(home=tmp_path, path=json_path, env={})
        json_store.set("CUSTOM_KEY", "tok_abcdef1234567890wxyz")
        assert CredentialStore(home=tmp_path, path=json_path, env={}).get("CUSTOM_KEY") == "tok_abcdef1234567890wxyz"

    def test_validation_and_dotenv_parser(self, tmp_path: Path) -> None:
        store = CredentialStore(home=tmp_path, env={})
        with pytest.raises(ValueError):
            store.set("bad-key-name", "secret")
        with pytest.raises(ValueError):
            store.set("VALID_KEY", "")

        parsed = parse_dotenv('# comment\nA=1 # trailing\nexport B="hello\\nworld"\nC=\'single\'\nEMPTY=\n')
        assert parsed == {"A": "1", "B": "hello\nworld", "C": "single"}


# ===========================================================================
# 2. Multi-provider LLM adapters & manager
# ===========================================================================


class TestMultiProvider:
    @pytest.mark.asyncio
    async def test_openai_compatible_adapter_reasoning_images_tools_and_usage(self) -> None:
        captured: list[dict[str, Any]] = []
        sse_lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"Think step 1."}}]}',
            "",
            'data: {"choices":[{"delta":{"content":"Hello "}}]}',
            "",
            'data: {"choices":[{"delta":{"content":"world!"}}]}',
            "",
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"read","arguments":"{\\"path\\":"}}]}}]}',
            "",
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"a.txt\\"}"}}]}}]}',
            "",
            'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":120,"completion_tokens":45,"total_tokens":165,"prompt_tokens_details":{"cached_tokens":20},"completion_tokens_details":{"reasoning_tokens":10}}}',
            "",
            "data: [DONE]",
            "",
        ]
        client = _mock_sse_client(sse_lines, captured=captured)
        adapter = OpenAICompatibleAdapter(
            provider="openai-custom",
            name="OpenAI Custom",
            base_url="https://api.example.com/v1",
            api_key="sk-test-initial",
            models=[{"id": "o3-mini", "name": "o3 Mini", "contextWindow": 200_000, "reasoningEfforts": ["low", "medium", "high"]}],
            client=client,
        )
        adapter.set_api_key("sk-test-rotated")
        assert adapter.available is True

        png_b64 = base64.b64encode(_make_png(4, 4)).decode("ascii")
        img_block = ImageBlock(
            attachment=ImageAttachmentRef(
                attachmentId="img-1", mediaType="image/png", bytes=16, width=4, height=4, name="pic.png"
            ),
            data=png_b64,
        )
        options = GenerateOptions(
            provider="openai-custom",
            model="o3-mini",
            system="You are helpful.",
            reasoningEffort="high",
            messages=[create_user_message([TextBlock(text="Describe this"), img_block])],
            tools=[ToolSchema(name="read", description="Read a file", parameters={"type": "object", "properties": {"path": {"type": "string"}}})],
        )

        chunks = [c async for c in adapter.stream(options)]
        await client.aclose()

        # Verify request payload
        assert len(captured) == 1
        req = captured[0]
        assert req["url"] == "https://api.example.com/v1/chat/completions"
        assert req["headers"]["authorization"] == "Bearer sk-test-rotated"
        assert req["body"]["reasoning_effort"] == "high"
        user_msg = req["body"]["messages"][1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], list)
        assert user_msg["content"][1]["type"] == "image_url"
        assert user_msg["content"][1]["image_url"]["url"] == f"data:image/png;base64,{png_b64}"

        # Verify streamed chunks
        assert any(isinstance(c, ReasoningDeltaChunk) and c.text == "Think step 1." for c in chunks)
        assert "".join(c.text for c in chunks if isinstance(c, TextDeltaChunk)) == "Hello world!"
        tool_ends = [c for c in chunks if isinstance(c, BlockEndChunk) and isinstance(c.block, ToolCallBlock)]
        assert len(tool_ends) == 1
        assert tool_ends[0].block.id == "call_1"  # type: ignore[union-attr]
        assert tool_ends[0].block.name == "read"  # type: ignore[union-attr]
        assert tool_ends[0].block.arguments == '{"path":"a.txt"}'  # type: ignore[union-attr]

        usage_chunks = [c for c in chunks if isinstance(c, UsageChunk)]
        assert len(usage_chunks) == 1
        assert usage_chunks[0].usage.inputTokens == 100  # 120 - 20 cached
        assert usage_chunks[0].usage.cacheReadTokens == 20
        assert usage_chunks[0].usage.reasoningTokens == 10
        assert isinstance(chunks[-1], FinishChunk)
        assert isinstance(chunks[-1].reason, ToolCallsFinishReason)

    @pytest.mark.asyncio
    async def test_openai_error_classification(self) -> None:
        runtime = LlmRuntime()
        ctx_client = _mock_sse_client(
            [], status_code=400, raw_body='{"error":{"message":"This model\'s maximum context length is 128000 tokens"}}'
        )
        quota_client = _mock_sse_client(
            [], status_code=429, raw_body='{"error":{"message":"You exceeded your current quota, insufficient_quota"}}'
        )
        runtime.register(
            OpenAICompatibleAdapter("p-ctx", "Ctx", "https://api.example.com/v1", "sk-1", [{"id": "m"}], client=ctx_client)
        )
        runtime.register(
            OpenAICompatibleAdapter("p-quota", "Quota", "https://api.example.com/v1", "sk-1", [{"id": "m"}], client=quota_client)
        )

        ctx_chunks = [c async for c in runtime.stream(GenerateOptions(provider="p-ctx", model="m", messages=[]))]
        quota_chunks = [c async for c in runtime.stream(GenerateOptions(provider="p-quota", model="m", messages=[]))]
        await ctx_client.aclose()
        await quota_client.aclose()

        assert isinstance(ctx_chunks[-1], FinishChunk)
        assert isinstance(ctx_chunks[-1].reason, ErrorFinishReason)
        assert ctx_chunks[-1].reason.failure.code == "CONTEXT_WINDOW_EXCEEDED"

        assert isinstance(quota_chunks[-1], FinishChunk)
        assert isinstance(quota_chunks[-1].reason, ErrorFinishReason)
        assert quota_chunks[-1].reason.failure.code == "INSUFFICIENT_QUOTA"

    @pytest.mark.asyncio
    async def test_anthropic_adapter_sse_and_cache_usage(self) -> None:
        captured: list[dict[str, Any]] = []
        sse_lines = [
            "event: message_start",
            'data: {"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":50,"cache_read_input_tokens":400,"cache_creation_input_tokens":150,"output_tokens":1}}}',
            "",
            "event: content_block_start",
            'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}',
            "",
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Let me inspect."}}',
            "",
            "event: content_block_stop",
            'data: {"type":"content_block_stop","index":0}',
            "",
            "event: content_block_start",
            'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}',
            "",
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Checking file."}}',
            "",
            "event: content_block_stop",
            'data: {"type":"content_block_stop","index":1}',
            "",
            "event: content_block_start",
            'data: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"toolu_01","name":"read","input":{}}}',
            "",
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":"}}',
            "",
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"\\"README.md\\"}"}}',
            "",
            "event: content_block_stop",
            'data: {"type":"content_block_stop","index":2}',
            "",
            "event: message_delta",
            'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":75}}',
            "",
            "event: message_stop",
            'data: {"type":"message_stop"}',
            "",
        ]
        client = _mock_sse_client(sse_lines, captured=captured)
        adapter = AnthropicAdapter(
            provider="anthropic",
            name="Anthropic",
            base_url="https://api.anthropic.com",
            api_key="sk-ant-test",
            models=[{"id": "claude-sonnet-4-5", "name": "Claude Sonnet 4.5", "contextWindow": 200_000}],
            client=client,
        )

        options = GenerateOptions(
            provider="anthropic",
            model="claude-sonnet-4-5",
            system="Be concise.",
            reasoningEffort="low",
            messages=[create_user_message([TextBlock(text="Read README")])],
            tools=[ToolSchema(name="read", description="Read file", parameters={"type": "object", "properties": {"path": {"type": "string"}}})],
        )
        chunks = [c async for c in adapter.stream(options)]
        await client.aclose()

        assert captured[0]["url"] == "https://api.anthropic.com/v1/messages"
        assert captured[0]["headers"]["x-api-key"] == "sk-ant-test"
        assert captured[0]["body"]["system"] == "Be concise."
        assert captured[0]["body"]["thinking"]["type"] == "enabled"
        assert captured[0]["body"]["tools"][0]["input_schema"]["type"] == "object"

        reasoning = [c for c in chunks if isinstance(c, BlockEndChunk) and isinstance(c.block, ReasoningBlock)]
        texts = [c for c in chunks if isinstance(c, BlockEndChunk) and isinstance(c.block, TextBlock)]
        tools = [c for c in chunks if isinstance(c, BlockEndChunk) and isinstance(c.block, ToolCallBlock)]
        assert reasoning[0].block.text == "Let me inspect."  # type: ignore[union-attr]
        assert texts[0].block.text == "Checking file."  # type: ignore[union-attr]
        assert tools[0].block.id == "toolu_01"  # type: ignore[union-attr]
        assert tools[0].block.arguments == '{"path":"README.md"}'  # type: ignore[union-attr]

        usage = [c for c in chunks if isinstance(c, UsageChunk)][0].usage
        assert usage.inputTokens == 50
        assert usage.outputTokens == 75
        assert usage.cacheReadTokens == 400
        assert usage.cacheWriteTokens == 150
        assert usage.totalTokens == 675
        assert isinstance(chunks[-1], FinishChunk)
        assert isinstance(chunks[-1].reason, ToolCallsFinishReason)

    def test_multi_provider_manager_reload_and_disposers(self, tmp_path: Path) -> None:
        creds = CredentialStore(home=tmp_path, env={})
        creds.set("OPENAI_KEY", "sk-openai-1234567890abcdef")
        creds.set("ANTHROPIC_KEY", "sk-ant-1234567890abcdef")
        creds.set("DS_KEY", "sk-ds-1234567890abcdef")

        runtime = LlmRuntime()
        manager = MultiProviderManager(runtime, creds)

        ids = manager.reload(
            [
                {
                    "id": "my-openai",
                    "name": "My OpenAI",
                    "protocol": "openai",
                    "baseUrl": "https://api.openai.com/v1",
                    "apiKeyRef": "OPENAI_KEY",
                    "models": [{"id": "gpt-4o", "name": "GPT-4o"}],
                },
                {
                    "id": "my-claude",
                    "name": "My Claude",
                    "protocol": "anthropic",
                    "baseUrl": "https://api.anthropic.com",
                    "apiKeyRef": "ANTHROPIC_KEY",
                    "models": [{"id": "claude-sonnet-4-5", "name": "Claude Sonnet"}],
                },
                {
                    "id": "my-ds",
                    "name": "My DeepSeek",
                    "protocol": "deepseek",
                    "baseUrl": "https://api.deepseek.com",
                    "apiKeyRef": "DS_KEY",
                    "models": [{"id": "deepseek-chat", "name": "DeepSeek Chat"}],
                },
            ]
        )
        assert ids == ["my-openai", "my-claude", "my-ds"]
        assert runtime.has_provider("my-openai")
        assert runtime.has_provider("my-claude")
        assert runtime.has_provider("my-ds")
        assert runtime.adapter_for("my-openai").api_key == "sk-openai-1234567890abcdef"
        assert len(runtime.list_models()) == 3

        # Rotate key and refresh credentials in place
        creds.set("OPENAI_KEY", "sk-openai-rotated-999999")
        manager.refresh_credentials()
        assert runtime.adapter_for("my-openai").api_key == "sk-openai-rotated-999999"

        # Reload with a subset disposes removed providers cleanly
        manager.reload(
            [
                {
                    "id": "my-claude",
                    "name": "Claude Updated",
                    "protocol": "anthropic",
                    "baseUrl": "https://api.anthropic.com",
                    "apiKeyRef": "ANTHROPIC_KEY",
                    "models": ["claude-opus-4"],
                }
            ]
        )
        assert not runtime.has_provider("my-openai")
        assert not runtime.has_provider("my-ds")
        assert runtime.has_provider("my-claude")
        assert runtime.list_models()[0].id == "claude-opus-4"

        manager.dispose()
        assert not runtime.has_provider("my-claude")


# ===========================================================================
# 3. Context: agent instructions & time/working-directory context
# ===========================================================================


class TestContextBuilders:
    def test_load_agent_instructions_walks_git_root_dedups_and_caps(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        sub = repo / "packages" / "app"
        sub.mkdir(parents=True)
        (repo / ".git").mkdir()

        # Root has identical AGENTS.md and CLAUDE.md -> deduplicated to one
        (repo / "AGENTS.md").write_text("Root instruction alpha.\n", encoding="utf-8")
        (repo / "CLAUDE.md").write_text("  Root instruction alpha.  \n", encoding="utf-8")
        # Subdirectory adds more specific instructions
        (sub / "AGENTS.md").write_text("Sub instruction beta.\n", encoding="utf-8")
        (sub / "CLAUDE.md").write_text("Sub claude gamma.\n", encoding="utf-8")

        result = load_agent_instruction_set(sub)
        assert "<system-reminder>" in result.text
        assert "</system-reminder>" in result.text
        assert "Root instruction alpha." in result.text
        assert "Sub instruction beta." in result.text
        assert "Sub claude gamma." in result.text
        # Root duplicate was dropped, leaving 3 files in broadest-to-specific order
        assert [f.display_path for f in result.files] == [
            "AGENTS.md",
            "packages/app/AGENTS.md",
            "packages/app/CLAUDE.md",
        ]

        # Strict UTF-8 byte cap keeps most specific instructions and stays <= max_bytes
        big_root = repo / "AGENTS.md"
        big_root.write_text("R" * 4000, encoding="utf-8")
        capped = load_agent_instructions(sub, max_bytes=600)
        assert len(capped.encode("utf-8")) <= 600
        assert "Sub claude gamma." in capped
        assert "omitted AGENTS.md" in capped

        # Empty directory without instruction files returns ""
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        assert load_agent_instructions(empty_dir) == ""

    def test_time_and_working_directory_context(self, tmp_path: Path) -> None:
        fixed = datetime(2026, 12, 8, 9, 30, 0, tzinfo=timezone.utc)
        time_section = build_time_context(fixed, time_zone="UTC")
        assert "2026-12-08T09:30:00+00:00[UTC]" in time_section
        assert "Tuesday" in time_section

        step_section = build_time_context(fixed, time_zone="UTC", turn=2, step=1, elapsed_ms=3_725_000)
        assert "turn 2, step 1" in step_section
        assert "1h 2m 5s" in step_section
        assert format_duration(90_061_000) == "1d 1h 1m 1s"

        repo = tmp_path / "work"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/feature/phase2\n", encoding="utf-8")
        wd_section = build_working_directory_context(repo)
        assert str(repo.resolve()) in wd_section
        assert "feature/phase2" in wd_section


# ===========================================================================
# 4. Spill store & policy
# ===========================================================================


class TestSpillStore:
    def test_spill_below_and_above_threshold(self, tmp_path: Path) -> None:
        store = SpillStore(tmp_path / "spills", max_inline_tokens=100)  # 400 chars inline limit

        short_res = store.maybe_spill("sess-1", "call-1", "short output")
        assert short_res.spilled is False
        assert short_res.text == "short output"
        assert short_res.path is None
        assert has_spill_notice(short_res.text) is False

        big_text = "\n".join(f"line-{i:04d}: " + ("x" * 40) for i in range(50))
        big_res = store.maybe_spill("sess-1", "call-2", big_text)
        assert big_res.spilled is True
        assert big_res.path is not None
        assert big_res.path.is_file()
        assert big_res.path.read_text(encoding="utf-8") == big_text
        assert big_res.path.name == "call-2.txt"
        assert big_res.path.parent.name == "sess-1"
        assert has_spill_notice(big_res.text) is True
        assert format_spill_notice(big_res.path) in big_res.text
        assert len(big_res.text) < len(big_text)

        # Already-spilled text is never double-spilled
        again = store.maybe_spill("sess-1", "call-3", big_res.text)
        assert again.spilled is False

        # Also recognizes TS spill-policy notice format
        ts_notice = "preview\n\n(Omitted 1200 bytes. Full formatted result stored at: /tmp/x.txt. Read ranges with read.)"
        assert has_spill_notice(ts_notice) is True

        # Path traversal characters in session/call ids stay safely confined inside root
        evil = store.maybe_spill("../escape", "../../evil", "y" * 1000)
        assert evil.path is not None
        assert str(evil.path.resolve()).startswith(str((tmp_path / "spills").resolve()))


# ===========================================================================
# 5. Repeat-tool reminder guard
# ===========================================================================


class TestRepeatToolReminder:
    def test_thresholds_exclude_restart_and_canonicalization(self) -> None:
        guard = RepeatToolReminder()
        sid = "session-a"

        # 1st and 2nd calls (different key order / JSON string form) -> canonicalize identically, no trigger yet
        assert guard.observe(sid, "read", {"path": "a.py", "offset": 1}) is None
        assert guard.observe(sid, "read", '{"offset": 1, "path": "a.py"}') is None

        # Excluded tool is transparent (neither counts nor resets)
        assert guard.observe(sid, "todo_write", {"items": []}) is None
        assert guard.count_for(sid) == 2

        # 3rd identical call -> gentle reminder
        r3 = guard.observe(sid, "read", {"offset": 1, "path": "a.py"})
        assert r3 is not None
        assert isinstance(r3, UserMessage)
        assert r3.content[0].text == GENTLE_REMINDER  # type: ignore[union-attr]

        # 4th -> None, 5th -> detailed reminder
        assert guard.observe(sid, "read", {"path": "a.py", "offset": 1}) is None
        r5 = guard.observe(sid, "read", {"path": "a.py", "offset": 1})
        assert r5 is not None
        assert "consecutive_calls: 5" in r5.content[0].text  # type: ignore[union-attr]
        assert "- tool: read" in r5.content[0].text  # type: ignore[union-attr]

        # Failed restart_after tool does NOT reset the chain
        assert guard.observe(sid, "wait_agent", {"id": "a1"}, is_error=True) is None
        assert guard.count_for(sid) == 1  # switched key to wait_agent

        # Restart after successful wait_agent clears chain completely
        guard.observe(sid, "grep", {"pattern": "foo"})
        guard.observe(sid, "grep", {"pattern": "foo"})
        assert guard.count_for(sid) == 2
        assert guard.observe(sid, "wait_agent", {"id": "a1"}, is_error=False) is None
        assert guard.count_for(sid) == 0

        # Canonicalization check
        assert canonicalize_arguments({"b": [2, 1], "a": {"y": 1, "x": 2}}) == '{"a":{"x":2,"y":1},"b":[2,1]}'

    def test_invalid_thresholds_fail_loud(self) -> None:
        with pytest.raises(ValueError):
            RepeatToolReminder(thresholds=[])
        with pytest.raises(ValueError):
            RepeatToolReminder(thresholds=[1, 3])
        with pytest.raises(ValueError):
            RepeatToolReminder(thresholds=[3, 3])


# ===========================================================================
# 6. ApplyPatchTool
# ===========================================================================


class TestApplyPatchTool:
    @pytest.mark.asyncio
    async def test_add_update_move_delete_and_meta(self, tmp_path: Path) -> None:
        (tmp_path / "existing.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (tmp_path / "obsolete.txt").write_text("remove me\n", encoding="utf-8")
        (tmp_path / "rename_me.txt").write_text("line 1\nline 2\n", encoding="utf-8")

        patch = "\n".join(
            [
                "*** Begin Patch",
                "*** Add File: created/new.txt",
                "+hello",
                "+world",
                "*** Update File: existing.txt",
                "@@",
                " alpha",
                "-beta",
                "+BETA",
                " gamma",
                "*** Update File: rename_me.txt",
                "*** Move to: moved/renamed.txt",
                "@@",
                " line 1",
                "-line 2",
                "+line TWO",
                "*** Delete File: obsolete.txt",
                "*** End Patch",
            ]
        )

        registry = ToolRegistry()
        registry.register(ApplyPatchTool())
        pipeline = ToolPipeline(registry, cwd=str(tmp_path))
        result = await pipeline.execute(
            call_id="c-patch",
            name="apply_patch",
            arguments=json.dumps({"input": patch}),
            session_id="s-1",
        )

        assert result.isError is False
        assert (tmp_path / "created" / "new.txt").read_text(encoding="utf-8") == "hello\nworld\n"
        assert (tmp_path / "existing.txt").read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"
        assert not (tmp_path / "rename_me.txt").exists()
        assert (tmp_path / "moved" / "renamed.txt").read_text(encoding="utf-8") == "line 1\nline TWO\n"
        assert not (tmp_path / "obsolete.txt").exists()

        assert result.meta["card"] == "diff"
        assert isinstance(result.meta["diffs"], list) and len(result.meta["diffs"]) >= 3
        assert len(result.meta["files"]) == 4
        text = result.content[0].text  # type: ignore[union-attr]
        assert "A created/new.txt" in text
        assert "M existing.txt" in text
        assert "M moved/renamed.txt" in text
        assert "D obsolete.txt" in text

    @pytest.mark.asyncio
    async def test_preflight_atomic_rejection_and_sandbox_confinement(self, tmp_path: Path) -> None:
        (tmp_path / "keep.txt").write_text("unchanged\n", encoding="utf-8")
        tool = ApplyPatchTool()
        ctx = ToolRunContext(call_id="c1", name="apply_patch", arguments={}, cwd=str(tmp_path))

        # Patch with valid first op + failing second op must modify NOTHING
        bad_hunk_patch = "\n".join(
            [
                "*** Begin Patch",
                "*** Add File: should_not_exist.txt",
                "+nope",
                "*** Update File: keep.txt",
                "@@",
                "-does not match",
                "+replacement",
                "*** End Patch",
            ]
        )
        with pytest.raises(FsError) as exc_info:
            await tool.execute({"input": bad_hunk_patch}, ctx)
        assert exc_info.value.code == "FS_EDIT_NOT_FOUND"
        assert not (tmp_path / "should_not_exist.txt").exists()
        assert (tmp_path / "keep.txt").read_text(encoding="utf-8") == "unchanged\n"

        # Workspace escape outside writable_roots (workspace + platform temp) is rejected with FS_SANDBOX_DENIED
        iso_tmp = tmp_path / "iso-tmp"
        iso_tmp.mkdir()
        import dsh.sandbox.roots as _roots_mod

        orig_gettempdir = _roots_mod.tempfile.gettempdir
        _roots_mod.tempfile.gettempdir = lambda: str(iso_tmp)  # type: ignore[assignment]
        try:
            escape_patch = "*** Begin Patch\n*** Add File: ../outside.txt\n+bad\n*** End Patch"
            with pytest.raises(FsError) as esc_info:
                await tool.execute({"input": escape_patch}, ctx)
            assert esc_info.value.code == "FS_SANDBOX_DENIED"
        finally:
            _roots_mod.tempfile.gettempdir = orig_gettempdir

        # Syntax error raises PatchParseError
        with pytest.raises(PatchParseError):
            parse_patch("not a patch")

        # Pure hunk fuzzy matching (trailing whitespace)
        hunks = parse_patch("*** Begin Patch\n*** Update File: a\n@@\n-foo\n+bar\n*** End Patch")[0].hunks
        applied = apply_hunks("foo   \nbaz\n", hunks)
        assert applied.ok is True
        assert applied.after == "bar\nbaz\n"


# ===========================================================================
# 7. ReadImageTool
# ===========================================================================


class TestReadImageTool:
    def test_header_dimension_parsing_all_formats(self) -> None:
        png = _make_png(640, 480)
        assert sniff_image_media_type(png) == "image/png"
        assert parse_image_dimensions(png) == (640, 480)

        gif = _make_gif(320, 240)
        assert sniff_image_media_type(gif) == "image/gif"
        assert parse_image_dimensions(gif) == (320, 240)

        jpeg = _make_jpeg(1024, 768)
        assert sniff_image_media_type(jpeg) == "image/jpeg"
        assert parse_image_dimensions(jpeg) == (1024, 768)

        webp_x = _make_webp_vp8x(800, 600)
        assert sniff_image_media_type(webp_x) == "image/webp"
        assert parse_image_dimensions(webp_x) == (800, 600)

        webp_l = _make_webp_vp8l(123, 456)
        assert parse_image_dimensions(webp_l) == (123, 456)

        webp_v = _make_webp_vp8(512, 256)
        assert parse_image_dimensions(webp_v) == (512, 256)

    @pytest.mark.asyncio
    async def test_read_image_tool_pipeline_and_limits(self, tmp_path: Path) -> None:
        png_bytes = _make_png(128, 64)
        (tmp_path / "logo.png").write_bytes(png_bytes)

        registry = ToolRegistry()
        registry.register(ReadImageTool())
        pipeline = ToolPipeline(registry, cwd=str(tmp_path))

        res = await pipeline.execute(
            call_id="c-img",
            name="read_image",
            arguments=json.dumps({"path": "logo.png"}),
            session_id="s-1",
        )
        assert res.isError is False
        assert res.meta == {
            "card": "read",
            "path": "logo.png",
            "mimeType": "image/png",
            "bytes": len(png_bytes),
            "width": 128,
            "height": 64,
        }
        assert len(res.content) == 2
        assert isinstance(res.content[0], TextBlock)
        assert "128x64 px" in res.content[0].text
        assert isinstance(res.content[1], ImageBlock)
        assert res.content[1].attachment.mediaType == "image/png"
        assert res.content[1].attachment.width == 128
        assert res.content[1].attachment.height == 64
        assert getattr(res.content[1], "data") == base64.b64encode(png_bytes).decode("ascii")

        # Oversized (>10 MiB) rejected cleanly
        small_cap_tool = ReadImageTool(max_bytes=10)
        ctx = ToolRunContext(call_id="c2", name="read_image", arguments={}, cwd=str(tmp_path))
        with pytest.raises(FsError) as over:
            await small_cap_tool.execute({"path": "logo.png"}, ctx)
        assert over.value.code == "IMAGE_TOO_LARGE"
        assert MAX_IMAGE_BYTES == 10 * 1024 * 1024

        # DSH 0.2.2-rc.5 fs-sandbox parity: reads pass through (missing file -> FS_NOT_FOUND)
        with pytest.raises(FsError) as esc:
            await ReadImageTool().execute({"path": "../secret.png"}, ctx)
        assert esc.value.code == "FS_NOT_FOUND"


# ===========================================================================
# 8. Session fork
# ===========================================================================


class TestForkSession:
    def test_fork_at_turn_and_open_turn_with_persistence(self, tmp_path: Path) -> None:
        store = JsonlSessionStore(tmp_path / "sessions")
        src = store.create(cwd=str(tmp_path), model="deepseek-flash", title="Original Session")

        # Turn 0 (completed)
        src.append("turn/start", TurnStartData(turn=0))
        src.append("request/context", RequestContext(provider="deepseek", model="deepseek-flash"))
        src.append("user/message", create_user_message([TextBlock(text="Hi turn 0")]))
        src.append("step/start", StepStartData(turn=0, step=1))
        src.append(
            "assistant/message",
            AssistantMessageData(
                turn=0,
                step=1,
                message=create_assistant_message([TextBlock(text="Hello back")], "deepseek", "deepseek-flash"),
            ),
        )
        src.append("step/end", StepEndData(turn=0, step=1))
        src.append("turn/end", TurnEndData(turn=0, reason={"kind": "completed"}))

        # Turn 1 (open with an unanswered tool call!)
        src.append("turn/start", TurnStartData(turn=1))
        src.append("user/message", create_user_message([TextBlock(text="Run tool in turn 1")]))
        src.append("step/start", StepStartData(turn=1, step=1))
        src.append(
            "assistant/message",
            AssistantMessageData(
                turn=1,
                step=1,
                message=create_assistant_message(
                    [ToolCallBlock(id="call-open-1", name="read", arguments='{"path":"a.txt"}')],
                    "deepseek",
                    "deepseek-flash",
                ),
            ),
        )
        src.append(
            "tool/call",
            ToolCallData(turn=1, step=1, callId="call-open-1", name="read", arguments='{"path":"a.txt"}'),
        )

        # 1. Fork up_to_turn=0 -> balanced, no ForkedTurnEnd needed, has session/end-seed(inherited=True)
        fork0 = fork_session(store, src, up_to_turn=0, title="Branch after turn 0")
        assert fork0.id != src.id
        assert fork0.header.parentSession == src.id
        assert fork0.header.isSeeded is True
        assert fork0.header.title == "Branch after turn 0"
        assert fork0.events[-1].type == "session/end-seed"
        assert fork0.events[-1].data.inherited is True
        assert len(fork0.derive_messages()) == 2  # user + assistant from turn 0

        # 2a. Default fork (omitted boundary) stops at last completed turn/end (0.2.2-rc.5 parity)
        fork_default = fork_session(store, src)
        assert fork_default.header.parentSession == src.id
        assert fork_default.header.isSeeded is True
        assert fork_default.header.title == "Original Session (fork)"
        assert fork_default.events[-1].type == "session/end-seed"
        assert len(fork_default.derive_messages()) == 2  # excludes open turn 1

        # 2b. Explicit mid-turn fork (up_to_seq=last_seq) closes dangling tool call, step/end, and turn/end(kind="forked")
        fork_open = fork_session(store, src, up_to_seq=src.last_seq)
        assert fork_open.header.parentSession == src.id
        assert fork_open.header.isSeeded is True
        assert fork_open.header.title == "Original Session (fork)"
        types = [e.type for e in fork_open.events]
        assert "session/end-seed" in types
        end_seed_idx = types.index("session/end-seed")
        tail = fork_open.events[end_seed_idx + 1 :]
        assert [e.type for e in tail] == ["tool/result", "step/end", "turn/end"]
        assert tail[0].data.message.isError is True
        assert tail[0].data.message.toolCallId == "call-open-1"
        assert tail[-1].data.reason.kind == "forked"

        # 3. Fork up_to_seq=2 (mid-turn 0 before step/start)
        fork_seq = fork_session(store, src, up_to_seq=2)
        assert fork_seq.events[3].type == "session/end-seed"
        assert fork_seq.events[-1].type == "turn/end"
        assert fork_seq.events[-1].data.reason.kind == "forked"

        # 4. Reload forked sessions from a fresh JsonlSessionStore to prove durable persistence
        store.close()
        reopened_store = JsonlSessionStore(tmp_path / "sessions")
        reloaded = reopened_store.get(fork_open.id)
        assert reloaded.header.parentSession == src.id
        assert reloaded.header.isSeeded is True
        assert reloaded.events[-1].type == "turn/end"
        assert reloaded.events[-1].data.reason.kind == "forked"
        reopened_store.close()

        # 5. Invalid boundary arguments raise ValueError
        with pytest.raises(ValueError):
            fork_session(store, src, up_to_turn=0, up_to_seq=0)
        with pytest.raises(ValueError):
            fork_session(store, src, up_to_seq=999)
        with pytest.raises(ValueError):
            fork_session(store, src, up_to_turn=5)
