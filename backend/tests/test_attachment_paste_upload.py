"""Regression tests for screenshot/image attachment upload, download, and messaging."""

from __future__ import annotations

import base64
import struct
import zlib
from pathlib import Path
from urllib.parse import unquote

from fastapi.testclient import TestClient

from dsh.server.app import create_app
from dsh.server.state import build_state


def _make_png(width: int = 2, height: int = 2) -> bytes:
    """Build a minimal valid PNG payload."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def test_chinese_screenshot_upload_download_and_send(tmp_path: Path) -> None:
    app = create_app(build_state(home=tmp_path))
    png_bytes = _make_png(4, 3)
    b64 = base64.b64encode(png_bytes).decode("ascii")

    with TestClient(app) as client:
        # Upload Chinese-named screenshot with octet-stream MIME (simulating OS paste without MIME)
        up = client.post(
            "/api/attachments",
            json={
                "filename": "屏幕截图 2026-12-09 150000.png",
                "mediaType": "application/octet-stream",
                "dataBase64": b64,
            },
        )
        assert up.status_code == 200, up.text
        att = up.json()["attachment"]
        att_id = att["attachmentId"]
        assert att_id.startswith("att_")
        assert att["name"] == "屏幕截图 2026-12-09 150000.png"
        assert att["mediaType"] == "image/png"
        assert att["width"] == 4
        assert att["height"] == 3

        # Download must NOT raise UnicodeEncodeError on non-ASCII filename header
        dl = client.get(f"/api/attachments/{att_id}")
        assert dl.status_code == 200
        assert dl.content == png_bytes
        assert dl.headers["content-type"].startswith("image/png")
        assert unquote(dl.headers["x-attachment-name"]) == "屏幕截图 2026-12-09 150000.png"

        # Create session and send an image-only message (no text) referencing att_id
        created = client.post("/api/sessions", json={"cwd": str(tmp_path)})
        assert created.status_code == 200, created.text
        sid = created.json()["session"]["header"]["id"]

        sent = client.post(
            f"/api/sessions/{sid}/messages",
            json={"text": "", "mode": "next-turn", "attachments": [att_id]},
        )
        assert sent.status_code == 202, sent.text
