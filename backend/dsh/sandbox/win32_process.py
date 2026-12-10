"""Typed Win32 process creation, piped stdio draining, and kill-on-close Job ownership.

1:1 Python port of ``packages/subprocess/win32-process/src/{abi,ffi,process}.ts``
using standard-library ``ctypes``. On non-Windows hosts this module imports
cleanly without touching Win32 DLLs.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import re
import struct
import sys
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from dsh.contracts.errors import HarnessError

__all__ = [
    "SpawnedWin32JobProcess",
    "Win32ProcessError",
    "build_command_line",
    "close_handle_checked",
    "create_kill_on_close_job",
    "drain_pipe",
    "encode_windows_environment",
    "is_job_empty",
    "quote_arg",
    "spawn_piped_job_process",
    "terminate_job",
]

# Verified x64 Win32 ABI constants (packages/subprocess/win32-process/src/abi.ts).
STARTF_USESTDHANDLES = 0x00000100
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0
HANDLE_FLAG_INHERIT = 0x1
INFINITE = 0xFFFFFFFF
WAIT_TIMEOUT = 258
CREATE_SUSPENDED = 0x4
CREATE_UNICODE_ENVIRONMENT = 0x400
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectBasicAccountingInformation = 1
JobObjectExtendedLimitInformation = 9
JOBOBJECT_BASIC_ACCOUNTING_SIZE = 48
JOBOBJECT_BASIC_ACCOUNTING_ACTIVE_PROCESSES_OFFSET = 40
JOBOBJECT_EXTENDED_LIMIT_SIZE = 144
JOBOBJECT_EXTENDED_LIMIT_FLAGS_OFFSET = 16
STARTUPINFOW_SIZE = 104
PROCESS_INFORMATION_SIZE = 24
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000


class Win32ProcessError(HarnessError):
    """Structured Win32 process/Job failure carrying API name and exact Win32 error code."""

    def __init__(self, api: str, win32_code: int, detail: str = "") -> None:
        suffix = f" ({detail})" if detail else ""
        text = ctypes.FormatError(win32_code).strip() if sys.platform == "win32" else ""
        msg = f"{api} failed with Win32 error {win32_code}{': ' + text if text else ''}{suffix}"
        super().__init__(msg, "WIN32_PROCESS_ERROR", details={"api": api, "win32Code": win32_code})
        self.api = api
        self.win32_code = win32_code


_NEEDS_QUOTE_RE = re.compile(r'[\s"]')


def quote_arg(argument: str) -> str:
    """Quote one argument according to Win32 ``CommandLineToArgvW`` rules."""
    if argument == "":
        return '""'
    if not _NEEDS_QUOTE_RE.search(argument):
        return argument
    out = ['"']
    i = 0
    n = len(argument)
    while i < n:
        backslashes = 0
        while i < n and argument[i] == "\\":
            backslashes += 1
            i += 1
        if i == n:
            out.append("\\" * (backslashes * 2))
        elif argument[i] == '"':
            out.append("\\" * (backslashes * 2 + 1) + '"')
            i += 1
        else:
            out.append("\\" * backslashes + argument[i])
            i += 1
    out.append('"')
    return "".join(out)


def build_command_line(program: str, args: Sequence[str]) -> str:
    """Build the Win32 command line accepted by ``CreateProcessW`` / ``CreateProcessAsUserW``."""
    return " ".join(quote_arg(part) for part in (program, *args))


def encode_windows_environment(env: Mapping[str, str]) -> bytes:
    """Encode an environment mapping as a sorted UTF-16LE double-NUL block."""
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    joined = "\0".join(f"{k}={v}" for k, v in items)
    return (joined + "\0\0").encode("utf-16-le")


_KERNEL32: Any | None = None
_ADVAPI32: Any | None = None


def _win32_process_apis() -> tuple[Any, Any]:
    global _KERNEL32, _ADVAPI32
    if _KERNEL32 is not None and _ADVAPI32 is not None:
        return _KERNEL32, _ADVAPI32
    if sys.platform != "win32":
        raise RuntimeError("win32_process is only supported on Windows")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    a32 = ctypes.WinDLL("advapi32", use_last_error=True)

    k32.CreatePipe.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.CreatePipe.restype = wintypes.BOOL

    k32.SetHandleInformation.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    k32.SetHandleInformation.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL

    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = ctypes.c_void_p

    k32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL

    k32.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryInformationJobObject.restype = wintypes.BOOL

    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL

    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL

    k32.ResumeThread.argtypes = [ctypes.c_void_p]
    k32.ResumeThread.restype = wintypes.DWORD

    k32.TerminateProcess.argtypes = [ctypes.c_void_p, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL

    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD

    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL

    k32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = wintypes.BOOL

    k32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    k32.CreateProcessW.restype = wintypes.BOOL

    a32.CreateProcessAsUserW.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    a32.CreateProcessAsUserW.restype = wintypes.BOOL

    _KERNEL32, _ADVAPI32 = k32, a32
    return k32, a32


def close_handle_checked(handle: int | None, detail: str = "") -> None:
    """Close a caller-owned Win32 handle, raising on failure."""
    if not handle:
        return
    k32, _ = _win32_process_apis()
    if not k32.CloseHandle(ctypes.c_void_p(handle)):
        raise Win32ProcessError("CloseHandle", ctypes.get_last_error(), detail)


def _close_best_effort(handle: int | None) -> None:
    if not handle:
        return
    try:
        k32, _ = _win32_process_apis()
        k32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


def create_kill_on_close_job() -> int:
    """Create an unnamed Windows Job Object configured with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``."""
    k32, _ = _win32_process_apis()
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise Win32ProcessError("CreateJobObjectW", ctypes.get_last_error())
    info = bytearray(JOBOBJECT_EXTENDED_LIMIT_SIZE)
    struct.pack_into("<I", info, JOBOBJECT_EXTENDED_LIMIT_FLAGS_OFFSET, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
    buf = (ctypes.c_char * JOBOBJECT_EXTENDED_LIMIT_SIZE).from_buffer(info)
    if not k32.SetInformationJobObject(
        ctypes.c_void_p(job),
        JobObjectExtendedLimitInformation,
        ctypes.byref(buf),
        JOBOBJECT_EXTENDED_LIMIT_SIZE,
    ):
        err = ctypes.get_last_error()
        _close_best_effort(job)
        raise Win32ProcessError("SetInformationJobObject", err)
    return int(job)


def is_job_empty(job: int) -> bool:
    """Return ``True`` when a Windows Job Object has zero active processes."""
    k32, _ = _win32_process_apis()
    info = bytearray(JOBOBJECT_BASIC_ACCOUNTING_SIZE)
    buf = (ctypes.c_char * JOBOBJECT_BASIC_ACCOUNTING_SIZE).from_buffer(info)
    if not k32.QueryInformationJobObject(
        ctypes.c_void_p(job),
        JobObjectBasicAccountingInformation,
        ctypes.byref(buf),
        JOBOBJECT_BASIC_ACCOUNTING_SIZE,
        None,
    ):
        raise Win32ProcessError("QueryInformationJobObject", ctypes.get_last_error(), "active process count")
    active = struct.unpack_from("<I", info, JOBOBJECT_BASIC_ACCOUNTING_ACTIVE_PROCESSES_OFFSET)[0]
    return active == 0


def terminate_job(job: int, exit_code: int = 1) -> None:
    """Terminate every process assigned to ``job``."""
    k32, _ = _win32_process_apis()
    if not k32.TerminateJobObject(ctypes.c_void_p(job), exit_code):
        raise Win32ProcessError("TerminateJobObject", ctypes.get_last_error())


def drain_pipe(handle: int, max_chars: int = 30_000) -> str:
    """Read an anonymous Win32 pipe to EOF keeping the bounded tail, always closing ``handle``."""
    k32, _ = _win32_process_apis()
    chunks: list[bytes] = []
    total = 0
    buf = ctypes.create_string_buffer(65_536)
    read_count = wintypes.DWORD(0)
    try:
        while True:
            ok = k32.ReadFile(
                ctypes.c_void_p(handle),
                buf,
                len(buf),
                ctypes.byref(read_count),
                None,
            )
            if not ok:
                err = ctypes.get_last_error()
                if err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                    break
                raise Win32ProcessError("ReadFile", err)
            if read_count.value == 0:
                break
            chunk = buf.raw[: read_count.value]
            chunks.append(chunk)
            total += len(chunk)
            while total > max_chars * 4 and len(chunks) > 1:
                total -= len(chunks.pop(0))
        return b"".join(chunks).decode("utf-8", "replace")
    finally:
        _close_best_effort(handle)


def _create_pipe(owned: set[int]) -> tuple[int, int]:
    k32, _ = _win32_process_apis()
    r = ctypes.c_void_p(0)
    w = ctypes.c_void_p(0)
    if not k32.CreatePipe(ctypes.byref(r), ctypes.byref(w), None, 0):
        raise Win32ProcessError("CreatePipe", ctypes.get_last_error())
    if not r.value or not w.value:
        _close_best_effort(r.value)
        _close_best_effort(w.value)
        raise Win32ProcessError("CreatePipe", ctypes.get_last_error(), "null pipe handle")
    rh, wh = int(r.value), int(w.value)
    owned.add(rh)
    owned.add(wh)
    return rh, wh


def _encode_startupinfo(stdin_h: int, stdout_h: int, stderr_h: int) -> ctypes.Array[ctypes.c_char]:
    """Pack x64 STARTUPINFOW (104 bytes): cb@0, dwFlags@60, wShowWindow@64, hStdInput@80, hStdOutput@88, hStdError@96."""
    buf = bytearray(STARTUPINFOW_SIZE)
    struct.pack_into("<I", buf, 0, STARTUPINFOW_SIZE)
    struct.pack_into("<I", buf, 60, STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW)
    struct.pack_into("<H", buf, 64, SW_HIDE)
    struct.pack_into("<Q", buf, 80, stdin_h)
    struct.pack_into("<Q", buf, 88, stdout_h)
    struct.pack_into("<Q", buf, 96, stderr_h)
    return (ctypes.c_char * STARTUPINFOW_SIZE).from_buffer(buf)


def _decode_process_info(buf: bytes) -> tuple[int, int, int, int]:
    """Decode x64 PROCESS_INFORMATION (24 bytes): hProcess@0, hThread@8, dwProcessId@16, dwThreadId@20."""
    h_process, h_thread, pid, tid = struct.unpack_from("<QQII", buf, 0)
    return int(h_process), int(h_thread), int(pid), int(tid)


@dataclass
class SpawnedWin32JobProcess:
    """Running Windows child owned by a kill-on-close Job with piped stdout/stderr."""

    pid: int
    process_handle: int
    job_handle: int
    stdout_read: int
    stderr_read: int
    returncode: int | None = None
    _process_closed: bool = False
    _job_closed: bool = False

    def wait_exit(self, timeout_ms: int = INFINITE) -> int | None:
        """Wait for the direct child process to exit; closes ``process_handle`` once settled."""
        if self.returncode is not None:
            return self.returncode
        if self._process_closed:
            return self.returncode
        k32, _ = _win32_process_apis()
        res = k32.WaitForSingleObject(ctypes.c_void_p(self.process_handle), timeout_ms)
        if res == WAIT_TIMEOUT:
            return None
        if res == 0xFFFFFFFF:
            raise Win32ProcessError("WaitForSingleObject", ctypes.get_last_error(), f"pid {self.pid}")
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(ctypes.c_void_p(self.process_handle), ctypes.byref(code)):
            err = ctypes.get_last_error()
            self._close_process()
            raise Win32ProcessError("GetExitCodeProcess", err, f"pid {self.pid}")
        self.returncode = int(code.value)
        self._close_process()
        return self.returncode

    def terminate(self, exit_code: int = 1) -> None:
        """Atomically terminate the entire Job process tree and release the Job handle."""
        if not self._job_closed:
            try:
                terminate_job(self.job_handle, exit_code)
            except Win32ProcessError:
                pass
            self.close_job()
        if not self._process_closed:
            try:
                self.wait_exit(timeout_ms=5_000)
            except Exception:
                self._close_process()

    def _close_process(self) -> None:
        if not self._process_closed:
            self._process_closed = True
            _close_best_effort(self.process_handle)

    def close_job(self) -> None:
        """Close the Job handle (triggers kill-on-close for any lingering descendants)."""
        if not self._job_closed:
            self._job_closed = True
            _close_best_effort(self.job_handle)


def spawn_piped_job_process(
    command: str,
    args: Sequence[str],
    cwd: str,
    *,
    env: Mapping[str, str] | None = None,
    token: int | None = None,
) -> SpawnedWin32JobProcess:
    """Spawn a Windows process suspended, assign it to a kill-on-close Job, then resume it.

    When ``token`` is supplied, spawns via ``CreateProcessAsUserW`` under that
    restricted primary token; otherwise spawns via ``CreateProcessW`` under the
    current process token. Preserves console inheritance (no ``CREATE_NO_WINDOW``)
    so restricted-token DLL initialization succeeds reliably.
    """
    k32, a32 = _win32_process_apis()
    job = create_kill_on_close_job()
    owned: set[int] = set()
    try:
        stdin_r, stdin_w = _create_pipe(owned)
        stdout_r, stdout_w = _create_pipe(owned)
        stderr_r, stderr_w = _create_pipe(owned)

        for handle, label in (
            (stdin_r, "stdin read end"),
            (stdout_w, "stdout write end"),
            (stderr_w, "stderr write end"),
        ):
            if not k32.SetHandleInformation(ctypes.c_void_p(handle), HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT):
                raise Win32ProcessError("SetHandleInformation", ctypes.get_last_error(), label)

        startup_buf = _encode_startupinfo(stdin_r, stdout_w, stderr_w)
        proc_info_buf = ctypes.create_string_buffer(PROCESS_INFORMATION_SIZE)
        cmdline = build_command_line(command, args)
        cmdline_buf = ctypes.create_unicode_buffer(cmdline)

        creation_flags = CREATE_SUSPENDED
        env_buf: ctypes.Array[ctypes.c_char] | None = None
        env_ptr: ctypes.c_void_p | None = None
        if env is not None:
            raw_env = encode_windows_environment(env)
            env_buf = ctypes.create_string_buffer(raw_env, len(raw_env))
            env_ptr = ctypes.cast(env_buf, ctypes.c_void_p)
            creation_flags |= CREATE_UNICODE_ENVIRONMENT

        if token is not None:
            created = a32.CreateProcessAsUserW(
                ctypes.c_void_p(token),
                None,
                cmdline_buf,
                None,
                None,
                True,
                creation_flags,
                env_ptr,
                cwd,
                ctypes.byref(startup_buf),
                ctypes.byref(proc_info_buf),
            )
            create_api = "CreateProcessAsUserW"
        else:
            created = k32.CreateProcessW(
                None,
                cmdline_buf,
                None,
                None,
                True,
                creation_flags,
                env_ptr,
                cwd,
                ctypes.byref(startup_buf),
                ctypes.byref(proc_info_buf),
            )
            create_api = "CreateProcessW"

        if not created:
            raise Win32ProcessError(create_api, ctypes.get_last_error(), f"command: {command}, cwd: {cwd}")

        h_process, h_thread, pid, _tid = _decode_process_info(proc_info_buf.raw)
        if not h_process or not h_thread:
            if h_process:
                k32.TerminateProcess(ctypes.c_void_p(h_process), 1)
            _close_best_effort(h_thread)
            _close_best_effort(h_process)
            raise Win32ProcessError(create_api, 0, f"returned null process/thread handles (pid {pid})")

        if not k32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(h_process)):
            err = ctypes.get_last_error()
            k32.TerminateProcess(ctypes.c_void_p(h_process), 1)
            _close_best_effort(h_thread)
            _close_best_effort(h_process)
            raise Win32ProcessError("AssignProcessToJobObject", err, f"pid {pid}")

        if k32.ResumeThread(ctypes.c_void_p(h_thread)) == 0xFFFFFFFF:
            err = ctypes.get_last_error()
            k32.TerminateProcess(ctypes.c_void_p(h_process), 1)
            _close_best_effort(h_thread)
            _close_best_effort(h_process)
            raise Win32ProcessError("ResumeThread", err, f"pid {pid}")

        _close_best_effort(h_thread)
        for handle in (stdin_r, stdin_w, stdout_w, stderr_w):
            if handle in owned:
                owned.remove(handle)
                _close_best_effort(handle)
        owned.discard(stdout_r)
        owned.discard(stderr_r)

        return SpawnedWin32JobProcess(
            pid=pid,
            process_handle=h_process,
            job_handle=job,
            stdout_read=stdout_r,
            stderr_read=stderr_r,
        )
    except Exception:
        for handle in list(owned):
            _close_best_effort(handle)
        owned.clear()
        _close_best_effort(job)
        raise
