"""Regression tests for Stage 5: DeepSeek multimodal image input serialization."""

from __future__ import annotations

import base64
from pathlib import Path

from dsh.attachment import AttachmentStore
from dsh.contracts import (
    GenerateOptions,
    ImageAttachmentRef,
    ImageBlock,
    TextBlock,
    ToolCallBlock,
    create_assistant_message,
    create_tool_result_message,
    create_user_message,
)
from dsh.llm.deepseek import DeepSeekAdapter
from dsh.llm.translate import project, translate
from dsh.server.state import build_state

# Valid 1x1 transparent PNG
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
_PNG_1X1_B64 = base64.b64encode(_PNG_1X1).decode("ascii")


def test_pure_image_user_message_serializes_non_empty_with_base64() -> None:
    msg = create_user_message(
        [
            ImageBlock(
                attachment=ImageAttachmentRef(
                    attachmentId="att_111111111111111111111111",
                    mediaType="image/png",
                    bytes=len(_PNG_1X1),
                    width=1,
                    height=1,
                    name="dot.png",
                ),
                data=_PNG_1X1_B64,
            )
        ]
    )
    wire = project([msg])
    assert len(wire) == 1
    assert wire[0]["role"] == "user"
    content = wire[0]["content"]
    assert isinstance(content, list)
    assert any(part.get("type") == "text" and "dot.png" in part["text"] for part in content)
    img_parts = [part for part in content if part.get("type") == "image_url"]
    assert len(img_parts) == 1
    assert img_parts[0]["image_url"]["url"] == f"data:image/png;base64,{_PNG_1X1_B64}"


def test_mixed_text_and_image_message_and_file_id_reference() -> None:
    ref = ImageAttachmentRef(
        attachmentId="att_222222222222222222222222",
        mediaType="image/png",
        bytes=len(_PNG_1X1),
        width=1,
        height=1,
        name="screen.png",
    )
    msg = create_user_message([TextBlock(text="What is in this screenshot?"), ImageBlock(attachment=ref, data=_PNG_1X1_B64)])

    # Inline base64 path
    wire = project([msg])
    assert len(wire) == 1
    parts = wire[0]["content"]
    assert parts[0] == {"type": "text", "text": "What is in this screenshot?"}
    assert any(p.get("type") == "image_url" and _PNG_1X1_B64 in p["image_url"]["url"] for p in parts)

    # file_id reference path
    wire_file = project([msg], file_ids={ref.attachmentId: "file_ds_abc123"})
    file_parts = wire_file[0]["content"]
    assert {"type": "image", "source": {"type": "file", "file_id": "file_ds_abc123"}} in file_parts


def test_deepseek_adapter_resolves_uploaded_attachment_and_tool_image(tmp_path: Path) -> None:
    state = build_state(home=tmp_path / "home")
    record = state.attachments.save(_PNG_1X1, "upload.png", "image/png")

    user_msg = create_user_message(
        [
            ImageBlock(
                attachment=ImageAttachmentRef(
                    attachmentId=record.attachmentId,
                    mediaType=record.mediaType,
                    bytes=record.bytes,
                    width=record.width or 1,
                    height=record.height or 1,
                    name=record.name,
                )
            )
        ]
    )
    tool_msg = create_tool_result_message(
        "call_read_img",
        [
            TextBlock(text="<path>upload.png</path>"),
            ImageBlock(
                attachment=ImageAttachmentRef(
                    attachmentId=record.attachmentId,
                    mediaType=record.mediaType,
                    bytes=record.bytes,
                    width=record.width or 1,
                    height=record.height or 1,
                    name=record.name,
                ),
                data=_PNG_1X1_B64,
            ),
        ],
        False,
    )

    assistant_msg = create_assistant_message(
        [ToolCallBlock(id="call_read_img", name="read_image", arguments='{"path":"upload.png"}')],
        "deepseek",
        "deepseek-flash",
    )
    ds: DeepSeekAdapter = state.adapters["deepseek"]
    options = GenerateOptions(
        provider="deepseek",
        model="deepseek-flash",
        messages=[user_msg, assistant_msg, tool_msg],
    )
    body = ds._request_body(options)
    wire_msgs = body["messages"]
    assert len(wire_msgs) == 3

    # User message resolved bytes from AttachmentStore
    user_parts = wire_msgs[0]["content"]
    assert isinstance(user_parts, list)
    assert any(
        p.get("type") == "image_url" and p["image_url"]["url"] == f"data:image/png;base64,{_PNG_1X1_B64}"
        for p in user_parts
    )

    # Tool result message preserved image block
    assert wire_msgs[2]["role"] == "tool"
    tool_parts = wire_msgs[2]["content"]
    assert isinstance(tool_parts, list)
    assert any(
        p.get("type") == "image_url" and p["image_url"]["url"] == f"data:image/png;base64,{_PNG_1X1_B64}"
        for p in tool_parts
    )


def test_plain_text_messages_remain_string_content() -> None:
    opts = GenerateOptions(
        provider="deepseek",
        model="deepseek-flash",
        messages=[create_user_message([TextBlock(text="plain hello")])],
    )
    wire = translate(opts)
    assert wire == [{"role": "user", "content": "plain hello"}]


def test_profile_routes_keep_uploaded_image_bytes_and_file_handle_after_restart(tmp_path: Path) -> None:
    from dsh.contracts.messages import FileAttachmentRef, FileBlock

    state = build_state(tmp_path)
    record = state.attachments.save(_PNG_1X1, "upload.png", "image/png")
    file = state.attachments.save(b"notes", "notes.txt", "text/plain")
    message = create_user_message([
        ImageBlock(attachment=ImageAttachmentRef(**record.to_dict())),
        FileBlock(attachment=FileAttachmentRef(attachmentId=file.attachmentId, name=file.name, bytes=file.bytes)),
    ])
    protocols = ("openai", "anthropic", "deepseek")
    state.update_provider_profiles([
        {"id": "test-" + protocol, "protocol": protocol, "models": ["vision"]} for protocol in protocols
    ])
    state.close()
    state = build_state(tmp_path)
    try:
        for protocol in protocols:
            provider = "test-" + protocol
            adapter = state.llm.adapter_for(provider)
            options = GenerateOptions(provider=provider, model="vision", messages=[message.model_dump(mode="json")])
            body = adapter._request_body(options) if protocol == "deepseek" else adapter.build_request_body(options)
            assert _PNG_1X1_B64 in str(body)
            assert "notes.txt" in str(body)
    finally:
        state.close()
