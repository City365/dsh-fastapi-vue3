"""One foreground-only input transaction. No held input survives a request."""
import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
import sys
import time


class Mouse(c.Structure):
    _fields_ = [("x", c.c_int32), ("y", c.c_int32), ("data", c.c_uint32),
                ("flags", c.c_uint32), ("time", c.c_uint32), ("extra", c.c_size_t)]


class Key(c.Structure):
    _fields_ = [("vk", c.c_uint16), ("scan", c.c_uint16), ("flags", c.c_uint32),
                ("time", c.c_uint32), ("extra", c.c_size_t)]


class Payload(c.Union):
    _fields_ = [("mouse", Mouse), ("key", Key)]


class Input(c.Structure):
    _fields_ = [("kind", c.c_uint32), ("payload", Payload)]


def key(vk, up=False, scan=0):
    flags = (2 if up else 0) | (4 if scan else 0) | (1 if vk in (35, 36, 37, 38, 39, 40, 46) else 0)
    return Input(1, Payload(key=Key(vk, scan, flags)))


def mouse(flags, x=0, y=0, data=0):
    return Input(0, Payload(mouse=Mouse(x, y, data, flags)))


BUTTONS = {"left": (1, 2, 4), "right": (2, 8, 16), "middle": (4, 32, 64)}
MODIFIERS = {"ctrl": 17, "alt": 18, "shift": 16}


def require(value, reason="INPUT_REJECTED"):
    if not value:
        raise ValueError(reason)


