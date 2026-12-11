"""Model-facing ``read_image`` tool for PNG/JPEG/WebP/GIF files.

Counterpart of ``packages/fs/tool-fs/src/read-image.ts``:

* Enforces workspace confinement via :func:`dsh.tools.paths.resolve_path`.
* Caps image size at 10 MiB (:data:`MAX_IMAGE_BYTES`).
* Sniffs file magic bytes and parses image ``(width, height)`` directly from
  PNG, JPEG, WebP (``VP8 ``, ``VP8L``, ``VP8X``), and GIF headers using only
  the Python standard library.
* Renders both the model-facing ``<path>/<type>/<content>`` text envelope and
  a base64-carrying :class:`~dsh.contracts.messages.ImageBlock`, plus durable
  ``meta = {"card": "read", "path", "mimeType", "bytes", "width", "height"}``.
"""

from __future__ import annotations

import base64
import hashlib
import os
import struct
from pathlib import Path
from typing import Any

from ..contracts.messages import ImageAttachmentRef, ImageBlock, TextBlock
from ..contracts.tools import FileLocation, GenericCallView, ToolDefinition, ToolRunContext
from .errors import FsError, ToolArgsError
from .paths import display_path, resolve_tool_read_path

__all__ = [
    "IMAGE_EXTENSIONS",
    "MAX_IMAGE_BYTES",
    "ReadImageTool",
    "format_image_read_output",
    "parse_image_dimensions",
    "sniff_image_media_type",
]

MAX_IMAGE_BYTES = 10 * 1024 * 1024
"""Maximum accepted raw image file size (10 MiB)."""

IMAGE_EXTENSIONS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
"""Supported file extensions mapped to canonical MIME types."""

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})


def sniff_image_media_type(data: bytes) -> str | None:
    """Identify the MIME type from magic bytes for PNG, JPEG, GIF, or WebP.

    :param data: raw file bytes.
    :returns: canonical MIME string, or ``None`` for unrecognized bytes.
    """
    if data.startswith(_PNG_SIGNATURE):
        return "image/png"
    if data.startswith(_JPEG_SIGNATURE):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _parse_png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[12:16] != b"IHDR":
        raise ValueError("PNG header missing IHDR chunk")
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def _parse_gif_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 10:
        raise ValueError("GIF header truncated")
    width, height = struct.unpack("<HH", data[6:10])
    return int(width), int(height)


def _parse_webp_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 20:
        raise ValueError("WebP header truncated")
    chunk = data[12:16]
    if chunk == b"VP8 ":
        # Lossy VP8 bitstream: 10-byte frame header starts at offset 20,
        # start code 0x9D 0x01 0x2A at offset 23..26, dimensions at 26..30.
        if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
            raise ValueError("invalid WebP VP8 frame header")
        raw_w, raw_h = struct.unpack("<HH", data[26:30])
        return int(raw_w & 0x3FFF), int(raw_h & 0x3FFF)
    if chunk == b"VP8L":
        # Lossless VP8L: signature byte 0x2F at offset 20, 4-byte packed size at 21..25.
        if len(data) < 25 or data[20] != 0x2F:
            raise ValueError("invalid WebP VP8L header")
        (bits,) = struct.unpack("<I", data[21:25])
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return int(width), int(height)
    if chunk == b"VP8X":
        # Extended VP8X: 24-bit little-endian canvas width-1 at 24..27, height-1 at 27..30.
        if len(data) < 30:
            raise ValueError("invalid WebP VP8X header")
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return int(width), int(height)
    raise ValueError(f"unsupported WebP chunk {chunk!r}")


def _parse_jpeg_dimensions(data: bytes) -> tuple[int, int]:
    pos = 2
    length = len(data)
    while pos < length:
        if data[pos] != 0xFF:
            raise ValueError("invalid JPEG marker alignment")
        while pos < length and data[pos] == 0xFF:
            pos += 1
        if pos >= length:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x00, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > length:
            break
        (seg_len,) = struct.unpack(">H", data[pos : pos + 2])
        if seg_len < 2 or pos + seg_len > length:
            raise ValueError("truncated JPEG segment")
        if marker in _JPEG_SOF_MARKERS:
            if seg_len < 7:
                raise ValueError("truncated JPEG SOF segment")
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            return int(width), int(height)
        pos += seg_len
    raise ValueError("JPEG image contains no SOF dimension marker")


def parse_image_dimensions(data: bytes, media_type: str | None = None) -> tuple[int, int]:
    """Parse ``(width, height)`` from raw PNG, JPEG, WebP, or GIF bytes using stdlib only.

    :param data: raw image bytes.
    :param media_type: optional pre-sniffed MIME type.
    :returns: ``(width, height)`` in positive pixels.
    :raises FsError: ``INVALID_IMAGE`` when the header is invalid or unsupported.
    """
    detected = media_type or sniff_image_media_type(data)
    try:
        if detected == "image/png":
            width, height = _parse_png_dimensions(data)
        elif detected == "image/gif":
            width, height = _parse_gif_dimensions(data)
        elif detected == "image/webp":
            width, height = _parse_webp_dimensions(data)
        elif detected == "image/jpeg":
            width, height = _parse_jpeg_dimensions(data)
        else:
            raise ValueError(f"unsupported image format {detected!r}")
    except ValueError as error:
        raise FsError(f"invalid image header: {error}", "INVALID_IMAGE", cause=error) from error

    if width <= 0 or height <= 0:
        raise FsError(f"invalid image dimensions {width}x{height}", "INVALID_IMAGE")
    return width, height


