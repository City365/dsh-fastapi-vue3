"""LLM layer: stream records, projection, runtime normalization, and adapters."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from dsh.contracts.errors import HarnessError
from dsh.contracts.llm import (
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    GenerateOptions,
    ReasoningDeltaChunk,
    StreamChunk,
    TextDeltaChunk,
    TimedStreamChunk,
    ToolCallDeltaChunk,
    UsageChunk,
    TextChunksRecord,
    ToolCallChunksRecord,
)
from dsh.contracts.messages import (
    TextBlock,
    ToolCallBlock,
    UserMessage,
    UserSource,
    create_assistant_message,
    create_tool_result_message,
    create_user_message,
)
from dsh.llm import (
    BlockAssembler,
    DeepSeekAdapter,
    LlmRuntime,
    MockAdapter,
    accumulate,
    expand,
    translate,
)
from dsh.llm.mock import CLOSING, OPENING


def _timed(time: int, chunk: StreamChunk) -> TimedStreamChunk:
    """Wrap one chunk with its stream timestamp.

    :param time: epoch milliseconds.
    :param chunk: the chunk to wrap.
    :returns: the timed chunk.
    """
    return TimedStreamChunk(time=time, chunk=chunk)


# ---------------------------------------------------------------------------
# stream_records
# ---------------------------------------------------------------------------


def test_accumulate_packs_delta_runs_and_keeps_raw_chunks() -> None:
    chunks = [
        _timed(100, BlockStartChunk(index=0, blockType="text")),
        _timed(110, TextDeltaChunk(index=0, text="he")),
        _timed(120, TextDeltaChunk(index=0, text="llo")),
        _timed(130, ReasoningDeltaChunk(index=1, text="why")),
        _timed(140, ToolCallDeltaChunk(index=2, id="call-1", name="bash", argumentsDelta="")),
        _timed(150, ToolCallDeltaChunk(index=2, id="call-1", name="bash", argumentsDelta='{"command":')),
        _timed(160, UsageChunk(usage={"inputTokens": 1, "outputTokens": 2})),
        _timed(170, FinishChunk(reason={"kind": "stop"})),
    ]
    records = accumulate(chunks)

    assert [record.type for record in records] == [
        "chunk",
        "text-chunks",
        "reasoning-chunks",
        "tool-call-chunks",
        "chunk",
        "chunk",
    ]
    text_run = records[1]
    assert isinstance(text_run, TextChunksRecord)
    assert text_run.time0 == 110
    assert text_run.dt == [10]
    assert text_run.texts == ["he", "llo"]
    tool_run = records[3]
    assert isinstance(tool_run, ToolCallChunksRecord)
    assert tool_run.id == "call-1"
    assert tool_run.name == "bash"
    assert tool_run.args == ["", '{"command":']


def test_expand_restores_exact_timed_chunks() -> None:
    chunks = [
        _timed(1000, BlockStartChunk(index=0, blockType="text")),
        _timed(1005, TextDeltaChunk(index=0, text="a")),
        _timed(1030, TextDeltaChunk(index=0, text="b")),
        _timed(1035, TextDeltaChunk(index=0, text="c")),
        _timed(1040, ToolCallDeltaChunk(index=1, id="call-9", name="read", argumentsDelta="{")),
        _timed(1045, ToolCallDeltaChunk(index=1, id="call-9", name="read", argumentsDelta="}")),
        _timed(1050, BlockEndChunk(index=1, block=ToolCallBlock(id="call-9", name="read", arguments="{}"))),
        _timed(1055, FinishChunk(reason={"kind": "tool-calls"})),
    ]
    restored = expand(accumulate(chunks))

    assert [(entry.time, entry.chunk.type) for entry in restored] == [
        (entry.time, entry.chunk.type) for entry in chunks
    ]
    assert [entry.chunk for entry in restored] == [entry.chunk for entry in chunks]


def test_expand_rejects_a_run_whose_gaps_do_not_match() -> None:
    with pytest.raises(ValueError):
        expand(
            [
                {
                    "type": "text-chunks",
                    "time0": 0,
                    "index": 0,
                    "dt": [1, 2],
                    "texts": ["a", "b"],
                }
            ]
        )


def test_accumulate_keeps_a_tool_call_chunk_without_identity_raw() -> None:
    records = accumulate([_timed(1, ToolCallDeltaChunk(index=0, id="", argumentsDelta="x"))])
    assert len(records) == 1
    assert records[0].type == "chunk"


# ---------------------------------------------------------------------------
# assembler
# ---------------------------------------------------------------------------


async def _mock_chunks(messages: list[object]) -> list[StreamChunk]:
    """Stream one mock call and collect its chunks.

    :param messages: the request's conversation.
    :returns: every chunk the adapter produced.
    """
    runtime = LlmRuntime()
    runtime.register(MockAdapter())
    options = GenerateOptions(provider="mock", model="mock-echo", messages=messages)
    return [chunk async for chunk in runtime.stream(options)]


async def test_mock_stream_event_order_and_tool_call() -> None:
    chunks = await _mock_chunks([])
    assert [chunk.type for chunk in chunks] == [
        "block-start",
        "text-delta",
        "text-delta",
        "text-delta",
        "block-end",
        "block-start",
        "tool-call-delta",
        "tool-call-delta",
        "block-end",
        "usage",
        "finish",
    ]
    assert isinstance(chunks[0], BlockStartChunk) and chunks[0].blockType == "text"
    assert chunks[-1].type == "finish" and chunks[-1].reason.kind == "tool-calls"

    assembler = BlockAssembler()
    for chunk in chunks:
        assembler.push(chunk)
    blocks = assembler.blocks()
    assert [block.type for block in blocks] == ["text", "tool-call"]
    assert isinstance(blocks[0], TextBlock) and blocks[0].text == "".join(OPENING)
    assert isinstance(blocks[1], ToolCallBlock)
    assert blocks[1].name == "bash"
    assert json.loads(blocks[1].arguments)["command"] == "echo mock"
    assert assembler.finish.kind == "tool-calls"
    assert assembler.usage is not None and assembler.usage.outputTokens == len(OPENING)


async def test_mock_settles_after_a_tool_result() -> None:
    tool_result = create_tool_result_message("call-mock-1", [TextBlock(text="hi")], False)
    chunks = await _mock_chunks([create_user_message([TextBlock(text="go")]), tool_result])
    assert [chunk.type for chunk in chunks] == [
        "block-start",
        "text-delta",
        "text-delta",
        "block-end",
        "usage",
        "finish",
    ]
    assert chunks[-1].reason.kind == "stop"

    assembler = BlockAssembler()
    for chunk in chunks:
        assembler.push(chunk)
    assert [block.type for block in assembler.blocks()] == ["text"]
    assert assembler.finish.kind == "stop"


async def test_mock_reports_cancellation() -> None:
    runtime = LlmRuntime()
    runtime.register(MockAdapter())
    cancelled = asyncio.Event()
    cancelled.set()
    options = GenerateOptions(provider="mock", model="mock-echo", messages=[], signal=cancelled)
    chunks = [chunk async for chunk in runtime.stream(options)]
    assert len(chunks) == 1
    assert chunks[0].reason.kind == "aborted"


# ---------------------------------------------------------------------------
# runtime
# ---------------------------------------------------------------------------


class _FailingAdapter:
    """Adapter that always raises, to prove runtime normalization."""

    provider = "boom"
    name = "Boom"

    def list_models(self) -> list:
        """Advertise nothing.

        :returns: an empty catalogue.
        """
        return []

    def stream(self, options: GenerateOptions):
        """Return a generator that fails on its first step.

        :param options: the request.
        :returns: the failing generator.
        """

        async def generate():
            raise HarnessError("provider exploded", "PROVIDER_ERROR")
            yield  # pragma: no cover - unreachable

        return generate()


async def test_runtime_normalizes_adapter_failure_to_error_finish() -> None:
    runtime = LlmRuntime()
    runtime.register(_FailingAdapter())
    options = GenerateOptions(provider="boom", model="anything")
    chunks = [chunk async for chunk in runtime.stream(options)]
    assert len(chunks) == 1
    assert chunks[0].type == "finish"
    assert chunks[0].reason.kind == "error"
    assert chunks[0].reason.failure.code == "PROVIDER_ERROR"
    assert chunks[0].reason.failure.message == "provider exploded"


def test_runtime_rejects_duplicate_and_unknown_routes() -> None:
    runtime = LlmRuntime()
    runtime.register(MockAdapter())
    with pytest.raises(HarnessError) as duplicate:
        runtime.register(MockAdapter())
    assert duplicate.value.code == "DUPLICATE_ADAPTER"
    with pytest.raises(HarnessError) as unknown:
        runtime.resolve_model("nope", "m")
    assert unknown.value.code == "NO_ADAPTER"


def test_runtime_lists_providers_and_models() -> None:
    runtime = LlmRuntime()
    dispose = runtime.register(MockAdapter())
    assert [provider.id for provider in runtime.list_providers()] == ["mock"]
    models = runtime.list_models()
    assert [model.id for model in models] == ["mock-echo"]
    assert models[0].context is not None and models[0].context.contextWindow == 200_000
    dispose()
    assert runtime.list_providers() == []


def test_runtime_register_is_all_or_nothing() -> None:
    runtime = LlmRuntime()
    runtime.register(MockAdapter())

    class _TwoRoutesMock(MockAdapter):
        """Adapter declaring a route conflict with an existing registration."""

        providers = ["fresh", "mock"]

    with pytest.raises(HarnessError):
        runtime.register(_TwoRoutesMock())
    # The rejected registration left no route behind, including its valid one.
    assert [provider.id for provider in runtime.list_providers()] == ["mock"]


# ---------------------------------------------------------------------------
# translate
# ---------------------------------------------------------------------------


def test_translate_projects_system_assistant_tool_calls_and_results() -> None:
    user = create_user_message([TextBlock(text="hello")])
    assistant = create_assistant_message(
        [
            TextBlock(text="running it"),
            ToolCallBlock(id="call-1", name="bash", arguments='{"command":"ls"}'),
        ],
        "deepseek",
        "deepseek-chat",
    )
    tool_result = create_tool_result_message("call-1", [TextBlock(text="a.txt")], False)
    options = GenerateOptions(
        provider="deepseek",
        model="deepseek-chat",
        messages=[user, assistant, tool_result],
        system="You are helpful.",
    )

    messages = translate(options)

    assert messages[0] == {"role": "system", "content": "You are helpful."}
    assert messages[1] == {"role": "user", "content": "hello"}
    assert messages[2]["role"] == "assistant"
    assert messages[2]["content"] == "running it"
    assert messages[2]["tool_calls"][0]["id"] == "call-1"
    assert json.loads(messages[2]["tool_calls"][0]["function"]["arguments"]) == {"command": "ls"}
    assert messages[3] == {"role": "tool", "tool_call_id": "call-1", "content": "a.txt"}


def test_translate_marks_error_tool_results() -> None:
    assistant = create_assistant_message(
        [ToolCallBlock(id="call-2", name="bash", arguments="{}")],
        "p",
        "m",
    )
    failed = create_tool_result_message("call-2", [TextBlock(text="boom")], True)
    messages = translate(GenerateOptions(provider="p", model="m", messages=[assistant, failed]))
    assert messages[1] == {"role": "tool", "tool_call_id": "call-2", "content": "Error: boom"}


def test_translate_accepts_plain_mappings() -> None:
    user = create_user_message([TextBlock(text="hi")])
    payload = user.model_dump(by_alias=True)
    messages = translate(GenerateOptions(provider="p", model="m", messages=[payload]))
    assert messages == [{"role": "user", "content": "hi"}]


# ---------------------------------------------------------------------------
# deepseek adapter
# ---------------------------------------------------------------------------


def _sse(*frames: str) -> bytes:
    """Build an SSE body from JSON frames.

    :param frames: JSON text of each frame.
    :returns: the encoded response body.
    """
    lines = [f"data: {frame}\n\n" for frame in frames]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def _client(handler) -> httpx.AsyncClient:
    """Build one client over a mock transport.

    :param handler: the transport handler.
    :returns: the async client.
    """
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_deepseek_translates_openai_sse_into_chunks() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            content=_sse(
                '{"choices":[{"index":0,"delta":{"reasoning_content":"think"},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{"content":"Hello"},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{"content":" world"},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1",'
                '"type":"function","function":{"name":"bash","arguments":"{\\"command\\""}}]},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
                '"function":{"arguments":":\\"echo hi\\"}"}}]},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}',
                '{"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,'
                '"total_tokens":15,"prompt_cache_hit_tokens":4}}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    adapter = DeepSeekAdapter(api_key="k-test", client=_client(handler))
    runtime = LlmRuntime()
    runtime.register(adapter)
    options = GenerateOptions(
        provider="deepseek",
        model="deepseek-chat",
        messages=[create_user_message([TextBlock(text="go")])],
        system="sys",
        tools=[{"name": "bash", "description": "run", "parameters": {"type": "object", "properties": {}}}],
        temperature=0.2,
        maxTokens=256,
    )
    chunks = [chunk async for chunk in runtime.stream(options)]

    types = [chunk.type for chunk in chunks]
    assert types == [
        "block-start",
        "reasoning-delta",
        "block-start",
        "text-delta",
        "text-delta",
        "block-start",
        "tool-call-delta",
        "tool-call-delta",
        "block-end",
        "block-end",
        "block-end",
        "usage",
        "finish",
    ]
    assert chunks[-1].reason.kind == "tool-calls"

    usage = chunks[-2].usage
    assert usage.inputTokens == 6  # uncached remainder: 10 - 4
    assert usage.cacheReadTokens == 4
    assert usage.outputTokens == 5
    assert usage.totalTokens == 15

    assembler = BlockAssembler()
    for chunk in chunks:
        assembler.push(chunk)
    blocks = assembler.blocks()
    assert [block.type for block in blocks] == ["reasoning", "text", "tool-call"]
    assert blocks[1].text == "Hello world"
    assert json.loads(blocks[2].arguments) == {"command": "echo hi"}

    assert captured["url"] == "https://api.deepseek.com/chat/completions"
    assert captured["auth"] == "Bearer k-test"
    body = captured["body"]
    assert body["stream"] is True
    assert body["model"] == "deepseek-chat"
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == 256
    assert body["tools"][0]["function"]["name"] == "bash"
    assert body["messages"][0] == {"role": "system", "content": "sys"}


async def test_deepseek_maps_http_failure_to_error_finish() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    runtime = LlmRuntime()
    runtime.register(DeepSeekAdapter(api_key="bad", client=_client(handler)))
    chunks = [
        chunk
        async for chunk in runtime.stream(GenerateOptions(provider="deepseek", model="deepseek-chat"))
    ]
    assert len(chunks) == 1
    reason = chunks[0].reason
    assert reason.kind == "error"
    assert reason.failure.code == "AUTH"
    assert reason.failure.status == 401
    assert "invalid api key" in reason.failure.message


async def test_deepseek_without_a_key_reports_missing_credential(monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    adapter = DeepSeekAdapter()
    assert adapter.available is False
    runtime = LlmRuntime()
    runtime.register(adapter)
    chunks = [
        chunk
        async for chunk in runtime.stream(GenerateOptions(provider="deepseek", model="deepseek-chat"))
    ]
    assert chunks[-1].reason.kind == "error"
    assert chunks[-1].reason.failure.code == "MISSING_CREDENTIAL"


def test_deepseek_reads_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://gateway.example/v1")
    adapter = DeepSeekAdapter()
    assert adapter.available is True
    assert adapter._url() == "https://gateway.example/v1/chat/completions"
    # Catalog order is a product choice; the contract is that every advertised
    # model resolves, and that the default call config's route is among them.
    advertised = {model.id for model in adapter.list_models()}
    assert "deepseek-chat" in advertised
    resolved = adapter.resolve_model("deepseek", "deepseek-chat")
    assert resolved.id == "deepseek-chat"
    assert resolved.context is not None and resolved.context.contextWindow > 0


def test_user_message_source_defaults_to_user() -> None:
    message = UserMessage(id="m1", content=[TextBlock(text="x")], source=UserSource())
    assert message.role == "user"
