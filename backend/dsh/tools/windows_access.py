"""Window-scoped UI Automation. Loaded only by the disposable Windows worker."""
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import uuid


def window_app_id(hwnd, process):
    """Prefer the explicit window property, then packaged process identity."""
    shell = c.windll.shell32
    ole = c.windll.ole32
    store = c.c_void_p()
    iid = uuid.UUID("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99").bytes_le
    key = uuid.UUID("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3").bytes_le + (5).to_bytes(4, "little")
    initialized = ole.CoInitializeEx(None, 0)
    try:
        if shell.SHGetPropertyStoreForWindow(hwnd, iid, c.byref(store)) == 0 and store:
            table = c.cast(store, c.POINTER(c.POINTER(c.c_void_p))).contents
            release = c.WINFUNCTYPE(w.ULONG, c.c_void_p)(table[2])
            get = c.WINFUNCTYPE(w.LONG, c.c_void_p, c.c_void_p, c.c_void_p)(table[5])
            value = c.create_string_buffer(24)
            try:
                if get(store, key, value) == 0 and c.c_ushort.from_buffer(value).value == 31:
                    text = c.c_wchar_p.from_buffer(value, 8).value
                    if text:
                        return text
            finally:
                ole.PropVariantClear(value)
                release(store)
    finally:
        if initialized >= 0:
            ole.CoUninitialize()
    size = w.DWORD(256)
    buffer = c.create_unicode_buffer(size.value)
    if c.windll.kernel32.GetApplicationUserModelId(w.HANDLE(process), c.byref(size), buffer) == 0:
        return buffer.value or None
    return None


def automation(hwnd, pid, options, target=None):
    import clr
    from System import IntPtr
    directory = "Framework64" if c.sizeof(c.c_void_p) == 8 else "Framework"
    root = Path(os.environ["SystemRoot"]) / "Microsoft.NET" / directory / "v4.0.30319" / "WPF"
    for name in ("WindowsBase", "UIAutomationTypes", "UIAutomationClient"):
        clr.AddReference(str(root / (name + ".dll")))
    from System.Windows.Automation import AutomationElement, TreeWalker

    walker = TreeWalker.ControlViewWalker
    nodes, lines = {}, []
    truncated = unreadable = False
    limit = options.get("maxElements", 2000)
    depth_limit = options.get("maxDepth", 25)
    remaining = 64000

    def visit(element, depth):
        nonlocal truncated, unreadable, remaining
        if len(lines) >= limit or remaining < 512:
            truncated = True
            return
        current = element.Current
        if current.ProcessId != pid or current.IsPassword:
            lines.append("  " * depth + "[protected]")
            return
        role = current.ControlType.ProgrammaticName.split(".")[-1]
        name = " ".join(str(current.Name or "").split())[:240]
        rect = current.BoundingRectangle
        bounds = [int(n) for n in (rect.X, rect.Y, rect.Width, rect.Height)] if not rect.IsEmpty else []
        node = dict(runtime=list(element.GetRuntimeId()), role=role, name=name, bounds=bounds,
                    enabled=bool(current.IsEnabled and not current.IsOffscreen), focused=bool(current.HasKeyboardFocus))
        key = str(len(nodes) + 1)
        nodes[key] = (node, element)
        line = "  " * depth + f"[{key}] {role} {name}"
        if node["focused"]:
            line += " focused"
        if not node["enabled"]:
            line += " disabled"
        if options.get("details"):
            line += f" {bounds}"
        lines.append(line)
        remaining -= len(line)
        if len(lines) >= limit:
            truncated = True
            return
        try:
            child = walker.GetFirstChild(element)
            if depth >= depth_limit:
                truncated |= child is not None
                return
            while child is not None and not truncated and len(lines) < limit:
                try:
                    visit(child, depth + 1)
                except Exception:
                    unreadable = True
                    lines.append("[unreadable]")
                child = walker.GetNextSibling(child)
        except Exception:
            unreadable = True

    visit(AutomationElement.FromHandle(IntPtr(hwnd.value)), 0)
    if target is not None:
        matches = [element for node, element in nodes.values() if node == target]
        if len(matches) != 1 or not target["enabled"]:
            raise ValueError("STALE_ELEMENT")
        return matches[0]
    return dict(tree="\n".join(lines), truncated=truncated, hasUnreadableElements=unreadable,
                elements={k: v[0] for k, v in nodes.items()})

