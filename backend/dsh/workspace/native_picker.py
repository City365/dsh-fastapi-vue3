"""Cross-platform OS native directory picker (1:1 port of ``packages/host/directory-picker-native``).

Launches the host operating system's native folder selection dialog in an
isolated child process so FastAPI's asyncio event loop never blocks, Win32
``IFileOpenDialog`` activates directly in the foreground above the browser
window with Per-Monitor-V2 DPI scaling, and any superseded or disconnected
dialog process is terminated cleanly.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_DIALOG_TITLE",
    "NativePickResult",
    "pick_native_directory",
]

DEFAULT_DIALOG_TITLE = "选择文件夹"

# Exact 1:1 Python ctypes port of `win32-dialog-bindings.ts` + `win32-dialog-logic.ts`:
# Calls native Win32 COM IFileOpenDialog (FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_NOCHANGEDIR),
# sets Per-Monitor-V2 DPI awareness, and synthesizes VK_MENU (Alt) immediately before Show(0)
# so a background web server's child dialog pops straight to the foreground above the browser.
_WIN32_COM_SCRIPT = r"""
import ctypes
from ctypes import wintypes
import json
import os
import sys
import uuid

COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
FOS_NOCHANGEDIR = 0x8
FOS_PICKFOLDERS = 0x20
FOS_FORCEFILESYSTEM = 0x40
SIGDN_FILESYSPATH = -2147123200  # 0x80058000 signed int32
HRESULT_CANCELLED = -2147023673  # 0x800704C7 signed int32
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x2

SLOT_RELEASE = 2
SLOT_SHOW = 3
SLOT_SET_OPTIONS = 9
SLOT_SET_FOLDER = 12
SLOT_SET_TITLE = 17
SLOT_GET_RESULT = 20
SLOT_GET_DISPLAY_NAME = 5


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def make_guid(text: str) -> GUID:
    raw = uuid.UUID(text).bytes_le
    return GUID.from_buffer_copy(raw)


CLSID_FILE_OPEN_DIALOG = make_guid("dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7")
IID_IFILE_OPEN_DIALOG = make_guid("d57c7288-d4ad-4768-be02-9d969532d960")
IID_ISHELL_ITEM = make_guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")


def vtable_call(obj_ptr: ctypes.c_void_p, slot: int, restype, *argtypes):
    vtable = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    func_ptr = vtable[slot]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(func_ptr)