class Desktop:
    def __init__(self, hwnd, check):
        import msvcrt
        self.user = c.windll.user32
        self.kernel = c.windll.kernel32
        self.hwnd = hwnd
        self.check = check
        self.pipe = w.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
        self.deadline = time.monotonic() + 15
        self.last_point = None

    def guard(self, owned):
        require(self.kernel.PeekNamedPipe(self.pipe, None, 0, None, None, None)
                and time.monotonic() < self.deadline, "INPUT_CANCELLED")
        self.check()
        for vk in (1, 2, 4, 5, 6, 16, 17, 18, 27, 91, 92):
            if vk not in owned:
                require(not self.pressed(vk), "PHYSICAL_INPUT_ACTIVE")
        if self.last_point:
            p = w.POINT()
            require(self.user.GetCursorPos(c.byref(p)))
            require((p.x, p.y) == self.last_point, "CURSOR_CHANGED")

    def pressed(self, vk):
        return self.user.GetAsyncKeyState(vk) & 0x8000

    def send(self, *events):
        batch = (Input * len(events))(*events)
        return self.user.SendInput(len(events), batch, c.sizeof(Input))

    def move(self, x, y):
        hit = self.user.WindowFromPoint(w.POINT(x, y))
        require(hit and self.user.GetAncestor(w.HWND(hit), 2) == self.hwnd.value, "POINTER_OBSCURED")
        p, rect = w.POINT(x, y), w.RECT()
        require(self.user.ScreenToClient(self.hwnd, c.byref(p)) and self.user.GetClientRect(self.hwnd, c.byref(rect))
                and 0 <= p.x < rect.right and 0 <= p.y < rect.bottom, "OUTSIDE_CLIENT")
        left, top, width, height = [self.user.GetSystemMetrics(i) for i in range(76, 80)]
        require(left <= x < left + width and top <= y < top + height)
        self.check()
        require(self.send(mouse(0xC001, ((x-left)*65536+32768)//width,
                                ((y-top)*65536+32768)//height)) == 1)
        self.last_point = (x, y)

    def confirm_hit(self):
        hit = self.user.WindowFromPoint(w.POINT(*self.last_point))
        require(hit and self.user.GetAncestor(w.HWND(hit), 2) == self.hwnd.value, "POINTER_OBSCURED")


class Transaction:
    def __init__(self, desktop):
        self.io = desktop
        self.held = {}

    def guard(self):
        self.io.guard(self.held)

    def pause(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self.guard()
            delay = end - time.monotonic()
            if delay <= 0:
                return
            time.sleep(min(delay, .015))

    def down(self, vk, press, release):
        self.guard()
        require(vk not in self.held and not self.io.pressed(vk), "INPUT_ALREADY_HELD")
        require(self.io.send(press) == 1)
        self.held[vk] = release

    def up(self, vk):
        require(self.io.send(self.held[vk]) == 1, "INPUT_RELEASE_FAILED")
        del self.held[vk]

    def tap(self, vk, scan=0):
        self.guard()
        require(not vk or not self.io.pressed(vk), "INPUT_ALREADY_HELD")
        release = key(vk, True, scan)
        sent = self.io.send(key(vk, False, scan), release)
        if sent == 1:
            self.held[vk] = release
        require(sent == 2, "INPUT_PARTIAL")

    @contextmanager
    def modifiers(self, names):
        try:
            for name in names:
                vk = MODIFIERS[name]
                self.down(vk, key(vk), key(vk, True))
            yield
        finally:
            # Cleanup deliberately ignores cancellation, geometry and foreground changes.
            for _ in range(2):
                for vk in reversed(list(self.held)):
                    if self.io.send(self.held[vk]) == 1:
                        del self.held[vk]
                if not self.held:
                    break
            require(not self.held, "INPUT_RELEASE_FAILED")

    def pointer(self, r):
        method = r["method"]
        b = r["geometry"]["bounds"]

        def move(x, y):
            self.guard()
            self.io.move(b["x"] + x, b["y"] + y)
            self.guard()
            self.io.confirm_hit()

        if method == "drag":
            move(r["fromX"], r["fromY"])
        else:
            move(r["x"], r["y"])
        if method == "mouseMove":
            return
        if method == "scroll":
            dx, dy = r["deltaX"], r["deltaY"]
            require(self.io.send(mouse(0x1000 if dx else 0x800, data=-120 * (dx or dy))) == 1)
            return
        vk, down, up = BUTTONS[r["button"]]
        for _ in range(r.get("clickCount", 1)):
            self.io.confirm_hit()
            self.down(vk, mouse(down), mouse(up))
            if method == "drag":
                for i in range(1, r["steps"] + 1):
                    self.pause(r["durationMs"] / (1000 * r["steps"]))
                    ratio = i / r["steps"]
                    move(round(r["fromX"] + (r["toX"] - r["fromX"]) * ratio),
                         round(r["fromY"] + (r["toY"] - r["fromY"]) * ratio))
            else:
                self.pause(r["holdMs"] / 1000)
            self.up(vk)

    def run(self, r):
        self.guard()
        if r["method"] == "paste":
            with temporary_clipboard(self.io, **r["params"]) as sequence:
                with self.modifiers(["ctrl"]):
                    require(self.io.user.GetClipboardSequenceNumber() == sequence, "CLIPBOARD_CHANGED")
                    self.tap(86)
                # Give the target time to consume WM_PASTE before restoring text.
                self.pause(.25)
        else:
            with self.modifiers(r.get("modifiers", ())):
                if r["method"] == "pressKey":
                    self.tap(r["virtualKey"])
                elif r["method"] == "typeText":
                    raw = r["params"]["text"].encode("utf-16-le")
                    for i in range(0, len(raw), 2):
                        self.tap(0, int.from_bytes(raw[i:i+2], "little"))
                else:
                    self.pointer(r)
        return dict(dispatched=True)


def html_payload(text):
    header = ("Version:1.0\r\nStartHTML:{:010d}\r\nEndHTML:{:010d}\r\n"
              "StartFragment:{:010d}\r\nEndFragment:{:010d}\r\n")
    start = len(header.format(0, 0, 0, 0))
    prefix, suffix = b"<html><body><!--StartFragment-->", b"<!--EndFragment--></body></html>"
    fragment = text.encode("utf-8")
    a = start + len(prefix)
    b = a + len(fragment)
    return header.format(start, b + len(suffix), a, b).encode() + prefix + fragment + suffix + b"\0"


class Clipboard:
    """Only bounded HGLOBAL text formats. No clipboard contents leave this worker."""
    extras = {"HTML Format", "Rich Text Format", "Chromium internal source RFH token",
              "Chromium Web Custom MIME Data Format", "Chromium internal source URL"}

    def __init__(self, io):
        self.u, self.k = u, k = io.user, io.kernel
        u.CreateWindowExW.restype = u.GetClipboardOwner.restype = w.HWND
        u.GetClipboardData.restype = u.SetClipboardData.restype = w.HANDLE
        k.GlobalAlloc.restype = k.GlobalLock.restype = w.HANDLE
        k.GlobalSize.restype = c.c_size_t
        self.owner = w.HWND(u.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, w.HWND(-3), None, None, None))
        require(self.owner, "CLIPBOARD_UNAVAILABLE")

    def snapshot(self):
        formats = []
        fmt = self.u.EnumClipboardFormats(0)
        while fmt:
            if fmt not in (1, 7, 13, 16):
                name = c.create_unicode_buffer(128)
                self.u.GetClipboardFormatNameW(fmt, name, len(name))
                require(fmt >= 49152 and name.value in self.extras, "CLIPBOARD_NON_TEXT")
            formats.append(fmt)
            fmt = self.u.EnumClipboardFormats(fmt)
        require(len(formats) == self.u.CountClipboardFormats(), "CLIPBOARD_CHANGED")
        previous = {}
        budget = 1024 * 1024
        for fmt in formats:
            handle = w.HANDLE(self.u.GetClipboardData(fmt))
            require(handle, "CLIPBOARD_UNAVAILABLE")
            size = self.k.GlobalSize(handle)
            require(0 < size <= budget, "CLIPBOARD_LIMIT")
            budget -= size
            ptr = self.k.GlobalLock(handle)
            require(ptr)
            try:
                previous[fmt] = c.string_at(ptr, size)
            finally:
                self.k.GlobalUnlock(handle)
        return previous

    def publish(self, formats):
        blocks = {}
        try:
            for fmt, data in formats.items():
                memory = w.HANDLE(self.k.GlobalAlloc(0x42, len(data)))
                require(memory)
                blocks[fmt] = memory
                ptr = self.k.GlobalLock(memory)
                require(ptr)
                try:
                    c.memmove(ptr, data, len(data))
                finally:
                    self.k.GlobalUnlock(memory)
            require(self.u.EmptyClipboard(), "CLIPBOARD_WRITE_FAILED")
            for fmt in formats:
                require(self.u.SetClipboardData(fmt, blocks[fmt]), "CLIPBOARD_WRITE_FAILED")
                del blocks[fmt]
        finally:
            for memory in blocks.values():
                self.k.GlobalFree(memory)

    def restore(self, sequence, previous):
        for _ in range(40):
            if self.u.OpenClipboard(self.owner):
                try:
                    if self.u.GetClipboardOwner() == self.owner.value and self.u.GetClipboardSequenceNumber() == sequence:
                        self.publish(previous)
                finally:
                    self.u.CloseClipboard()
                return
            time.sleep(.025)
        raise ValueError("CLIPBOARD_RESTORE_FAILED")


@contextmanager
def temporary_clipboard(io, text, html=False):
    clip = Clipboard(io)
    u = clip.u
    try:
        fmt = u.RegisterClipboardFormatW("HTML Format") if html else 13
        require(fmt)
        data = html_payload(text) if html else (text + "\0").encode("utf-16-le")
        require(u.OpenClipboard(clip.owner), "CLIPBOARD_BUSY")
        try:
            previous = clip.snapshot()
            io.guard({})
            try:
                clip.publish({fmt: data})
            except Exception:
                if not u.CountClipboardFormats() and previous:
                    clip.publish(previous)
                raise
        finally:
            u.CloseClipboard()
        sequence = u.GetClipboardSequenceNumber()
        require(u.GetClipboardOwner() == clip.owner.value, "CLIPBOARD_CHANGED")
        try:
            yield sequence
        finally:
            clip.restore(sequence, previous)
    finally:
        u.DestroyWindow(clip.owner)