def format_image_read_output(
    display: str,
    *,
    mime_type: str,
    width: int,
    height: int,
    size_bytes: int,
) -> str:
    """Format the model-facing image read envelope matching ``formatImageReadOutput``."""
    return (
        f"<path>{display}</path>\n"
        "<type>image</type>\n"
        "<content>\n"
        f"{mime_type} image, {width}x{height} px, {size_bytes} bytes\n"
        "</content>"
    )


class ReadImageTool(ToolDefinition):
    """Read a PNG, JPEG, WebP, or GIF image file inside the workspace."""

    result_card = "read"
    name = "read_image"
    description = (
        "Read a PNG/JPEG/WebP/GIF file inside the workspace and return its image content "
        "along with dimensions and MIME type metadata."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "required": True,
                "description": "Path to the image file, resolved against the session workspace.",
            },
        },
        "additionalProperties": False,
    }

    def __init__(self, *, max_bytes: int = MAX_IMAGE_BYTES) -> None:
        self._max_bytes = max_bytes

    def is_concurrency_safe(self, args: Any) -> bool:
        return True

    def _extract_path(self, args: Any) -> str:
        raw = args.get("path") if isinstance(args, dict) else None
        if raw is None and isinstance(args, dict):
            raw = args.get("file_path")
        if not isinstance(raw, str) or raw.strip() == "":
            raise ToolArgsError(["path must be a non-empty string"])
        return raw

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Read, validate, and decode dimensions of one workspace image file.

        :param args: validated arguments carrying ``path`` (or ``file_path``).
        :param exec_ctx: execution identity and workspace ``cwd``.
        :returns: canonical image metadata and base64 payload.
        :raises FsError: on workspace escape, missing file, >10 MiB size,
            unsupported format, extension mismatch, or corrupt image header.
        """
        raw_path = self._extract_path(args)
        ext = os.path.splitext(raw_path)[1].lower()
        declared_mime = IMAGE_EXTENSIONS.get(ext)
        if ext and declared_mime is None:
            raise FsError(
                f'cannot read "{raw_path}": unsupported image extension "{ext}"; '
                "read_image accepts PNG, JPEG, WebP, and GIF files",
                "IMAGE_UNSUPPORTED_FORMAT",
            )

        resolved = resolve_tool_read_path(exec_ctx, raw_path)
        shown = display_path(exec_ctx.cwd, resolved)

        if not resolved.exists():
            raise FsError(f'cannot read "{shown}": not found', "FS_NOT_FOUND")
        if resolved.is_dir():
            raise FsError(f'cannot read "{shown}": not a regular file', "FS_NOT_REGULAR_FILE")

        try:
            stat_size = resolved.stat().st_size
        except OSError as error:
            raise FsError(f'cannot read "{shown}": {error}', "FS_IO_ERROR", cause=error) from error

        if stat_size > self._max_bytes:
            raise FsError(
                f'cannot read "{shown}": image size {stat_size} bytes exceeds the {self._max_bytes}-byte limit',
                "IMAGE_TOO_LARGE",
            )

        try:
            data = resolved.read_bytes()
        except OSError as error:
            raise FsError(f'cannot read "{shown}": {error}', "FS_IO_ERROR", cause=error) from error

        if len(data) > self._max_bytes:
            raise FsError(
                f'cannot read "{shown}": image size {len(data)} bytes exceeds the {self._max_bytes}-byte limit',
                "IMAGE_TOO_LARGE",
            )

        sniffed_mime = sniff_image_media_type(data)
        if sniffed_mime is None:
            raise FsError(
                f'cannot read "{shown}": file bytes do not match a supported PNG/JPEG/WebP/GIF image',
                "IMAGE_UNSUPPORTED_FORMAT",
            )
        if declared_mime is not None and sniffed_mime != declared_mime:
            raise FsError(
                f'cannot read "{shown}": extension "{ext}" declares {declared_mime}, '
                f"but file bytes are {sniffed_mime}",
                "IMAGE_TYPE_MISMATCH",
            )

        width, height = parse_image_dimensions(data, sniffed_mime)
        digest = hashlib.sha256(data).hexdigest()[:16]
        b64_data = base64.b64encode(data).decode("ascii")

        return {
            "path": shown,
            "mimeType": sniffed_mime,
            "bytes": len(data),
            "width": width,
            "height": height,
            "attachmentId": f"img-{digest}",
            "name": Path(shown).name,
            "data": b64_data,
        }

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the image read as a summary text block plus a base64 :class:`ImageBlock`."""
        shown = str(value["path"])
        mime_type = str(value["mimeType"])
        size_bytes = int(value["bytes"])
        width = int(value["width"])
        height = int(value["height"])
        attachment = ImageAttachmentRef(
            attachmentId=str(value["attachmentId"]),
            mediaType=mime_type,
            bytes=size_bytes,
            width=width,
            height=height,
            name=str(value.get("name") or Path(shown).name),
        )
        image_block = ImageBlock(
            attachment=attachment,
            data=str(value["data"]),
            mediaType=mime_type,
        )
        return [
            TextBlock(
                text=format_image_read_output(
                    shown,
                    mime_type=mime_type,
                    width=width,
                    height=height,
                    size_bytes=size_bytes,
                )
            ),
            image_block,
        ]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project replayable read metadata without duplicating base64 image bytes."""
        return {
            "card": "read",
            "path": str(value["path"]),
            "mimeType": str(value["mimeType"]),
            "bytes": int(value["bytes"]),
            "width": int(value["width"]),
            "height": int(value["height"]),
        }

    def present_call(self, args: Any) -> GenericCallView:
        raw = str(args.get("path") or args.get("file_path") or "") if isinstance(args, dict) else ""
        return GenericCallView(
            title=f"Read image {raw}",
            kind="read",
            locations=[FileLocation(path=raw)],
        )
