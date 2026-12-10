"""Windows security-descriptor and atomic-replace helpers for local file writes.

1:1 Python port of ``packages/fs/fs-local/src/win32.ts`` using standard-library
``ctypes``. Win32 DLLs load lazily so non-Windows hosts never touch them.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import errno
import os
import sys
from typing import Any

__all__ = [
    "Win32FsError",
    "copy_file_dacl_win32",
    "read_file_dacl_win32",
    "replace_file_win32",
    "to_namespaced_path",
]

DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_INSUFFICIENT_BUFFER = 122


class Win32FsError(OSError):
    """Structured Win32 filesystem error carrying both POSIX errno and Win32 code."""

    def __init__(self, syscall: str, win32_code: int, path: str) -> None:
        posix_errno = _errno_from_win32(win32_code)
        code_name = errno.errorcode.get(posix_errno, "EIO")
        super().__init__(posix_errno, f"{syscall} {code_name} (Win32 {win32_code}): {path}", path)
        self.syscall = syscall
        self.win32_code = win32_code


def _errno_from_win32(win32_code: int) -> int:
    if win32_code in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
        return errno.ENOENT
    if win32_code == ERROR_ACCESS_DENIED:
        return errno.EACCES
    return errno.EIO


def to_namespaced_path(path: str) -> str:
    """Convert an absolute Windows path to its extended-length ``\\\\?\\`` form."""
    if sys.platform != "win32":
        return path
    resolved = os.path.abspath(path)
    if resolved.startswith("\\\\?\\"):
        return resolved
    if resolved.startswith("\\\\"):
        return "\\\\?\\UNC\\" + resolved[2:]
    return "\\\\?\\" + resolved


_BINDINGS: dict[str, Any] | None = None


def _win32() -> dict[str, Any]:
    global _BINDINGS
    if _BINDINGS is not None:
        return _BINDINGS
    if sys.platform != "win32":
        raise RuntimeError("win32_fs helpers are only available on Windows")

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    get_sec = advapi32.GetFileSecurityW
    get_sec.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_sec.restype = wintypes.BOOL

    set_sec = advapi32.SetFileSecurityW
    set_sec.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    set_sec.restype = wintypes.BOOL

    replace_file = kernel32.ReplaceFileW
    replace_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    replace_file.restype = wintypes.BOOL

    _BINDINGS = {
        "GetFileSecurityW": get_sec,
        "SetFileSecurityW": set_sec,
        "ReplaceFileW": replace_file,
    }
    return _BINDINGS


def read_file_dacl_win32(path: str) -> bytes:
    """Read an existing Windows file's self-relative DACL security descriptor."""
    api = _win32()
    native_path = to_namespaced_path(path)
    needed = wintypes.DWORD(0)
    api["GetFileSecurityW"](
        native_path,
        DACL_SECURITY_INFORMATION,
        None,
        0,
        ctypes.byref(needed),
    )
    if needed.value == 0:
        raise Win32FsError("GetFileSecurityW", ctypes.get_last_error(), path)

    buf = ctypes.create_string_buffer(needed.value)
    ok = api["GetFileSecurityW"](
        native_path,
        DACL_SECURITY_INFORMATION,
        buf,
        needed.value,
        ctypes.byref(needed),
    )
    if not ok:
        raise Win32FsError("GetFileSecurityW", ctypes.get_last_error(), path)
    return buf.raw[: needed.value]


def copy_file_dacl_win32(source: str, destination: str) -> None:
    """Copy ``source``'s DACL onto empty ``destination`` and protect it from inheritance."""
    descriptor = read_file_dacl_win32(source)
    api = _win32()
    buf = ctypes.create_string_buffer(descriptor, len(descriptor))
    info = DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
    ok = api["SetFileSecurityW"](to_namespaced_path(destination), info, buf)
    if not ok:
        raise Win32FsError("SetFileSecurityW", ctypes.get_last_error(), destination)


def replace_file_win32(replaced: str, replacement: str) -> None:
    """Atomically replace ``replaced`` with ``replacement`` preserving target ACL metadata."""
    api = _win32()
    ok = api["ReplaceFileW"](
        to_namespaced_path(replaced),
        to_namespaced_path(replacement),
        None,
        0,
        None,
        None,
    )
    if not ok:
        raise Win32FsError("ReplaceFileW", ctypes.get_last_error(), replaced)
