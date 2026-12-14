"""Local content-addressed attachment store for binary files and images.

Stores blobs under ``<home>/attachments/<sha256_prefix>/<id>.<ext>`` with
companion ``.meta.json`` sidecars and extracts PNG/JPEG/WebP/GIF pixel
dimensions using only Python's standard library.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import re
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dsh.contracts import HarnessError

DEFAULT_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
_ATTACHMENT_ID_RE = re.compile(r"^att_[0-9a-f]{24}$")

_EXT_BY_MEDIA_TYPE: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/svg+xml": "svg",
    "application/pdf": "pdf",
    "application/json": "json",
    "text/plain": "txt",
    "text/markdown": "md",
}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sanitize_extension(filename: str, media_type: str) -> str:
    """Resolve a safe alphanumeric file extension from filename or media type."""
    suffix = Path(filename).suffix.lstrip(".").lower()
    if suffix and re.fullmatch(r"[a-z0-9]{1,10}", suffix):
        return suffix
    base_media = media_type.split(";", 1)[0].strip().lower()
    if base_media in _EXT_BY_MEDIA_TYPE:
        return _EXT_BY_MEDIA_TYPE[base_media]
    guessed = mimetypes.guess_extension(base_media)
    if guessed:
        cleaned = guessed.lstrip(".").lower()
        if re.fullmatch(r"[a-z0-9]{1,10}", cleaned):
            return cleaned
    return "bin"


def _sniff_media_type(data: bytes, filename: str, declared: str) -> str:
    """Resolve an accurate media type when the caller omits or sends octet-stream."""
    clean = declared.strip() if isinstance(declared, str) else ""
    base = clean.split(";", 1)[0].strip().lower()
    if base and base != "application/octet-stream":
        return clean
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM" and len(data) >= 26:
        return "image/bmp"
    if filename:
        guessed, _ = mimetypes.guess_type(filename)
        if guessed:
            return guessed
    return clean or "application/octet-stream"


def detect_image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Detect pixel ``(width, height)`` for PNG, GIF, JPEG, and WebP images.

    Returns ``(None, None)`` for non-image or unrecognized payloads.
    """
    size = len(data)
    if size < 10:
        return (None, None)

    # PNG: 8-byte signature + IHDR chunk (width, height at bytes 16..24)
    if data[:8] == b"\x89PNG\r\n\x1a\n" and size >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return (int(width), int(height))

    # GIF: GIF87a / GIF89a + little-endian uint16 width/height at bytes 6..10
    if data[:6] in (b"GIF87a", b"GIF89a"):
        width, height = struct.unpack("<HH", data[6:10])
        return (int(width), int(height))

    # WebP: RIFF....WEBP + VP8 / VP8L / VP8X
    if data[:4] == b"RIFF" and size >= 30 and data[8:12] == b"WEBP":
        chunk_type = data[12:16]
        if chunk_type == b"VP8 " and size >= 30:
            # Lossy VP8 bitstream: start code 0x9d 0x01 0x2a at offset 23..26
            if data[23:26] == b"\x9d\x01\x2a":
                raw_w, raw_h = struct.unpack("<HH", data[26:30])
                return (int(raw_w & 0x3FFF), int(raw_h & 0x3FFF))
        elif chunk_type == b"VP8L" and size >= 25:
            # Lossless VP8L: signature byte 0x2f at offset 20
            if data[20] == 0x2F:
                bits = struct.unpack("<I", data[21:25])[0]
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
                return (int(width), int(height))
        elif chunk_type == b"VP8X" and size >= 30:
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return (int(width), int(height))

    # JPEG: SOI (0xFF 0xD8), then scan segments for SOF0..SOF15 (excluding DHT/DAC/JPG)
    if data[:2] == b"\xff\xd8":
        offset = 2
        sof_markers = {
            0xC0,
            0xC1,
            0xC2,
            0xC3,
            0xC5,
            0xC6,
            0xC7,
            0xC9,
            0xCA,
            0xCB,
            0xCD,
            0xCE,
            0xCF,
        }
        while offset + 4 <= size:
            # Skip fill 0xFF bytes
            if data[offset] != 0xFF:
                offset += 1
                continue
            while offset < size and data[offset] == 0xFF:
                offset += 1
            if offset >= size:
                break
            marker = data[offset]
            offset += 1
            # Standalone markers without length
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if marker == 0xDA:  # SOS - image data follows
                break
            if offset + 2 > size:
                break
            seg_len = struct.unpack(">H", data[offset : offset + 2])[0]
            if seg_len < 2 or offset + seg_len > size:
                break
            if marker in sof_markers and seg_len >= 7:
                height, width = struct.unpack(">HH", data[offset + 3 : offset + 7])
                return (int(width), int(height))
            offset += seg_len

    return (None, None)


