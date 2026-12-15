"""Bridge finalized image references without exposing inline bytes to program state."""

import base64

from pydantic_core import to_jsonable_python

from dsh.contracts import HarnessError, ImageBlock, create_user_message
from dsh.tools.read_image import parse_image_dimensions, sniff_image_media_type


def stored_block(store, block):
    data = getattr(block, "data", None)
    if block.type != "image" or not data:
        return block
    raw = base64.b64decode(data, validate=True)
    mime = sniff_image_media_type(raw)
    width, height = parse_image_dimensions(raw, mime)
    record = store.save(raw, block.attachment.name or "image", mime)
    ref = block.attachment.model_copy(update=dict(attachmentId=record.attachmentId, mediaType=mime,
                                                  width=width, height=height, bytes=len(raw)))
    return ImageBlock(attachment=ref)


def references(value):
    if isinstance(value, list):
        for item in value:
            yield from references(item)
    elif isinstance(value, dict):
        ref = value.get("attachment")
        if value.get("type") == "image" and isinstance(ref, dict) and isinstance(ref.get("attachmentId"), str):
            yield ref["attachmentId"]
        else:
            for item in value.values():
                yield from references(item)


def program_value(run, name, result):
    value = result.value
    if isinstance(value, dict) and name.startswith(("mcp__", "stagehand_")):
        value = {k: v for k, v in value.items() if k != "_renderedBlocks"}
    value = to_jsonable_python(value)
    images = {b.attachment.attachmentId: b for b in result.content if b.type == "image"}
    single = name in {"read_image", "cua"}
    if single and (images or name == "read_image"):
        if sum(b.type == "image" for b in result.content) != 1:
            return {"error": dict(toolName=name, code="IMAGE_UNAVAILABLE", message="Expected one image")}
        value = {"type": "image", "attachment": next(iter(images.values())).attachment.model_dump(exclude_none=True)}
    if not images:
        return {"value": value, "text": "\n".join(getattr(b, "text", "") for b in result.content)}
    try:
        if not images.keys() <= set(references(value)):
            raise ValueError("Incomplete image references")
        refs = [{"path": str(run.host.attachments.readable_path(key)),
                 "attachment": b.attachment.model_dump(exclude_none=True)} for key, b in images.items()]
    except (HarnessError, OSError, ValueError) as error:
        if single:
            return {"error": dict(toolName=name, code="IMAGE_UNAVAILABLE", message=str(error))}
        run.ctx.defer_context(create_user_message(result.content, source={"kind": "ptc-mode"}))
        return {"value": value}
    run.cache.update(images)
    while sum(b.attachment.bytes for b in run.cache.values()) > 64 * 1024 * 1024:
        run.cache.pop(next(iter(run.cache)))
    return {"value": value, "images": refs}
