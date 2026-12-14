"""Import a detached conversation using the released DSH historical codec."""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from dsh.attachment import AttachmentStore
from dsh.contracts import HarnessError
from dsh.contracts.events import parse_event
from dsh.core.repair import repair_open_turn
from dsh.core.session import Session, SessionHeader
from dsh.session.title import normalize_session_title

MAX_LOG_BYTES = 32 * 1024 * 1024
MAX_IMPORT_ATTACHMENT_BYTES = 64 * 1024 * 1024
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ATTACHMENT_ID = re.compile(r"(?:sha256:([a-f0-9]{64})|att_([a-f0-9]{24}))")
_CONVERTER = Path(__file__).resolve().parents[3] / "frontend" / "scripts" / "migrate-session.mjs"

# An import carries history, not the source host's active work, permissions or route.
_LOCAL_STATE = frozenset({
    "agent/inbox/spliced", "approval/asked", "approval/decided", "approval/policy",
    "permission/preset", "sandbox/mode", "plan/mode", "model/selection",
    "working-directory/change", "workspace-root/change",
})
# Released V4 observation records with no model-surface effect in the original.
_OBSERVATIONS = frozenset({
    "action-cards/decision", "agent-preset/selected", "command/done", "command/run",
    "deliverables/presented", "feedback/message-delete", "feedback/message-put", "feedback/record",
    "goal/change", "hook/invoked", "hook/result", "job/registered", "job/settled",
    "schedule/change", "session-log-deepseek/delivery-accepted", "session/title",
    "session/title-llm-request", "subagent/catalog", "subagent/descriptor",
    "subagent/model-selection-policy", "team/member", "team/message/delivered",
    "team/message/queued", "team/mode", "team/task", "todo/write",
    "tool/ptc-dispatch-start", "tool/ptc-dispatch",
    "tool-workflow/agent-end", "tool-workflow/agent-start", "tool-workflow/run-end",
    "tool-workflow/run-start", "web/deepseek-search-llm-request", "workspace/changes",
})


@dataclass(frozen=True)
class ImportedAttachment:
    name: str
    media_type: str
    content: bytes


@dataclass(frozen=True)
class PreparedSessionImport:
    session: Session
    new_attachments: tuple[ImportedAttachment, ...]


def _jsonl(text: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"JSONL 第 {number} 行必须是对象。")
        rows.append(value)
    if not rows or rows[0].get("type") != "session":
        raise ValueError("JSONL 须以 DSH 会话头开头。")
    return rows[0], rows[1:]


def _read_log(data: bytes) -> str:
    if data.startswith(_ZSTD_MAGIC):
        import zstandard

        try:
            with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data), read_across_frames=True) as stream:
                data = stream.read(MAX_LOG_BYTES + 1)
        except zstandard.ZstdError as error:
            raise ValueError("无法解压会话日志。") from error
    if len(data) > MAX_LOG_BYTES:
        raise HarnessError("解码后的会话日志超过 32 MiB。", "SESSION_IMPORT_TOO_LARGE")
    return data.decode("utf-8-sig")