@dataclass
class AttachmentRecord:
    """Metadata describing one stored attachment."""

    attachmentId: str
    name: str
    mediaType: str
    bytes: int
    width: int | None = None
    height: int | None = None
    createdAt: int = field(default_factory=_now_ms)
    sha256: str = ""
    ext: str = "bin"

    def to_dict(self) -> dict[str, Any]:
        return {
            "attachmentId": self.attachmentId,
            "name": self.name,
            "mediaType": self.mediaType,
            "bytes": self.bytes,
            "width": self.width,
            "height": self.height,
            "createdAt": self.createdAt,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AttachmentRecord:
        return cls(
            attachmentId=str(raw["attachmentId"]),
            name=str(raw.get("name", "upload")),
            mediaType=str(raw.get("mediaType", "application/octet-stream")),
            bytes=int(raw.get("bytes", 0)),
            width=int(raw["width"]) if raw.get("width") is not None else None,
            height=int(raw["height"]) if raw.get("height") is not None else None,
            createdAt=int(raw.get("createdAt", 0)),
            sha256=str(raw.get("sha256", "")),
            ext=str(raw.get("ext", "bin")),
        )


class AttachmentStore:
    """Content-addressed local disk store for uploaded attachments."""

    def __init__(
        self,
        home: Path,
        *,
        max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    ) -> None:
        self.home = Path(home)
        self.root = self.home / "attachments"
        self.max_bytes = max_bytes

    def _shard_dir(self, attachment_id: str) -> Path:
        prefix = attachment_id[4:6]
        return self.root / prefix

    def _meta_path(self, attachment_id: str) -> Path:
        return self._shard_dir(attachment_id) / f"{attachment_id}.meta.json"

    def _blob_path(self, attachment_id: str, ext: str) -> Path:
        return self._shard_dir(attachment_id) / f"{attachment_id}.{ext}"

    def _validate_id(self, attachment_id: str) -> None:
        if not isinstance(attachment_id, str) or not _ATTACHMENT_ID_RE.fullmatch(attachment_id):
            raise HarnessError(
                f'attachment "{attachment_id}" not found',
                "ATTACHMENT_NOT_FOUND",
                details={"attachmentId": attachment_id},
            )

    def save(self, data: bytes, filename: str, media_type: str) -> AttachmentRecord:
        """Persist binary bytes (deduplicated by SHA-256) and return its record."""
        if not isinstance(data, (bytes, bytearray)):
            raise HarnessError("attachment data must be bytes", "INVALID_REQUEST")
        raw = bytes(data)
        if len(raw) > self.max_bytes:
            raise HarnessError(
                f"attachment exceeds maximum allowed size of {self.max_bytes} bytes",
                "ATTACHMENT_TOO_LARGE",
                details={"size": len(raw), "maxBytes": self.max_bytes},
            )

        digest = hashlib.sha256(raw).hexdigest()
        attachment_id = f"att_{digest[:24]}"
        existing = self.get_meta(attachment_id)
        if existing is not None:
            blob = self._blob_path(attachment_id, existing.ext)
            if blob.is_file():
                return existing

        clean_name = Path(filename).name if filename else "upload.bin"
        clean_media = _sniff_media_type(raw, clean_name, media_type)
        ext = _sanitize_extension(clean_name, clean_media)
        width, height = detect_image_dimensions(raw)

        record = AttachmentRecord(
            attachmentId=attachment_id,
            name=clean_name,
            mediaType=clean_media,
            bytes=len(raw),
            width=width,
            height=height,
            createdAt=_now_ms(),
            sha256=digest,
            ext=ext,
        )

        shard = self._shard_dir(attachment_id)
        shard.mkdir(parents=True, exist_ok=True)
        blob_path = self._blob_path(attachment_id, ext)
        blob_path.write_bytes(raw)
        meta_payload = record.to_dict()
        meta_payload["ext"] = ext
        self._meta_path(attachment_id).write_text(
            json.dumps(meta_payload, indent=2) + "\n",
            encoding="utf-8",
        )
        return record

    def get_meta(self, attachment_id: str) -> AttachmentRecord | None:
        """Load attachment metadata for ``attachment_id``, or ``None`` if absent."""
        if not isinstance(attachment_id, str) or not _ATTACHMENT_ID_RE.fullmatch(attachment_id):
            return None
        meta_path = self._meta_path(attachment_id)
        if not meta_path.is_file():
            return None
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        return AttachmentRecord.from_dict(raw)

    def require_available(self, attachment_id: str) -> AttachmentRecord:
        """Validate a message reference without loading the entire file."""
        self._validate_id(attachment_id)
        record = self.get_meta(attachment_id)
        if record is None:
            raise HarnessError(
                f'attachment "{attachment_id}" not found',
                "ATTACHMENT_NOT_FOUND",
                details={"attachmentId": attachment_id},
            )
        blob_path = self._blob_path(attachment_id, record.ext)
        if not blob_path.is_file() or blob_path.stat().st_size != record.bytes:
            raise HarnessError(
                f'attachment "{attachment_id}" not found',
                "ATTACHMENT_NOT_FOUND",
                details={"attachmentId": attachment_id},
            )
        return record

    def readable_path(self, attachment_id: str) -> Path:
        record = self.require_available(attachment_id)
        path = self._blob_path(attachment_id, record.ext).resolve(strict=True)
        if not path.is_relative_to(self.root.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != record.sha256:
            raise HarnessError("Invalid attachment content", "ATTACHMENT_NOT_FOUND")
        return path

    def read_bytes(self, attachment_id: str) -> tuple[AttachmentRecord, bytes]:
        """Read metadata and raw bytes for ``attachment_id``."""
        record = self.require_available(attachment_id)
        blob_path = self._blob_path(attachment_id, record.ext)
        return record, blob_path.read_bytes()

    def to_data_url(self, attachment_id: str) -> str:
        """Encode a stored attachment as an RFC 2397 ``data:`` URL."""
        record, raw = self.read_bytes(attachment_id)
        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:{record.mediaType};base64,{encoded}"


__all__ = [
    "AttachmentRecord",
    "AttachmentStore",
    "DEFAULT_MAX_ATTACHMENT_BYTES",
    "detect_image_dimensions",
]
