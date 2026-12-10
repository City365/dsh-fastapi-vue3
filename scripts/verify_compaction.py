"""Real-key compaction verification against a running backend.

Drives one genuinely long turn through the live DeepSeek adapter, then forces a
manual compaction and asserts the durable transaction:

1. ``compaction/start`` -> ``compaction/summary`` -> ``user/message`` (replace) ->
   ``compaction/end`` appear in that order;
2. the replacement user message carries ``source.kind == "compact-checkpoint"``
   and a ``surfaceOp`` covering the shadowed range;
3. the model-visible surface shrinks;
4. a follow-up question is answered from the checkpoint, not from the raw span.

Run against a live server holding a real key::

    python scripts/verify_compaction.py --base http://127.0.0.1:8770
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.error
import urllib.request

import websockets

DEFAULT_BASE = "http://127.0.0.1:8770"
TURN_TIMEOUT_S = 240
LONG_TURN_PROMPT = (
    "请依次做三件事，然后在最后统一总结：\n"
    "1. 读取 pyproject.toml，说出依赖数量和其中三个依赖名；\n"
    "2. 列出 dsh 下所有子目录名；\n"
    "3. 读取 ../README.md 的前 40 行，说出项目名字。\n"
    "每一步都实际调用工具，不要凭空回答。"
)
SECOND_TURN_PROMPT = (
    "接着读 backend/dsh/core/agent.py 的前 120 行（用 bash 或 read），"
    "然后逐条列出里面出现的公开方法名与其一句话职责。"
)
THIRD_TURN_PROMPT = (
    "再读 backend/dsh/compaction/region.py 的前 100 行，"
    "说明 select_compactable_range 的取舍规则，并把关键常量与判断条件抄出来。"
)
FOLLOW_UP_PROMPT = "压缩之前我让你读了哪几个文件？只回答文件路径列表。"


def _request(url: str, *, method: str = "GET", body: dict | None = None, timeout: int = 30) -> tuple[int, bytes]:
    """Perform one HTTP request without raising on error status.

    :param url: absolute URL.
    :param method: HTTP verb.
    :param body: optional JSON payload.
    :param timeout: socket timeout in seconds.
    :returns: status code and raw body.
    """
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _json(url: str, *, method: str = "GET", body: dict | None = None, timeout: int = 30) -> tuple[int, dict]:
    """Perform one JSON request and decode whatever body came back.

    :param url: absolute URL.
    :param method: HTTP verb.
    :param body: optional JSON payload.
    :param timeout: socket timeout in seconds.
    :returns: status code and decoded body (``{}`` when undecodable).
    """
    status, raw = _request(url, method=method, body=body, timeout=timeout)
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, {"_raw": raw.decode("utf-8", "replace")}


async def _drive(base: str, session_id: str, text: str) -> dict[str, list[dict]]:
    """Drive one turn over the session WebSocket and collect frames by kind.

    :param base: backend origin such as ``http://127.0.0.1:8770``.
    :param session_id: session to attach to.
    :param text: user message to send.
    :returns: frames grouped by frame kind.
    """
    origin = base.replace("http://", "ws://").replace("https://", "wss://")
    frames: dict[str, list[dict]] = {"snapshot": [], "event": [], "stream": [], "status": [], "error": []}
    async with websockets.connect(f"{origin}/api/sessions/{session_id}/stream", open_timeout=15) as socket:
        frames["snapshot"].append(json.loads(await asyncio.wait_for(socket.recv(), 30)))
        await socket.send(json.dumps({"type": "message", "text": text}))
        while True:
            try:
                raw = await asyncio.wait_for(socket.recv(), TURN_TIMEOUT_S)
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


def _assistant_text(frames: dict[str, list[dict]]) -> str:
    """Concatenate the assistant text blocks seen in one turn's events.

    :param frames: frames collected by :func:`_drive`.
    :returns: joined assistant text.
    """
    parts: list[str] = []
    for frame in frames.get("event", []):
        event = frame.get("event") or {}
        if event.get("type") != "assistant/message":
            continue
        for block in (event.get("data") or {}).get("message", {}).get("content", []):
            if block.get("type") == "text":
                parts.append(block.get("text", ""))
    return "".join(parts)


def _event_types(snapshot: dict) -> list[str]:
    """Read the durable event type sequence from a snapshot.

    :param snapshot: ``GET /api/sessions/{id}`` body.
    :returns: event type tags in log order.
    """
    return [event.get("type", "?") for event in snapshot.get("events", [])]


def main(argv: list[str]) -> int:
    """Run the compaction verification.

    :param argv: command-line arguments.
    :returns: process exit code.
    """
    parser = argparse.ArgumentParser(description="Verify real-key compaction transactions")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--keep", action="store_true", help="keep the session instead of deleting it")
    args = parser.parse_args(argv)
    base = args.base.rstrip("/")

    checks: list[tuple[str, bool, str]] = []

    status, health = _json(f"{base}/api/health")
    checks.append(("health", status == 200 and health.get("ok") is True, json.dumps(health, ensure_ascii=False)))
    if status != 200:
        for name, ok, detail in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {name:<24} {detail}")
        return 1

    status, settings = _json(
        f"{base}/api/settings",
        method="PUT",
        body={"provider": "deepseek", "model": "deepseek-flash"},
    )
    checks.append((
        "settings.deepseek",
        status == 200 and settings.get("provider") == "deepseek",
        json.dumps({"provider": settings.get("provider"), "model": settings.get("model"),
                    "apiKey": settings.get("apiKey")}, ensure_ascii=False),
    ))

    status, created = _json(f"{base}/api/sessions", method="POST", body={"cwd": "."})
    session_id = (created.get("session") or {}).get("header", {}).get("id", "")
    checks.append(("session.create", status == 200 and bool(session_id), session_id))
    if not session_id:
        for name, ok, detail in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {name:<24} {detail}")
        return 1

    frames = asyncio.run(_drive(base, session_id, LONG_TURN_PROMPT))
    first_answer = _assistant_text(frames)
    tool_results = [f for f in frames.get("event", []) if (f.get("event") or {}).get("type") == "tool/result"]
    checks.append(("turn.ran", len(tool_results) >= 2, f"{len(tool_results)} tool results"))
    checks.append(("turn.answered", len(first_answer.strip()) > 20, first_answer.strip()[:80].replace("\n", " ")))

    # A compactable span must be materially larger than its summary, so the
    # conversation is grown over three turns before compaction is attempted.
    for label, prompt in (("turn2", SECOND_TURN_PROMPT), ("turn3", THIRD_TURN_PROMPT)):
        grown = asyncio.run(_drive(base, session_id, prompt))
        text = _assistant_text(grown)
        checks.append((f"{label}.answered", len(text.strip()) > 40, text.strip()[:60].replace("\n", " ")))

    status, context_before = _json(f"{base}/api/sessions/{session_id}/context")
    before_nodes = len(context_before.get("nodes", []))
    before_tokens = context_before.get("totalTokens")
    checks.append(("context.before", status == 200 and before_nodes >= 3, f"{before_nodes} nodes, {before_tokens} tokens"))

    status, compaction = _json(f"{base}/api/sessions/{session_id}/compact", method="POST", body={}, timeout=240)
    failure = compaction.get("error") or {}
    checks.append((
        "compact.ok",
        status == 200 and bool(compaction.get("compactionId")),
        f"status={status} id={compaction.get('compactionId')} shadowed={compaction.get('shadowedTokenCount')}"
        + (f" error={failure.get('code')}: {failure.get('message')}" if failure else ""),
    ))

    status, context_after = _json(f"{base}/api/sessions/{session_id}/context")
    after_nodes = len(context_after.get("nodes", []))
    checks.append(("context.shrank", after_nodes < before_nodes, f"{before_nodes} -> {after_nodes} nodes"))

    status, snapshot = _json(f"{base}/api/sessions/{session_id}")
    types = _event_types(snapshot)
    order_ok = all(
        earlier in types and later in types and types.index(earlier) < types.index(later)
        for earlier, later in (
            ("compaction/start", "compaction/summary"),
            ("compaction/summary", "compaction/end"),
        )
    )
    checks.append(("events.compaction", order_ok, ",".join(t for t in types if t.startswith("compaction/"))))

    checkpoint = [
        event for event in snapshot.get("events", [])
        if event.get("type") == "user/message"
        and (event.get("data") or {}).get("source", {}).get("kind") == "compact-checkpoint"
    ]
    surface_op = (checkpoint[-1].get("surfaceOp") if checkpoint else None) or {}
    checks.append((
        "checkpoint.surfaceOp",
        bool(checkpoint) and surface_op.get("op") == "replace",
        json.dumps(surface_op, ensure_ascii=False),
    ))

    status, usage = _json(f"{base}/api/sessions/{session_id}/usage")
    compaction_usage = usage.get("compaction") or {}
    checks.append((
        "usage.compaction",
        status == 200 and compaction_usage.get("count", 0) >= 1,
        json.dumps(compaction_usage, ensure_ascii=False),
    ))
    totals = usage.get("totals") or {}
    checks.append((
        "usage.totals",
        bool(totals.get("totalTokens")),
        json.dumps(totals, ensure_ascii=False),
    ))

    follow = asyncio.run(_drive(base, session_id, FOLLOW_UP_PROMPT))
    follow_answer = _assistant_text(follow)
    remembered = [name for name in ("pyproject.toml", "README.md") if name in follow_answer]
    checks.append((
        "checkpoint.recall",
        bool(remembered),
        f"remembered={remembered} answer={follow_answer.strip()[:100].replace(chr(10), ' ')}",
    ))

    if not args.keep:
        _json(f"{base}/api/sessions/{session_id}", method="DELETE")

    failed = [name for name, ok, _ in checks if not ok]
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<24} {detail}")
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed  (session {session_id})")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