def _migrate_legacy(text: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not (_CONVERTER.parent.parent / "node_modules" / "@deepseek-ai" / "dsh-session-format-catalog").is_dir():
        raise HarnessError("旧版日志迁移器未安装。请在 frontend 运行 npm ci。", "SESSION_MIGRATOR_UNAVAILABLE")
    try:
        result = subprocess.run(
            ["node", str(_CONVERTER)], input=text.encode("utf-8"), capture_output=True,
            check=False, timeout=30, cwd=_CONVERTER.parent,
        )
    except FileNotFoundError as error:
        raise HarnessError("导入旧版日志需要 Node.js。", "SESSION_MIGRATOR_UNAVAILABLE") from error
    except subprocess.TimeoutExpired as error:
        raise ValueError("旧版会话日志迁移超时。") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace")[:400].strip()
        raise ValueError(f"原版迁移器无法读取日志：{detail}")
    if len(result.stdout) > MAX_LOG_BYTES:
        raise HarnessError("迁移后的会话日志超过 32 MiB。", "SESSION_IMPORT_TOO_LARGE")
    return _jsonl(result.stdout.decode("utf-8"))


def _attachment_references(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        if value.get("type") in ("image", "file") and isinstance(value.get("attachment"), dict):
            yield value["attachment"]
        else:
            for part in value.values():
                yield from _attachment_references(part)
    elif isinstance(value, list):
        for part in value:
            yield from _attachment_references(part)


def _restore_attachments(
    rows: list[dict[str, Any]], store: AttachmentStore, uploads: list[ImportedAttachment]
) -> tuple[ImportedAttachment, ...]:
    by_digest: dict[str, ImportedAttachment] = {}
    for upload in uploads:
        digest = hashlib.sha256(upload.content).hexdigest()
        by_digest[digest] = upload
        by_digest[digest[:24]] = upload

    to_save: dict[str, ImportedAttachment] = {}
    missing: dict[str, str] = {}
    for ref in _attachment_references(rows):
        attachment_id = ref.get("attachmentId")
        match = _ATTACHMENT_ID.fullmatch(attachment_id) if isinstance(attachment_id, str) else None
        if match is None:
            raise ValueError("日志包含无效的附件标识。")
        digest = match[1] or match[2]
        native_id = f"att_{digest[:24]}"
        name = str(ref.get("name") or attachment_id).replace("\\", "/").rsplit("/", 1)[-1]
        meta = store.get_meta(native_id)
        if meta is not None and meta.sha256.startswith(digest):
            try:
                _, content = store.read_bytes(native_id)
            except HarnessError:
                content = None
            if content is not None and hashlib.sha256(content).hexdigest() == meta.sha256:
                if len(content) != ref.get("bytes"):
                    raise ValueError(f"附件“{name}”的大小与日志不一致。")
                ref["attachmentId"] = native_id
                continue
        upload = by_digest.get(digest)
        if upload is None:
            missing[attachment_id] = name
            continue
        if len(upload.content) != ref.get("bytes"):
            raise ValueError(f"附件“{name}”的大小与日志不一致。")
        media_type = str(ref.get("mediaType") or upload.media_type)
        to_save[native_id] = ImportedAttachment(name, media_type, upload.content)
        ref["attachmentId"] = native_id

    if missing:
        names = "、".join(list(missing.values())[:5])
        raise HarnessError(
            f"缺少 {len(missing)} 个原始附件：{names}。请添加附件文件后重试。",
            "SESSION_IMPORT_MISSING_ATTACHMENTS",
        )
    return tuple(to_save.values())


def prepare_session_import(
    data: bytes, attachments: AttachmentStore, uploads: list[ImportedAttachment]
) -> PreparedSessionImport:
    """Validate the log and attachment references before publishing any session."""
    text = _read_log(data)
    raw_header, rows = _jsonl(text)
    version = raw_header.get("version")
    if type(version) is not int or version not in range(5):
        raise ValueError(f"无法读取会话日志版本 {version!r}。")
    if version < 4:
        raw_header, rows = _migrate_legacy(text)

    header = SessionHeader.from_dict(raw_header)
    new_attachments = _restore_attachments(rows, attachments, uploads)
    events = []
    title = header.title
    for expected, row in enumerate(rows):
        if type(row.get("seq")) is not int or row["seq"] != expected:
            raise ValueError(f"事件序号不连续，应为 {expected}。")
        event_type = row.get("type")
        if not isinstance(event_type, str) or not event_type:
            raise ValueError(f"事件 {expected} 缺少有效类型。")
        if event_type == "session/title" and isinstance(row.get("data"), dict):
            candidate = row["data"].get("title")
            if isinstance(candidate, str):
                title = candidate
        if event_type in _LOCAL_STATE:
            row = {
                **row, "type": "import/source-event", "ignorable": True,
                "data": {"originalType": event_type, "payload": row.get("data")},
            }
        elif event_type in _OBSERVATIONS:
            row = {**row, "ignorable": True}
        events.append(parse_event(row))
    header = replace(header, title=(normalize_session_title(title) or None) if isinstance(title, str) else None)
    detached = Session(header, events)
    repair_open_turn(detached)
    detached.append("plugin:session-import", {"sourceVersion": version}, ignorable=True)
    return PreparedSessionImport(detached, new_attachments)