def action(hwnd, token, request, verify):
    """Send only to a validated window/control. Never inject into the global input stream."""
    user = c.windll.user32
    for name in ("GetForegroundWindow", "GetAncestor", "WindowFromPoint"):
        getattr(user, name).restype = w.HWND
    method = request["method"]
    params = request["params"]
    expected = request["geometry"]

    def check():
        if verify() != expected or ("element" not in request and user.GetForegroundWindow() != hwnd.value):
            raise ValueError("FOCUS_OR_WINDOW_CHANGED")

    def owned(handle):
        pid = w.DWORD()
        if (not handle or user.GetAncestor(w.HWND(handle), 2) != hwnd.value
                or user.GetWindowThreadProcessId(w.HWND(handle), c.byref(pid)) != token[2]
                or pid.value != token[1]):
            raise ValueError("WRONG_TARGET")
        return w.HWND(handle)

    def message(handle, msg, key, data):
        check()
        result = c.c_size_t()
        if not user.SendMessageTimeoutW(owned(handle), msg, key, data, 0x22, 300, c.byref(result)):
            raise ValueError("INPUT_UNCONFIRMED")

    def system_input(guard):
        from windows_input import Desktop, Transaction
        return Transaction(Desktop(hwnd, guard)).run(request)

    check()
    if request.get("system") and "elementFocus" not in request:
        return system_input(check)
    if "element" in request:
        element = automation(hwnd, token[1], request["options"], request["element"])
        from System.Windows.Automation import InvokePattern, ValuePattern
        if method == "setValue":
            pattern = element.GetCurrentPattern(ValuePattern.Pattern)
            check()
            pattern.SetValue(params["value"])
        else:
            pattern = element.GetCurrentPattern(InvokePattern.Pattern)
            check()
            pattern.Invoke()
    elif method in ("typeText", "pressKey", "paste"):
        # GUITHREADINFO contains six HWNDs and a RECT.
        class GuiInfo(c.Structure):
            _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("handles", w.HWND * 6), ("rect", w.RECT)]

        def focused():
            info = GuiInfo()
            info.size = c.sizeof(info)
            if not user.GetGUIThreadInfo(token[2], c.byref(info)) or info.flags & ~1 or info.handles[0] != hwnd.value:
                raise ValueError("FOCUS_UNAVAILABLE")
            return owned(info.handles[1]).value

        handle = focused()
        element = automation(hwnd, token[1], request["options"], request["elementFocus"])
        if element.Current.NativeWindowHandle != handle:
            raise ValueError("FOCUSED_HANDLE_MISMATCH")
        if not element.Current.HasKeyboardFocus:
            raise ValueError("FOCUS_CHANGED")
        if request.get("system"):
            def check_focus():
                check()
                if focused() != handle or element.Current.IsPassword or not element.Current.HasKeyboardFocus:
                    raise ValueError("FOCUS_CHANGED")
            return system_input(check_focus)
        if method == "typeText":
            raw = params["text"].encode("utf-16-le")
            for i in range(0, len(raw), 2):
                if focused() != handle:
                    raise ValueError("FOCUS_CHANGED")
                message(handle, 0x102, int.from_bytes(raw[i:i+2], "little"), 1)
        else:
            key = request["virtualKey"]
            if focused() != handle:
                raise ValueError("FOCUS_CHANGED")
            message(handle, 0x100, key, 1)
            message(handle, 0x101, key, -1073741823)
    else:
        bounds = expected["bounds"]
        point = w.POINT(bounds["x"] + request["x"], bounds["y"] + request["y"])
        if not (-32768 <= point.x <= 32767 and -32768 <= point.y <= 32767):
            raise ValueError("INVALID_POINT")
        absolute = (point.x & 65535) | ((point.y & 65535) << 16)
        handle = user.WindowFromPoint(point)
        child = owned(handle)
        if not user.ScreenToClient(child, c.byref(point)):
            raise ValueError("INVALID_POINT")
        rect = w.RECT()
        if not user.GetClientRect(child, c.byref(rect)) or not (0 <= point.x < rect.right and 0 <= point.y < rect.bottom):
            raise ValueError("OUTSIDE_CLIENT")
        xy = point.x | (point.y << 16)
        if method == "scroll":
            dx, dy = request["deltaX"], request["deltaY"]
            message(handle, 0x20E if dx else 0x20A, ((dx or -dy) * 120) << 16, absolute)
        elif method == "mouseMove":
            message(handle, 0x200, 0, xy)
        else:
            # A single button message avoids a stranded press if this process is killed.
            name = c.create_unicode_buffer(256)
            user.GetClassNameW(child, name, len(name))
            if not name.value.lower().startswith(("button", "windowsforms10.button.")):
                raise ValueError("UNSUPPORTED_CLICK_TARGET")
            message(handle, 0x00F5, 0, 0)
    return {"dispatched": True}
