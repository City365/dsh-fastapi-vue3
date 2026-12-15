"""One-shot Windows window enumeration or capture. Never capture the desktop."""

import base64
import ctypes as c
import json
import os
import sys
from ctypes import wintypes as w


def check_desktop():
    # Only observe the interactive desktop. Never switch to another desktop.
    desktop = user.OpenInputDesktop(0, False, 1)
    if not desktop:
        raise ValueError("DESKTOP_UNAVAILABLE")
    try:
        name = c.create_unicode_buffer(256)
        needed = w.DWORD()
        if not user.GetUserObjectInformationW(desktop, 2, name, c.sizeof(name), c.byref(needed)):
            raise ValueError("DESKTOP_UNAVAILABLE")
        if name.value.lower() != "default":
            raise ValueError("DESKTOP_UNAVAILABLE")
    finally:
        user.CloseDesktop(desktop)


def intersection(rect, r, monitor):
    x, y = max(r.left, rect.left), max(r.top, rect.top)
    width, height = min(r.right, rect.right) - x, min(r.bottom, rect.bottom) - y
    if width > 0 and height > 0:
        return dict(id=str(monitor), x=x-rect.left, y=y-rect.top, width=width, height=height)


def complete(bounds, monitors):
    return sum(m["width"] * m["height"] for m in monitors) == bounds["width"] * bounds["height"]


def geometry(hwnd):
    rect = w.RECT()
    if dwm.DwmGetWindowAttribute(hwnd, 9, c.byref(rect), c.sizeof(rect)) != 0:
        raise ValueError("WINDOW_CHANGED")
    dpi = user.GetDpiForWindow(hwnd)
    if not dpi or rect.right <= rect.left or rect.bottom <= rect.top or user.IsIconic(hwnd):
        raise ValueError("WINDOW_CHANGED")
    monitors = []

    @c.WINFUNCTYPE(w.BOOL, w.HMONITOR, w.HDC, c.POINTER(w.RECT), w.LPARAM)
    def region(monitor, dc, area, data):
        r = area.contents
        region = intersection(rect, r, monitor)
        if region:
            monitors.append(region)
        return True

    if not user.EnumDisplayMonitors(None, None, region, 0):
        raise ValueError("MONITOR_UNAVAILABLE")
    return dict(bounds=dict(x=rect.left, y=rect.top, width=rect.right-rect.left, height=rect.bottom-rect.top),
                dpi=dpi, monitors=sorted(monitors, key=lambda m: m["id"]))


def identity(hwnd, path):
    pid = w.DWORD()
    thread = user.GetWindowThreadProcessId(hwnd, c.byref(pid))
    if not thread or not user.IsWindowVisible(hwnd):
        return None
    process = kernel.OpenProcess(0x1000, False, pid)
    if not process:
        return None
    try:
        buffer = c.create_unicode_buffer(32768)
        size = w.DWORD(len(buffer))
        if not kernel.QueryFullProcessImageNameW(process, 0, buffer, c.byref(size)):
            return None
        if os.path.normcase(buffer.value) != os.path.normcase(path):
            return None
        stamps = [c.c_uint64() for _ in range(4)]
        if not kernel.GetProcessTimes(process, *(c.byref(t) for t in stamps)):
            return None
        return [hwnd.value, pid.value, thread, stamps[0].value]
    finally:
        kernel.CloseHandle(process)


def windows(path, status_only=False):
    result = []

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, data):
        hwnd = w.HWND(handle)
        token = identity(hwnd, path)
        if token:
            if status_only:
                result.append(True)
                return True
            title = c.create_unicode_buffer(512)
            user.GetWindowTextW(hwnd, title, len(title))
            try:
                current = geometry(hwnd)
            except ValueError:
                return True
            if identity(hwnd, path) == token:
                result.append(dict(token=token, title=title.value, bounds=current["bounds"],
                                   isOnScreen=bool(current["monitors"]), onCurrentSpace=None))
        return True

    if not user.EnumWindows(visit, 0):
        raise ValueError("WINDOW_UNAVAILABLE")
    return result


def capture(path, token):
    import cv2
    from windows_capture import WindowsCapture

    hwnd = w.HWND(token[0])
    if identity(hwnd, path) != token:
        raise ValueError("STALE_WINDOW")
    before = geometry(hwnd)
    if not complete(before["bounds"], before["monitors"]):
        raise ValueError("WINDOW_PARTLY_OFFSCREEN")
    frame_data = []
    session = WindowsCapture(window_hwnd=token[0], cursor_capture=False, secondary_window=False)

    @session.event
    def on_frame_arrived(frame, control):
        try:
            if (frame.width == before["bounds"]["width"] and frame.height == before["bounds"]["height"]
                    and frame.width * frame.height <= 32000000):
                ok, png = cv2.imencode(".png", frame.frame_buffer[:, :, :3])
                if ok and frame.frame_buffer[:, :, :3].any() and png.nbytes <= 20 * 1024 * 1024:
                    frame_data.append(base64.b64encode(png).decode("ascii"))
        finally:
            control.stop()

    @session.event
    def on_closed():
        pass

    session.start()
    if not frame_data or identity(hwnd, path) != token or geometry(hwnd) != before:
        raise ValueError("WINDOW_CHANGED")
    return {**before, "data": frame_data[0]}


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    user, kernel, dwm = c.windll.user32, c.windll.kernel32, c.windll.dwmapi
    user.OpenInputDesktop.restype = w.HANDLE
    user.GetUserObjectInformationW.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, c.POINTER(w.DWORD)]
    user.CloseDesktop.argtypes = [w.HANDLE]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)]
    kernel.GetProcessTimes.argtypes = [w.HANDLE] + [c.POINTER(c.c_uint64)] * 4
    try:
        if not user.SetProcessDpiAwarenessContext(c.c_void_p(-4)):
            raise ValueError("DPI_UNAVAILABLE")
        check_desktop()
        request = json.loads(sys.stdin.readline())
        path = request["path"]
        if "token" in request:
            result = capture(path, request["token"])
        elif request.get("statusOnly"):
            result = bool(windows(path, status_only=True))
        else:
            result = windows(path)
        check_desktop()
        print(json.dumps({"result": result}))
    except Exception as exc:
        print(json.dumps({"error": str(exc)[:300]}))
