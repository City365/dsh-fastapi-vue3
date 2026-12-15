"""Test the same transaction and cleanup paths without moving real input devices."""
import ctypes

import pytest

from dsh.contracts import HarnessError
from dsh.tools.desktop_actions import prepare
from dsh.tools.windows_input import Input, Transaction


class Device:
    def __init__(self):
        self.events = []
        self.points = []
        self.fault = None
        self.partial = False

    def guard(self, held):
        if self.fault and 1 in held:
            raise ValueError(self.fault)

    def pressed(self, vk):
        return False

    def send(self, *events):
        if self.partial and len(events) == 2:
            events = events[:1]
        for e in events:
            if e.kind:
                k = e.payload.key
                self.events.append(("up" if k.flags & 2 else "down", k.vk))
            else:
                self.events.append(("mouse", e.payload.mouse.flags))
        return len(events)

    def move(self, x, y):
        self.points.append((x, y))

    def confirm_hit(self):
        pass


def request(method, **params):
    state = dict(windowId="w", elements={"1": dict(focused=True, enabled=True, role="Edit")},
                 foreground=True, options={}, screenshot=False,
                 geometry=dict(bounds=dict(x=-100, y=23, width=200, height=100)))
    return prepare(method, dict(windowId="w", useSystemInput=True, **params), state)


def drag():
    return request("drag", fromX=0, fromY=250, toX=999, toY=999, relative=True,
                   durationMs=1, steps=4, modifiers=["ctrl", "shift"])


def test_native_layout_and_signed_virtual_desktop():
    assert ctypes.sizeof(Input) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    device = Device()
    Transaction(device).run(drag())
    assert device.points[0] == (-100, 48) and device.points[-1] == (99, 122)
    assert device.events[-3:] == [("mouse", 4), ("up", 16), ("up", 17)]


@pytest.mark.parametrize("reason", ["INPUT_CANCELLED", "CURSOR_CHANGED", "FOCUS_CHANGED"])
def test_drag_failure_releases_in_reverse_order(reason):
    device = Device()
    device.fault = reason
    tx = Transaction(device)
    with pytest.raises(ValueError, match=reason):
        tx.run(drag())
    assert not tx.held and len(device.points) == 1
    assert device.events == [("down", 17), ("down", 16), ("mouse", 2),
                             ("mouse", 4), ("up", 16), ("up", 17)]


def test_partial_chord_releases_key_then_modifier():
    device = Device()
    device.partial = True
    with pytest.raises(ValueError, match="INPUT_PARTIAL"):
        Transaction(device).run(request("pressKey", key="a", modifiers=["ctrl", "control"]))
    assert device.events == [("down", 17), ("down", 65), ("up", 65), ("up", 17)]


def test_never_release_user_key():
    device = Device()
    device.pressed = lambda vk: vk == 16
    with pytest.raises(ValueError):
        Transaction(device).run(drag())
    assert device.events == [("down", 17), ("up", 17)]


@pytest.mark.parametrize("method,params", [
    ("pressKey", dict(key="Tab", modifiers=["alt"])),
    ("pressKey", dict(key="a", modifiers=["win"])),
    ("pressKey", dict(key="v", modifiers=["ctrl"])),
    ("click", dict(x=1, y=1, relative=True, clickCount=4)),
    ("drag", dict(fromX=0, fromY=10, toX=1000, toY=0, relative=True)),
    ("paste", dict(text="x", format="binary")),
])
def test_reject_unsafe_system_request(method, params):
    with pytest.raises(HarnessError):
        request(method, **params)

@pytest.mark.parametrize("changed", [True, False])
def test_clipboard_close_sequence_and_external_copy(monkeypatch, changed):
    from types import SimpleNamespace
    from dsh.tools import windows_input as api

    writes = []
    class Fake:
        owner = SimpleNamespace(value=17)
        sequence = 5
        current = 17
        def __init__(self, io):
            self.u = self

        def OpenClipboard(self, owner):
            return True

        def CloseClipboard(self):
            self.sequence += 1

        def GetClipboardSequenceNumber(self):
            return self.sequence

        def GetClipboardOwner(self):
            return self.current

        def DestroyWindow(self, owner):
            pass

        def snapshot(self):
            return {13: b"before", 49152: b"HTML"}

        def publish(self, formats):
            writes.append(formats)

        restore = api.Clipboard.restore

    fake = Fake(None)
    monkeypatch.setattr(api, "Clipboard", lambda io: fake)
    with pytest.raises(RuntimeError):
        with api.temporary_clipboard(Device(), "TEST") as seq:
            assert seq == 6
            if changed:
                fake.current = 19
                fake.sequence += 1
            raise RuntimeError("interrupted")
    assert len(writes) == (1 if changed else 2)
    if not changed:
        assert writes[-1] == fake.snapshot()


def test_html_offsets_count_utf8_bytes():
    import re
    from dsh.tools.windows_input import html_payload
    fragment = "<b>示例</b>"
    data = html_payload(fragment)
    start, end, a, b = map(int, re.findall(rb":(\d{10})", data))
    assert data[a:b] == fragment.encode()
    assert data[start:end].endswith(b"</html>")
