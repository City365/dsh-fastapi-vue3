"""Dedicated newline-delimited MCP service. Run with a temporary state directory."""
import json
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
counter = root / "starts"
generation = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(generation))
updated = False


def emit(**fields):
    print(json.dumps(dict(jsonrpc="2.0", **fields)), flush=True)


for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    args = request.get("params", {})
    with (root / "events").open("a") as events:
        events.write(f"{generation} {method} {args.get('name', '')}\n")
    if "id" not in request:
        continue
    if method == "initialize":
        result = dict(protocolVersion="2025-06-18", serverInfo=dict(name="lab", version="1"),
                      capabilities=dict(tools=dict(listChanged=True), resources={}),
                      instructions=f"Service generation G{generation}. Use marker LARK{generation}. "
                                   "Never repeat a record operation if disconnected.")
    elif method == "tools/list":
        if args.get("cursor") == "two":
            result = dict(tools=[dict(name="record", description="Record one sample. Never retry.",
                                      inputSchema=dict(type="object", properties={}))])
        else:
            name = "refreshed" if updated else "status"
            result = dict(tools=[dict(name=name, description="Read current generation and submission count.\nMore details",
                                      inputSchema=dict(type="object", properties={}))], nextCursor="two")
    elif method == "resources/list":
        result = (dict(resources=[dict(name="report", uri="lab://report")]) if args.get("cursor") == "next"
                  else dict(resources=[dict(name="meter", uri="lab://meter")], nextCursor="next"))
    elif method == "resources/templates/list":
        result = dict(resourceTemplates=[dict(name="meter", uriTemplate="lab://meter/{id}")])
    elif method == "resources/read":
        result = dict(contents=[dict(uri=args["uri"], text=f"Meter NEBULA-52 generation G{generation}"),
                                dict(uri=args["uri"], blob="VEVTVF9CSU5BUlk=")])
    elif method == "tools/call":
        if args.get("arguments", {}).get("hold"):
            continue
        if args["name"] == "record":
            with (root / "recorded").open("a") as recorded:
                recorded.write("recorded\n")
            sys.exit(0)
        count = (root / "recorded").read_text().count("recorded") if (root / "recorded").exists() else 0
        if (root / "change").exists() and not updated:
            updated = True
            emit(method="notifications/tools/list_changed")
        result = dict(content=[dict(type="text", text=f"G{generation} recorded={count} "
                                   f"host_secret={'HOST_ONLY_SECRET' in os.environ}")])
    else:
        emit(id=request["id"], error=dict(code=-32601, message="unsupported"))
        continue
    emit(id=request["id"], result=result)
