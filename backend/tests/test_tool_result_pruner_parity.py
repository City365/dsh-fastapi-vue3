"""Regression tests for Stage 4: 1:1 0.2.2-rc.5 character-budget tool-result pruning."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dsh.compaction.tool_result_pruner import (
    DEFAULT_HEAD_CHARS,
    DEFAULT_TAIL_CHARS,
    DEFAULT_THRESHOLD_CHARS,
    PRUNE_MARKER,
    PruneConfig,
    ToolResultPruner,
)
from dsh.contracts import (
    ImageAttachmentRef,
    ImageBlock,
    TextBlock,
    ToolCallData,
    ToolResultData,
    create_tool_result_message,
)
from dsh.session.persistence_jsonl import JsonlSessionStore


def test_default_budgets_and_validation() -> None:
    cfg = PruneConfig()
    assert cfg.thresholdChars == DEFAULT_THRESHOLD_CHARS == 8192
    assert cfg.headChars == DEFAULT_HEAD_CHARS == 4096
    assert cfg.tailChars == DEFAULT_TAIL_CHARS == 1024

    with pytest.raises(ValueError, match="must be at most thresholdChars"):
        PruneConfig(thresholdChars=100, headChars=60, tailChars=60)

    with pytest.raises(ValueError, match="positive integer"):
        PruneConfig(thresholdChars=0, headChars=0, tailChars=0)


def test_single_line_20kb_json_is_pruned_by_characters(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = store.create(cwd=str(tmp_path), model="mock-echo")

    # Single-line 20,000+ character JSON (zero newlines!)
    single_line_json = json.dumps({"items": ["x" * 200 for _ in range(100)]})
    assert "\n" not in single_line_json
    assert len(single_line_json) > 20_000

    session.append("tool/call", ToolCallData(turn=1, step=1, callId="call_json", name="bash", arguments="{}"))
    orig_ev = session.append(
        "tool/result",
        ToolResultData(
            turn=1,
            step=1,
            message=create_tool_result_message("call_json", [TextBlock(text=single_line_json)], False),
        ),
        surface_op="append",
        source_event_seqs=[session.last_seq],
    )

    pruner = ToolResultPruner()
    res = pruner.prune_session(session)

    assert len(res.pruned) == 1
    entry = res.pruned[0]
    assert entry.originalSeq == orig_ev.seq
    assert entry.charsBefore == len(single_line_json)
    expected_len = 4096 + len(PRUNE_MARKER) + 1024
    assert entry.charsAfter == expected_len
    assert res.charsRemoved == len(single_line_json) - expected_len

    # Surface message carries exact 4096 head + marker + 1024 tail
    derived = [m for m in session.derive_messages() if m.role == "tool"]
    assert len(derived) == 1
    pruned_text = derived[0].content[0].text
    assert pruned_text == single_line_json[:4096] + PRUNE_MARKER + single_line_json[-1024:]

    # Original event in durable log remains untouched
    assert session.event_at(orig_ev.seq).data.message.content[0].text == single_line_json


def test_pruner_preserves_image_blocks_in_mixed_tool_result() -> None:
    img = ImageBlock(
        attachment=ImageAttachmentRef(
            attachmentId="att_0123456789abcdef01234567",
            mediaType="image/png",
            bytes=100,
            width=10,
            height=10,
            name="chart.png",
        )
    )
    blocks = [
        TextBlock(text="A" * 5000),
        img,
        TextBlock(text="B" * 5000),
    ]
    pruner = ToolResultPruner()
    pruned = pruner.prune_content(blocks)
    assert pruned is not None
    # Non-text ImageBlock must stay preserved and in relative order
    image_blocks = [b for b in pruned if isinstance(b, ImageBlock)]
    assert len(image_blocks) == 1
    assert image_blocks[0].attachment.attachmentId == "att_0123456789abcdef01234567"
    assert pruner.measure_content(pruned) == 4096 + len(PRUNE_MARKER) + 1024
