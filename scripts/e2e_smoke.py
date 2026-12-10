"""End-to-end smoke test against a running backend.

Exercises the exact path a browser takes: health → create session → WebSocket
stream → send a message → collect live frames and durable events → export the
JSONL log. Prints a pass/fail report and exits non-zero on failure.

Run against a live server::

    python scripts/e2e_smoke.py --base http://127.0.0.1:8770
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.request

import websockets

DEFAULT_BASE = "http://127.0.0.1:8770"
TIMEOUT_S = 30


def _get(url: str) -> dict:
    """Perform one GET and decode the JSON body.

    :param url: absolute URL.
    :returns: the decoded object.
    """
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


def _post(url: str, body: dict) -> dict:
    """Perform one JSON POST and decode the JSON body.

    :param url: absolute URL.
    :param body: request payload.
    :returns: the decoded object.
    """
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


async def _drive(base: str, session_id: str, text: str) -> dict:
    """Drive one turn over the session WebSocket.

    :param base: backend origin such as ``http://127.0.0.1:8770``.
    :param session_id: session to attach to.
    :param text: user message to send.
    :returns: collected frames grouped by kind.
    """
    origin = base.replace("http://", "ws://").replace("https://", "wss://")
    url = f"{origin}/api/sessions/{session_id}/stream"
    frames: dict[str, list[dict]] = {"snapshot": [], "event": [], "stream": [], "status": [], "error": []}
    async with websockets.connect(url, open_timeout=10) as socket:
        first = json.loads(await asyncio.wait_for(socket.recv(), TIMEOUT_S))
        frames["snapshot"].append(first)
        await socket.send(json.dumps({"type": "ping"}))
        await socket.send(json.dumps({"type": "message", "text": text}))
        while True:
            try:
                raw = await asyncio.wait_for(socket.recv(), TIMEOUT_S)
            except asyncio.TimeoutError:
                frames["error"].append({"frame": "timeout"})
                break
            frame = json.loads(raw)
            kind = frame.get("type", "unknown")
            frames.setdefault(kind, []).append(frame)
            event = frame.get("event") or {}
            if kind == "event" and event.get("type") == "turn/end":
                break
    return frames


def main(argv: list[str]) -> int:
    """Run the smoke test.

    :param argv: command-line arguments.
    :returns: process exit code.
    """
    parser = argparse.ArgumentParser(description="Harness Python port end-to-end smoke")
    parser.add_argument("--base", default=DEFAULT_BASE)
    args = parser.parse_args(argv)

    base = args.base.rstrip("/")
    checks: list[tuple[str, bool, str]] = []

    health = _get(f"{base}/api/health")
    checks.append(("health", health.get("ok") is True, json.dumps(health)))

    catalog = _get(f"{base}/api/catalog")
    tool_names = [tool["name"] for tool in catalog.get("tools", [])]
    checks.append(("catalog.tools", len(tool_names) >= 6, ",".join(tool_names)))

    created = _post(
        f"{base}/api/sessions",
        # Pin the deterministic offline route so this check stays keyless and
        # independent of whatever provider the running server defaults to.
        {"cwd": ".", "provider": "mock", "model": "mock-echo"},
    )
    session_id = created["session"]["header"]["id"]
    checks.append(("session.create", bool(session_id), session_id))

    frames = asyncio.run(_drive(base, session_id, "列一下当前目录的文件"))
    event_types = [frame["event"]["type"] for frame in frames.get("event", [])]
    ordered = all(
        event_types.index(earlier) < event_types.index(later)
        for earlier, later in (
            ("turn/start", "user/message"),
            ("user/message", "step/start"),
            ("step/start", "assistant/message"),
            ("assistant/message", "tool/call"),
            ("tool/call", "tool/result"),
        )
        if earlier in event_types and later in event_types
    )
    checks.append(("ws.snapshot", bool(frames["snapshot"]), str(len(frames["snapshot"]))))
    checks.append(("ws.stream_chunks", len(frames["stream"]) >= 5, str(len(frames["stream"]))))
    checks.append(("events.order", ordered, ",".join(event_types)))
    checks.append(("events.turn_end", event_types.count("turn/end") == 1, str(event_types.count("turn/end"))))

    tool_results = [
        frame["event"]["data"]
        for frame in frames.get("event", [])
        if frame["event"]["type"] == "tool/result"
    ]
    bash_output = ""
    if tool_results:
        content = tool_results[0]["message"]["content"]
        bash_output = " ".join(block.get("text", "") for block in content)
    checks.append(("tool.executed", "mock" in bash_output, bash_output.strip()[:60] or "<empty>"))

    snapshot = _get(f"{base}/api/sessions/{session_id}")
    checks.append(("snapshot.messages", len(snapshot["messages"]) >= 4, str(len(snapshot["messages"]))))
    roles = [message["role"] for message in snapshot["messages"]]
    checks.append(("snapshot.roles", roles[:5] == ["system", "user", "assistant", "tool", "assistant"], ",".join(roles)))

    with urllib.request.urlopen(f"{base}/api/sessions/{session_id}/export", timeout=10) as response:
        jsonl = response.read().decode("utf-8")
    lines = [line for line in jsonl.splitlines() if line.strip()]
    checks.append(("export.jsonl", len(lines) == len(snapshot["events"]), f"{len(lines)} lines"))
    first = json.loads(lines[0])
    checks.append(("export.camelCase", "surfaceOp" in first or "seq" in first, json.dumps(sorted(first))[:80]))

    failed = [name for name, ok, _ in checks if not ok]
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<20} {detail}")
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
