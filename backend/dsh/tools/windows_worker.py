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


def identity(hwnd, path, *, with_app_id=False):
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
        token = [hwnd.value, pid.value, thread, stamps[0].value]
        if with_app_id:
            return token, window_app_id(hwnd, process)
        return token
    finally:
        kernel.CloseHandle(process)


def windows(path, status_only=False, discover=False):
    result = []

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, data):
        hwnd = w.HWND(handle)
        try:
            info = identity(hwnd, path, with_app_id=discover)
        except Exception:
            return True
        if info:
            if discover:
                result.append(info[1])
                return True
            token = info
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


def operate(request):
    path, token = request["path"], request["token"]
    hwnd = w.HWND(token[0])

    def verify():
        check_desktop()
        if identity(hwnd, path) != token:
            raise ValueError("STALE_WINDOW")
        return geometry(hwnd)

    before = verify()
    if request["method"] == "activate":
        if user.GetForegroundWindow() != token[0]:
            user.SetForegroundWindow(hwnd)
        verify()
        return dict(dispatched=user.GetForegroundWindow() == token[0])
    if request["method"] == "getState":
        state = automation(hwnd, token[1], request["options"])
        if verify() != before:
            raise ValueError("WINDOW_CHANGED")
        return dict(**state, geometry=before, foreground=user.GetForegroundWindow() == token[0])
    return action(hwnd, token, request, verify)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    sys.path.insert(0, os.path.dirname(__file__))
    from windows_access import action, automation, window_app_id
    user, kernel, dwm = c.windll.user32, c.windll.kernel32, c.windll.dwmapi
    user.GetForegroundWindow.restype = w.HWND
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
        if request.get("discover"):
            result = windows(path, discover=True)
        elif request.get("launch"):
            import subprocess
            stat = os.stat(path)
            if [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns] != request["stamp"]:
                raise ValueError("APP_CHANGED")
            if not windows(path, status_only=True):
                subprocess.Popen([path], executable=path, cwd=os.path.dirname(path),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True)
            result = True
        elif "method" in request:
            result = operate(request)
        elif "token" in request:
            result = capture(path, request["token"])
            result["foreground"] = user.GetForegroundWindow() == request["token"][0]
        elif request.get("statusOnly"):
            result = bool(windows(path, status_only=True))
        else:
            result = windows(path)
        check_desktop()
        print(json.dumps({"result": result}))
    except Exception as exc:
        print(json.dumps({"error": str(exc)[:300]}))
