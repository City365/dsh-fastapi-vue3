"""Validate action intent before handing off to the single-window worker."""
from dsh.contracts import HarnessError


KEYS = {"Backspace": 8, "Enter": 13, "Home": 36, "End": 35, "Delete": 46,
        "ArrowLeft": 37, "ArrowRight": 39, "ArrowUp": 38, "ArrowDown": 40}
ACTIONS = ("invoke", "setValue", "typeText", "pressKey", "mouseMove", "click", "scroll")


def check(condition):
    if not condition:
        raise HarnessError("Invalid action or stale observation. Observe the window again.", "CUA_STALE_INPUT")


def tree_options(params):
    depth, count = params.get("maxDepth", 25), params.get("maxElements", 2000)
    check(type(depth) is int and 1 <= depth <= 250 and type(count) is int and 1 <= count <= 10000)
    return dict(maxDepth=depth, maxElements=count, details=params.get("details") is True)


def prepare(method, params, state):
    check(method in ACTIONS and state and state["windowId"] == params["windowId"])
    check("snapshotId" not in params or params["snapshotId"] == state["snapshotId"])
    request = dict(method=method, geometry=state["geometry"], options=state["options"], params={})
    allowed = {"appHandle", "windowId", "snapshotId"}
    if method in ("invoke", "setValue") or (method == "click" and "elementId" in params):
        allowed.add("elementId")
        check(params.get("snapshotId") == state["snapshotId"])
        check(isinstance(params.get("elementId"), str))
        target = state["elements"].get(params.get("elementId"))
        check(target and target["enabled"])
        request["element"] = target
        if method == "setValue":
            allowed.add("value")
            value = params.get("value")
            check(isinstance(value, str) and len(value) <= 4096 and "\0" not in value)
            request["params"]["value"] = value
    elif method in ("pressKey", "typeText"):
        focus = [v for v in state["elements"].values() if v["focused"] and v["enabled"]]
        check(state["foreground"] and len(focus) == 1 and focus[0]["role"] == "Edit")
        request["elementFocus"] = focus[0]
        if method == "typeText":
            allowed.add("text")
            text = params.get("text")
            check(isinstance(text, str) and 0 < len(text) <= 512 and text.isprintable())
            request["params"]["text"] = text
        else:
            allowed.add("key")
            check(isinstance(params.get("key"), str) and params["key"] in KEYS)
            request["virtualKey"] = KEYS[params["key"]]
    else:
        if method == "scroll":
            allowed.update(("deltaLinesX", "deltaLinesY"))
            dx, dy = params.get("deltaLinesX"), params.get("deltaLinesY")
            check(all(type(v) is int and -10 <= v <= 10 for v in (dx, dy)) and bool(dx) != bool(dy))
            request.update(deltaX=dx, deltaY=dy)
        allowed.update(("x", "y", "relative"))
        relative = params.get("relative", False)
        check(type(relative) is bool and (relative or state["screenshot"]))
        check(state["foreground"])
        for axis, size in (("x", "width"), ("y", "height")):
            n = params.get(axis)
            extent = state["geometry"]["bounds"][size]
            check(type(n) is int and 0 <= n < (1000 if relative else extent))
            request[axis] = n * extent // 1000 if relative else n
    check(set(params) <= allowed)
    return request