def main() -> None:
    title = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else "选择文件夹"
    initial_dir = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else ""
    dry_run = len(sys.argv) > 3 and sys.argv[3] == "--dry-run"

    user32 = ctypes.windll.user32
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32

    # Per-monitor-v2 -> per-monitor -> system-aware DPI opt-in (best-effort)
    try:
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        for ctx in (-4, -3, -2):
            if user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(ctx)):
                break
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    hr = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    if hr < 0:
        raise RuntimeError(f"CoInitializeEx failed: 0x{hr & 0xFFFFFFFF:08x}")

    dialog = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_FILE_OPEN_DIALOG),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IFILE_OPEN_DIALOG),
            ctypes.byref(dialog),
        )
        if hr < 0 or not dialog.value:
            raise RuntimeError(f"CoCreateInstance(FileOpenDialog) failed: 0x{hr & 0xFFFFFFFF:08x}")

        try:
            set_options = vtable_call(dialog, SLOT_SET_OPTIONS, ctypes.c_long, wintypes.DWORD)
            hr = set_options(dialog, FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_NOCHANGEDIR)
            if hr < 0:
                raise RuntimeError(f"SetOptions failed: 0x{hr & 0xFFFFFFFF:08x}")

            set_title = vtable_call(dialog, SLOT_SET_TITLE, ctypes.c_long, wintypes.LPCWSTR)
            hr = set_title(dialog, title)
            if hr < 0:
                raise RuntimeError(f"SetTitle failed: 0x{hr & 0xFFFFFFFF:08x}")

            if initial_dir and os.path.isdir(initial_dir):
                shell32.SHCreateItemFromParsingName.argtypes = [
                    wintypes.LPCWSTR,
                    ctypes.c_void_p,
                    ctypes.POINTER(GUID),
                    ctypes.POINTER(ctypes.c_void_p),
                ]
                shell32.SHCreateItemFromParsingName.restype = ctypes.c_long
                folder_item = ctypes.c_void_p()
                fhr = shell32.SHCreateItemFromParsingName(
                    os.path.normpath(initial_dir),
                    None,
                    ctypes.byref(IID_ISHELL_ITEM),
                    ctypes.byref(folder_item),
                )
                if fhr >= 0 and folder_item.value:
                    try:
                        set_folder = vtable_call(dialog, SLOT_SET_FOLDER, ctypes.c_long, ctypes.c_void_p)
                        set_folder(dialog, folder_item)
                    finally:
                        vtable_call(folder_item, SLOT_RELEASE, wintypes.ULONG)(folder_item)

            if dry_run:
                print(json.dumps({"path": None, "dryRun": True}))
                return

            # Grant foreground activation right before Show(0) (exact official win32-dialog-bindings.ts trick)
            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)

            show = vtable_call(dialog, SLOT_SHOW, ctypes.c_long, wintypes.HWND)
            hr = show(dialog, None)
            if hr == HRESULT_CANCELLED:
                print(json.dumps({"path": None}))
                return
            if hr < 0:
                raise RuntimeError(f"Show failed: 0x{hr & 0xFFFFFFFF:08x}")

            item = ctypes.c_void_p()
            get_result = vtable_call(dialog, SLOT_GET_RESULT, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
            hr = get_result(dialog, ctypes.byref(item))
            if hr < 0 or not item.value:
                raise RuntimeError(f"GetResult failed: 0x{hr & 0xFFFFFFFF:08x}")

            try:
                name_ptr = ctypes.c_void_p()
                get_name = vtable_call(
                    item,
                    SLOT_GET_DISPLAY_NAME,
                    ctypes.c_long,
                    ctypes.c_long,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = get_name(item, SIGDN_FILESYSPATH, ctypes.byref(name_ptr))
                if hr < 0 or not name_ptr.value:
                    raise RuntimeError(f"GetDisplayName failed: 0x{hr & 0xFFFFFFFF:08x}")
                try:
                    picked = ctypes.wstring_at(name_ptr.value)
                    print(json.dumps({"path": os.path.normpath(picked)}, ensure_ascii=False))
                finally:
                    ole32.CoTaskMemFree(name_ptr)
            finally:
                vtable_call(item, SLOT_RELEASE, wintypes.ULONG)(item)
        finally:
            vtable_call(dialog, SLOT_RELEASE, wintypes.ULONG)(dialog)
    finally:
        ole32.CoUninitialize()


if __name__ == "__main__":
    main()
"""

# Official macOS JXA NSOpenPanel script (from packages/host/directory-picker-native/src/native-picker.ts)
_MAC_JXA_SCRIPT = """
ObjC.import('AppKit');
function run(argv) {
  var app = $.NSApplication.sharedApplication;
  app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
  var panel = $.NSOpenPanel.openPanel;
  panel.canChooseFiles = false;
  panel.canChooseDirectories = true;
  panel.canCreateDirectories = true;
  panel.allowsMultipleSelection = false;
  panel.message = argv[0] || 'Select Workspace Directory';
  if (argv[1]) {
    panel.directoryURL = $.NSURL.fileURLWithPath(argv[1]);
  }
  $.NSOperationQueue.mainQueue.addOperationWithBlock(function() {
    app.activateIgnoringOtherApps(true);
  });
  if (panel.runModal !== $.NSModalResponseOK) return '';
  var urls = panel.URLs;
  if (urls.count < 1) return '';
  return ObjC.unwrap(urls.objectAtIndex(0).path);
}
"""

NativePickResult = dict[str, Any]
SubprocessRunner = Callable[[list[str]], Awaitable[tuple[int, str, str]]]

_ACTIVE_PROC: asyncio.subprocess.Process | None = None


async def _terminate_active_proc() -> None:
    """Terminate any lingering/orphaned native dialog child process cleanly."""
    global _ACTIVE_PROC
    proc = _ACTIVE_PROC
    _ACTIVE_PROC = None
    if proc is not None and proc.returncode is None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except Exception:  # noqa: BLE001 - force-kill fallback if terminate stalls
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


async def _exec_subprocess(argv: list[str]) -> tuple[int, str, str]:
    """Run ``argv`` without a shell and supersede any orphaned previous dialog."""
    global _ACTIVE_PROC
    await _terminate_active_proc()

    creationflags = getattr(os, "CREATE_NO_WINDOW", 0)
    if sys.platform == "win32" and creationflags == 0:
        creationflags = 0x08000000  # CREATE_NO_WINDOW
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **(
            {"creationflags": creationflags}
            if sys.platform == "win32" and creationflags
            else {}
        ),
    )
    _ACTIVE_PROC = proc
    try:
        stdout_b, stderr_b = await proc.communicate()
        return (
            proc.returncode if proc.returncode is not None else 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )
    except asyncio.CancelledError:
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        raise
    finally:
        if _ACTIVE_PROC is proc:
            _ACTIVE_PROC = None


async def pick_native_directory(
    *,
    title: str | None = None,
    initial_dir: str | None = None,
    platform_name: str | None = None,
    runner: SubprocessRunner | None = None,
) -> NativePickResult:
    """Open the host OS native folder picker and return ``{path, cancelled, available}``."""
    plat = platform_name or sys.platform
    exec_fn = runner or _exec_subprocess
    dialog_title = (title or "").strip() or DEFAULT_DIALOG_TITLE
    init_path = ""
    if initial_dir and initial_dir.strip():
        candidate = Path(initial_dir.strip()).expanduser()
        if candidate.is_dir():
            init_path = str(candidate)

    if plat == "win32":
        argv = [sys.executable, "-c", _WIN32_COM_SCRIPT, dialog_title, init_path]
        code, stdout, stderr = await exec_fn(argv)
        if code != 0:
            # If superseded by a newer click, treat as cancelled rather than unavailable.
            if code < 0 or code in (1, 15) and not stderr.strip():
                return {"path": None, "cancelled": True, "available": True}
            return {
                "path": None,
                "cancelled": False,
                "available": False,
                "error": (stderr or stdout or f"picker exited with {code}").strip(),
            }
        raw_line = stdout.strip().splitlines()[-1] if stdout.strip() else ""
        try:
            parsed = json.loads(raw_line) if raw_line else {}
            picked = parsed.get("path")
        except ValueError:
            picked = raw_line or None
        if isinstance(picked, str) and picked.strip():
            return {"path": picked.strip(), "cancelled": False, "available": True}
        return {"path": None, "cancelled": True, "available": True}

    if plat == "darwin":
        argv = ["osascript", "-l", "JavaScript", "-e", _MAC_JXA_SCRIPT, dialog_title, init_path]
        try:
            code, stdout, stderr = await exec_fn(argv)
        except FileNotFoundError:
            return {"path": None, "cancelled": False, "available": False}
        if code != 0:
            return {
                "path": None,
                "cancelled": False,
                "available": False,
                "error": stderr.strip(),
            }
        picked = stdout.strip()
        if picked:
            return {"path": picked, "cancelled": False, "available": True}
        return {"path": None, "cancelled": True, "available": True}

    # Linux: zenity -> kdialog when DISPLAY/WAYLAND_DISPLAY is present
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY") and runner is None:
        return {"path": None, "cancelled": False, "available": False}

    if shutil.which("zenity") or runner is not None:
        argv = ["zenity", "--file-selection", "--directory", f"--title={dialog_title}"]
        if init_path:
            argv.append(f"--filename={init_path.rstrip('/')}/")
        try:
            code, stdout, _stderr = await exec_fn(argv)
            picked = stdout.strip()
            if code == 0 and picked:
                return {"path": picked, "cancelled": False, "available": True}
            if code == 1:
                return {"path": None, "cancelled": True, "available": True}
        except FileNotFoundError:
            pass

    if shutil.which("kdialog"):
        argv = ["kdialog", "--getexistingdirectory", init_path or str(Path.home()), "--title", dialog_title]
        try:
            code, stdout, _stderr = await exec_fn(argv)
            picked = stdout.strip()
            if code == 0 and picked:
                return {"path": picked, "cancelled": False, "available": True}
            if code == 1:
                return {"path": None, "cancelled": True, "available": True}
        except FileNotFoundError:
            pass

    return {"path": None, "cancelled": False, "available": False}
