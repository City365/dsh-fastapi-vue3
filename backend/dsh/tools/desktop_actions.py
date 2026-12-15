"""Validate action intent before handing off to the single-window worker."""
from dsh.contracts import HarnessError


KEYS = {"Backspace": 8, "Enter": 13, "Home": 36, "End": 35, "Delete": 46,
        "ArrowLeft": 37, "ArrowRight": 39, "ArrowUp": 38, "ArrowDown": 40}
SYSTEM_ONLY = ("drag", "paste")
ACTIONS = (*SYSTEM_ONLY, "invoke", "setValue", "typeText", "pressKey", "mouseMove", "click", "scroll")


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
    system = params.get("useSystemInput", method in SYSTEM_ONLY)
    check(type(system) is bool and (system or method not in SYSTEM_ONLY))
    allowed = {"appHandle", "windowId", "snapshotId"}
    if system:
        check(method in ("pressKey", "typeText", "paste", "click", "drag", "mouseMove", "scroll"))
        check(state["foreground"] and "elementId" not in params)
        request["system"] = True
        allowed.add("useSystemInput")
        if method in ("pressKey", "click", "drag"):
            mods = params.get("modifiers", [])
            check(isinstance(mods, (tuple, list)) and all(m in ("ctrl", "control", "shift", "alt") for m in mods))
            request["modifiers"] = list(dict.fromkeys("ctrl" if m == "control" else m for m in mods))
            allowed.add("modifiers")
        if method in ("click", "drag"):
            allowed.add("mouseButton")
            check(params.get("mouseButton", "left") in ("left", "right", "middle"))
            request["button"] = params.get("mouseButton", "left")
        if method == "click":
            allowed.update(("clickCount", "holdMs"))
            for field, low, high in (("clickCount", 1, 3), ("holdMs", 0, 3000)):
                n = params.get(field, low)
                check(type(n) is int and low <= n <= high)
                request[field] = n
            check(request["holdMs"] * request["clickCount"] <= 5000)
        if method == "drag":
            allowed.update(("durationMs", "steps"))
            for field, default, high in (("steps", 24, 240), ("durationMs", 500, 5000)):
                n = params.get(field, default)
                check(type(n) is int and 1 <= n <= high)
                request[field] = n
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
    elif method in ("pressKey", "typeText", "paste"):
        focus = [v for v in state["elements"].values() if v["focused"] and v["enabled"]]
        check(state["foreground"] and len(focus) == 1 and focus[0]["role"] == "Edit")
        request["elementFocus"] = focus[0]
        if method == "paste":
            allowed.update(("text", "format"))
            text = params.get("text")
            check(isinstance(text, str) and 0 < len(text) <= 65536 and "\0" not in text)
            check(params.get("format", "text") in ("text", "html"))
            request["params"]["html"] = params.get("format") == "html"
            request["params"]["text"] = text
        elif method == "typeText":
            allowed.add("text")
            text = params.get("text")
            check(isinstance(text, str) and 0 < len(text) <= 512 and text.isprintable())
            request["params"]["text"] = text
        else:
            allowed.add("key")
            key = params.get("key")
            check(isinstance(key, str))
            if system and len(key) == 1 and key.isascii() and key.isalnum():
                request["virtualKey"] = ord(key.upper())
            else:
                check(key in KEYS)
                request["virtualKey"] = KEYS[key]
            if system:
                mods = request["modifiers"]
                check("alt" not in mods or (len(mods) == 1 and key in ("ArrowLeft", "ArrowRight")))
                if "ctrl" in mods:
                    check(key.lower() in ("a", "z", "y") or key in ("Home", "End", "ArrowLeft", "ArrowRight"))
                check(not ("shift" in mods and key == "Delete"))
    else:
        if method == "scroll":
            allowed.update(("deltaLinesX", "deltaLinesY"))
            dx, dy = params.get("deltaLinesX"), params.get("deltaLinesY")
            check(all(type(v) is int and -10 <= v <= 10 for v in (dx, dy)) and bool(dx) != bool(dy))
            request.update(deltaX=dx, deltaY=dy)
        allowed.add("relative")
        relative = params.get("relative", False)
        check(type(relative) is bool and (relative or state["screenshot"]))
        check(state["foreground"])
        for prefix in (("from", "to") if method == "drag" else ("",)):
            for axis, size in (("x", "width"), ("y", "height")):
                name = prefix + axis.upper() if prefix else axis
                allowed.add(name)
                n = params.get(name)
                extent = state["geometry"]["bounds"][size]
                check(type(n) is int and 0 <= n < (1000 if relative else extent))
                request[name] = n * extent // 1000 if relative else n
    check(set(params) <= allowed)
    return request
