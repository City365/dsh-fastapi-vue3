"""LLM layer: streaming records, adapter registry, and concrete adapters.

Public surface mirrors ``packages/llm/llm`` and ``packages/llm/llm-deepseek``:

* :class:`~dsh.llm.runtime.LlmRuntime` — route registry, catalogue, streaming call
* :mod:`dsh.llm.stream_records` — compact durable records (``accumulate``/``expand``)
* :class:`~dsh.llm.assembler.BlockAssembler` — chunk-to-message assembly
* :class:`~dsh.llm.deepseek.DeepSeekAdapter` — OpenAI-compatible chat-completions
* :class:`~dsh.llm.mock.MockAdapter` — deterministic offline adapter
"""

from __future__ import annotations

from .assembler import BlockAssembler
from .deepseek import DeepSeekAdapter
from .mock import MOCK_MODEL_ID, MOCK_PROVIDER, MockAdapter
from .runtime import LlmAdapter, LlmRuntime
from .stream_records import accumulate, expand, join_assistant_stream_text
from .translate import project, translate

__all__ = [
    "BlockAssembler",
    "DeepSeekAdapter",
    "LlmAdapter",
    "LlmRuntime",
    "MOCK_MODEL_ID",
    "MOCK_PROVIDER",
    "MockAdapter",
    "accumulate",
    "expand",
    "join_assistant_stream_text",
    "project",
    "translate",
]
