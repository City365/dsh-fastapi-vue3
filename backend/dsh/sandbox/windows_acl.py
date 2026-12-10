"""Windows ACL write-restriction sandbox backend (restricted primary token + DACL/Low label).

1:1 Python port of ``packages/sandbox/sandbox-windows-acl`` and the Windows rung
of ``packages/sandbox/sandbox-local``:

- ``read-only``: ``DISABLE_MAX_PRIVILEGE | WRITE_RESTRICTED`` token carrying
  ``[logonSid, Everyone]``, Low integrity level (``S-1-16-4096``), and
  ``Everyone`` merged into the token default DACL — zero directory write grants.
- ``workspace-write``: ``DISABLE_MAX_PRIVILEGE | WRITE_RESTRICTED`` token
  carrying ``[logonSid, Everyone, workspaceWriteSid, tempWriteSid]``, Low
  integrity, ``workspaceWriteSid`` in token default DACL, standing workspace
  ACE + Everyone ``FILE_DELETE_CHILD`` container deny + Low ``NO_WRITE_UP``
  label (with exact-ACE O(1) skip), plus a per-run private temp directory
  outside the workspace whose revocable ACE and directory are cleaned up on
  exit.
- Fail-closed: every Win32 API failure raises ``SandboxPreparationError`` or
  ``SandboxUnavailableError`` — children are NEVER silently downgraded to the
  unrestricted host token.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence, TypeVar

from dsh.contracts.errors import HarnessError

from .win32_process import (
    SpawnedWin32JobProcess,
    Win32ProcessError,
    spawn_piped_job_process,
)

__all__ = [
    "AclWriteGrant",
    "SandboxPreparationError",
    "SandboxUnavailableError",
    "WINDOWS_ACL_DENIAL_SIGNATURES",
    "WindowsAclSandboxRunner",
    "assert_private_temp_disjoint",
    "assert_temp_root_outside_workspace",
    "classify_windows_acl_denial",
    "create_windows_restricted_token",
    "is_temp_root_inside_workspace",
    "temp_write_sid",
    "workspace_write_sid",
]

T = TypeVar("T")

WINDOWS_ACL_DENIAL_SIGNATURES: tuple[str, ...] = (
    "access is denied",
    "access to the path",
    "permission denied",
    "operation not permitted",
)

# Verified x64 Win32 ACL/token constants (packages/sandbox/sandbox-windows-acl/src/win32-abi.ts).
PROCESS_QUERY_INFORMATION = 0x0400
TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TOKEN_ADJUST_DEFAULT = 0x0080
SE_GROUP_LOGON_ID = 0xC0000000
STANDARD_RIGHTS_WRITE = 0x00020000
FILE_GENERIC_WRITE = 0x00120116
DELETE = 0x00010000
FILE_DELETE_CHILD = 0x0040
GRANT_MASK = (FILE_GENERIC_WRITE | DELETE | FILE_DELETE_CHILD) & ~STANDARD_RIGHTS_WRITE
FILE_ALL_ACCESS = 0x1F01FF
DISABLE_MAX_PRIVILEGE = 0x1
WRITE_RESTRICTED = 0x8
WinWorldSid = 1
TokenGroups = 2
TokenDefaultDacl = 6
DACL_SECURITY_INFORMATION = 0x00000004
LABEL_SECURITY_INFORMATION = 0x00000010
SYSTEM_MANDATORY_LABEL_ACE_TYPE = 0x11
SYSTEM_MANDATORY_LABEL_NO_WRITE_UP = 0x00000001
TokenIntegrityLevel = 25
SE_GROUP_INTEGRITY = 0x00000020
WinLowLabelSid = 66
TOKEN_MANDATORY_LABEL_SIZE = 16
ACL_HEADER_SIZE = 8
MANDATORY_ACE_OVERHEAD = 8
ACL_REVISION = 2
LPTR = 0x0040
SE_FILE_OBJECT = 1
TRUSTEE_IS_UNKNOWN = 0
TRUSTEE_IS_SID = 0
NO_MULTIPLE_TRUSTEE = 0
GRANT_ACCESS = 1
DENY_ACCESS = 3
REVOKE_ACCESS = 4
SUB_CONTAINERS_AND_OBJECTS_INHERIT = 0x3
CONTAINER_INHERIT_ACE = 0x2
ERROR_SUCCESS = 0
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_ALWAYS = 4
LOCKFILE_EXCLUSIVE_LOCK = 0x2
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
SECURITY_MAX_SID_SIZE = 68
SID_AND_ATTRIBUTES_SIZE = 16
TOKEN_GROUPS_OFFSET = 8
EXPLICIT_ACCESS_W_SIZE = 48
INVALID_HANDLE_VALUE = (1 << 64) - 1 if ctypes.sizeof(ctypes.c_void_p) == 8 else (1 << 32) - 1


class SandboxUnavailableError(HarnessError):
    """Confinement runner or OS capability failed before executing the command."""

    def __init__(self, mode: str, detail: str, *, cause: Exception | None = None) -> None:
        super().__init__(
            f'sandbox unavailable under "{mode}" mode: {detail}',
            "SANDBOX_UNAVAILABLE",
            cause=cause,
        )


class SandboxPreparationError(HarnessError):
    """Sandbox preparation (grant/token/temp setup) failed; command did not run."""

    def __init__(self, message: str, *, cause: Exception | None = None) -> None:
        super().__init__(message, "SANDBOX_PREPARATION_FAILED", cause=cause)


def workspace_write_sid(workspace_root: str) -> str:
    """Derive deterministic per-workspace write capability SID (``S-1-4-x-y``)."""
    digest = hashlib.sha256(workspace_root.encode("utf-8")).digest()
    first = (struct.unpack_from("<I", digest, 0)[0] % ((1 << 30) - 1)) + 1
    second = (struct.unpack_from("<I", digest, 4)[0] % ((1 << 30) - 1)) + 1
    return f"S-1-4-{first}-{second}"


def temp_write_sid(temp_dir: str) -> str:
    """Derive per-directory private temp write capability SID (``S-1-4-x-y-1``)."""
    digest = hashlib.sha256(b"temp\0" + temp_dir.encode("utf-8")).digest()
    first = (struct.unpack_from("<I", digest, 0)[0] % ((1 << 30) - 1)) + 1
    second = (struct.unpack_from("<I", digest, 4)[0] % ((1 << 30) - 1)) + 1
    return f"S-1-4-{first}-{second}-1"


def _contains_directory(root: str, candidate: str) -> bool:
    real_root = os.path.realpath(root)
    real_cand = os.path.realpath(candidate)
    try:
        rel = os.path.relpath(real_cand, real_root)
    except ValueError:
        return False
    return rel == "." or (not os.path.isabs(rel) and rel != ".." and not rel.startswith(".." + os.sep))


def is_temp_root_inside_workspace(workspace_root: str, temp_root: str) -> bool:
    """Return ``True`` when ``temp_root`` lies inside ``workspace_root``."""
    return _contains_directory(workspace_root, temp_root)


def assert_temp_root_outside_workspace(workspace_root: str, temp_root: str) -> None:
    """Reject a temp parent inside the workspace."""
    if is_temp_root_inside_workspace(workspace_root, temp_root):
        raise SandboxPreparationError(
            f"Windows ACL temp root must be outside the workspace: workspace={workspace_root}; temp={temp_root}"
        )


def assert_private_temp_disjoint(writable_dirs: Sequence[str], temp_dir: str) -> None:
    """Reject overlap between a private temp directory and any writable directory."""
    for writable in writable_dirs:
        if _contains_directory(writable, temp_dir) or _contains_directory(temp_dir, writable):
            raise SandboxPreparationError(
                f"AclSandbox private temp directory must be disjoint from writable directories: "
                f"writable={writable}; temp={temp_dir}"
            )


def classify_windows_acl_denial(exit_code: int | None, stderr_text: str) -> bool:
    """Return ``True`` when a non-zero confined exit matches Windows ACL denial signatures."""
    if exit_code in (0, None):
        return False
    lowered = stderr_text.lower()
    return any(sig in lowered for sig in WINDOWS_ACL_DENIAL_SIGNATURES)


# ---------------------------------------------------------------------------
# Lazy Win32 ACL / Token ctypes bindings
# ---------------------------------------------------------------------------

_ACL_API: dict[str, Any] | None = None


def _acl_api() -> dict[str, Any]:
    global _ACL_API
    if _ACL_API is not None:
        return _ACL_API
    if sys.platform != "win32":
        raise RuntimeError("Windows ACL sandbox is only available on Windows")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    a32 = ctypes.WinDLL("advapi32", use_last_error=True)

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.c_void_p

    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL

    k32.LocalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.LocalAlloc.restype = ctypes.c_void_p

    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p

    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p

    k32.LockFileEx.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.LockFileEx.restype = wintypes.BOOL

    k32.UnlockFileEx.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.UnlockFileEx.restype = wintypes.BOOL

    a32.OpenProcessToken.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    a32.OpenProcessToken.restype = wintypes.BOOL

    a32.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    a32.GetTokenInformation.restype = wintypes.BOOL

    a32.SetTokenInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    a32.SetTokenInformation.restype = wintypes.BOOL

    a32.GetLengthSid.argtypes = [ctypes.c_void_p]
    a32.GetLengthSid.restype = wintypes.DWORD

    a32.CopySid.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    a32.CopySid.restype = wintypes.BOOL

    a32.IsValidSid.argtypes = [ctypes.c_void_p]
    a32.IsValidSid.restype = wintypes.BOOL

    a32.CreateWellKnownSid.argtypes = [
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    a32.CreateWellKnownSid.restype = wintypes.BOOL

    a32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    a32.ConvertStringSidToSidW.restype = wintypes.BOOL

    a32.CreateRestrictedToken.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    a32.CreateRestrictedToken.restype = wintypes.BOOL

    a32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    a32.GetNamedSecurityInfoW.restype = wintypes.DWORD

    a32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    a32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    a32.SetEntriesInAclW.argtypes = [
        wintypes.ULONG,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    a32.SetEntriesInAclW.restype = wintypes.DWORD

    a32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    a32.InitializeAcl.restype = wintypes.BOOL

    a32.AddMandatoryAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    a32.AddMandatoryAce.restype = wintypes.BOOL

    _ACL_API = {"k32": k32, "a32": a32}
    return _ACL_API


def _local_alloc(size: int, label: str) -> int:
    k32 = _acl_api()["k32"]
    ptr = k32.LocalAlloc(LPTR, size)
    if not ptr:
        raise Win32ProcessError("LocalAlloc", ctypes.get_last_error(), label)
    return int(ptr)


def _local_free_checked(ptr: int | None, label: str) -> None:
    if not ptr:
        return
    k32 = _acl_api()["k32"]
    if k32.LocalFree(ctypes.c_void_p(ptr)):
        raise Win32ProcessError("LocalFree", ctypes.get_last_error(), label)


def _local_free_best_effort(ptr: int | None) -> None:
    if not ptr:
        return
    try:
        _acl_api()["k32"].LocalFree(ctypes.c_void_p(ptr))
    except Exception:
        pass


def _make_well_known_sid(sid_type: int) -> int:
    a32 = _acl_api()["a32"]
    sid_ptr = _local_alloc(SECURITY_MAX_SID_SIZE, f"well-known SID {sid_type}")
    size = wintypes.DWORD(SECURITY_MAX_SID_SIZE)
    if not a32.CreateWellKnownSid(sid_type, None, ctypes.c_void_p(sid_ptr), ctypes.byref(size)):
        err = ctypes.get_last_error()
        _local_free_best_effort(sid_ptr)
        raise Win32ProcessError("CreateWellKnownSid", err, f"type {sid_type}")
    if not a32.IsValidSid(ctypes.c_void_p(sid_ptr)):
        err = ctypes.get_last_error()
        _local_free_best_effort(sid_ptr)
        raise Win32ProcessError("IsValidSid", err, f"type {sid_type}")
    return sid_ptr


def _convert_string_sid(sid_text: str) -> int:
    a32 = _acl_api()["a32"]
    slot = ctypes.c_void_p(0)
    if not a32.ConvertStringSidToSidW(sid_text, ctypes.byref(slot)) or not slot.value:
        raise Win32ProcessError("ConvertStringSidToSidW", ctypes.get_last_error(), sid_text)
    return int(slot.value)


def _build_explicit_access(
    sid_ptr: int,
    mode: int,
    permissions: int,
    inheritance: int = SUB_CONTAINERS_AND_OBJECTS_INHERIT,
) -> bytes:
    """Pack x64 EXPLICIT_ACCESS_W (48 bytes)."""
    entry = bytearray(EXPLICIT_ACCESS_W_SIZE)
    struct.pack_into("<I", entry, 0, permissions)
    struct.pack_into("<I", entry, 4, mode)
    struct.pack_into("<I", entry, 8, inheritance)
    struct.pack_into("<I", entry, 24, NO_MULTIPLE_TRUSTEE)
    struct.pack_into("<I", entry, 28, TRUSTEE_IS_SID)
    struct.pack_into("<I", entry, 32, TRUSTEE_IS_UNKNOWN)
    struct.pack_into("<Q", entry, 40, sid_ptr)
    return bytes(entry)


def _read_bytes(addr: int, count: int) -> bytes:
    return ctypes.string_at(addr, count)


def _same_sid_at(left_addr: int, right_addr: int) -> bool:
    left_hdr = _read_bytes(left_addr, 8)
    right_hdr = _read_bytes(right_addr, 8)
    if left_hdr != right_hdr:
        return False
    sub_count = left_hdr[1]
    if sub_count > 15:
        return False
    total = 8 + sub_count * 4
    return _read_bytes(left_addr, total) == _read_bytes(right_addr, total)


def _has_exact_entry(acl_ptr: int, ace_type: int, inheritance: int, mask: int, sid_ptr: int) -> bool:
    hdr = _read_bytes(acl_ptr, 8)
    acl_size, ace_count = struct.unpack_from("<HH", hdr, 2)
    if acl_size < 8 or acl_size > 1_048_576:
        return False
    offset = 8
    for _ in range(ace_count):
        ace_hdr = _read_bytes(acl_ptr + offset, 8)
        cur_type, cur_flags, ace_size, cur_mask = struct.unpack_from("<BBHI", ace_hdr, 0)
        if ace_size < 8 or offset + ace_size > acl_size:
            return False
        if cur_type == ace_type and cur_flags == inheritance and cur_mask == mask:
            if _same_sid_at(acl_ptr + offset + 8, sid_ptr):
                return True
        offset += ace_size
    return False


def _has_foreign_grant(acl_ptr: int, sid_ptr: int) -> bool:
    hdr = _read_bytes(acl_ptr, 8)
    acl_size, ace_count = struct.unpack_from("<HH", hdr, 2)
    if acl_size < 8 or acl_size > 1_048_576:
        return False
    offset = 8
    for _ in range(ace_count):
        ace_hdr = _read_bytes(acl_ptr + offset, 8)
        cur_type, _flags, ace_size, cur_mask = struct.unpack_from("<BBHI", ace_hdr, 0)
        if ace_size < 8 or offset + ace_size > acl_size:
            return False
        if cur_type == ACCESS_ALLOWED_ACE_TYPE and cur_mask == GRANT_MASK:
            if not _same_sid_at(acl_ptr + offset + 8, sid_ptr):
                return True
        offset += ace_size
    return False


def _lock_file_path(path: str) -> str:
    digest = hashlib.sha256(path.lower().encode("utf-8")).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), "dsh-acl-locks", f"{digest}.lock")


def _with_path_lock(path: str, action: Callable[[], T]) -> T:
    k32 = _acl_api()["k32"]
    lock_path = _lock_file_path(path)
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    handle = k32.CreateFileW(
        lock_path,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_ALWAYS,
        0,
        None,
    )
    if not handle or int(handle) == INVALID_HANDLE_VALUE:
        raise Win32ProcessError("CreateFileW", ctypes.get_last_error(), lock_path)
    overlapped = ctypes.create_string_buffer(32)
    if not k32.LockFileEx(ctypes.c_void_p(handle), LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, overlapped):
        err = ctypes.get_last_error()
        k32.CloseHandle(ctypes.c_void_p(handle))
        raise Win32ProcessError("LockFileEx", err, lock_path)
    try:
        result = action()
    except Exception:
        k32.UnlockFileEx(ctypes.c_void_p(handle), 0, 1, 0, overlapped)
        k32.CloseHandle(ctypes.c_void_p(handle))
        raise
    if not k32.UnlockFileEx(ctypes.c_void_p(handle), 0, 1, 0, overlapped):
        err = ctypes.get_last_error()
        k32.CloseHandle(ctypes.c_void_p(handle))
        raise Win32ProcessError("UnlockFileEx", err, lock_path)
    if not k32.CloseHandle(ctypes.c_void_p(handle)):
        raise Win32ProcessError("CloseHandle", ctypes.get_last_error(), lock_path)
    return result


def _read_current_security(path: str) -> tuple[int | None, int | None, int | None]:
    a32 = _acl_api()["a32"]
    owner = ctypes.c_void_p(0)
    group = ctypes.c_void_p(0)
    dacl = ctypes.c_void_p(0)
    sacl = ctypes.c_void_p(0)
    desc = ctypes.c_void_p(0)
    rc = a32.GetNamedSecurityInfoW(
        path,
        SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION | LABEL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        ctypes.byref(group),
        ctypes.byref(dacl),
        ctypes.byref(sacl),
        ctypes.byref(desc),
    )
    if rc != ERROR_SUCCESS:
        raise Win32ProcessError("GetNamedSecurityInfoW", int(rc), path)
    return (
        int(dacl.value) if dacl.value else None,
        int(sacl.value) if sacl.value else None,
        int(desc.value) if desc.value else None,
    )


def _build_low_label_acl(low_label_sid_ptr: int) -> int:
    a32 = _acl_api()["a32"]
    sid_len = a32.GetLengthSid(ctypes.c_void_p(low_label_sid_ptr))
    if sid_len == 0:
        raise Win32ProcessError("GetLengthSid", ctypes.get_last_error(), "Low mandatory label SID")
    acl_len = ACL_HEADER_SIZE + MANDATORY_ACE_OVERHEAD + int(sid_len)
    acl_ptr = _local_alloc(acl_len, "Low mandatory label ACL")
    if not a32.InitializeAcl(ctypes.c_void_p(acl_ptr), acl_len, ACL_REVISION):
        err = ctypes.get_last_error()
        _local_free_best_effort(acl_ptr)
        raise Win32ProcessError("InitializeAcl", err, "Low mandatory label ACL")
    if not a32.AddMandatoryAce(
        ctypes.c_void_p(acl_ptr),
        ACL_REVISION,
        SUB_CONTAINERS_AND_OBJECTS_INHERIT,
        SYSTEM_MANDATORY_LABEL_NO_WRITE_UP,
        ctypes.c_void_p(low_label_sid_ptr),
    ):
        err = ctypes.get_last_error()
        _local_free_best_effort(acl_ptr)
        raise Win32ProcessError("AddMandatoryAce", err, "Low mandatory label ACL")
    return acl_ptr


def _merge_and_apply(
    path: str,
    entries: bytes,
    old_acl: int | None,
    label_kind: str,
    label_acl: int | None,
    descriptor: int | None,
    label: str,
) -> None:
    a32 = _acl_api()["a32"]
    new_acl_slot = ctypes.c_void_p(0)
    entries_buf = ctypes.create_string_buffer(entries, len(entries))
    count = len(entries) // EXPLICIT_ACCESS_W_SIZE
    rc = a32.SetEntriesInAclW(
        count,
        entries_buf,
        ctypes.c_void_p(old_acl) if old_acl else None,
        ctypes.byref(new_acl_slot),
    )
    if rc != ERROR_SUCCESS or not new_acl_slot.value:
        _local_free_best_effort(descriptor)
        if label_kind == "apply":
            _local_free_best_effort(label_acl)
        raise Win32ProcessError("SetEntriesInAclW", int(rc), f"{label}({path})")
    new_acl = int(new_acl_slot.value)

    _local_free_best_effort(descriptor)
    sec_info = (
        DACL_SECURITY_INFORMATION
        if label_kind == "keep"
        else (DACL_SECURITY_INFORMATION | LABEL_SECURITY_INFORMATION)
    )
    path_buf = ctypes.create_unicode_buffer(path)
    apply_rc = a32.SetNamedSecurityInfoW(
        path_buf,
        SE_FILE_OBJECT,
        sec_info,
        None,
        None,
        ctypes.c_void_p(new_acl),
        ctypes.c_void_p(label_acl) if (label_kind == "apply" and label_acl) else None,
    )
    _local_free_best_effort(new_acl)
    if label_kind == "apply":
        _local_free_best_effort(label_acl)
    if apply_rc != ERROR_SUCCESS:
        raise Win32ProcessError("SetNamedSecurityInfoW", int(apply_rc), f"{label}({path})")


def grant_write(path: str, sid_ptr: int, low_label_sid_ptr: int, world_sid_ptr: int) -> None:
    """Grant write capability ACE, ambient-delete deny, and Low mandatory label on ``path``."""
    def _do() -> None:
        old_acl, label_acl, descriptor = _read_current_security(path)
        if (
            old_acl is not None
            and label_acl is not None
            and _has_exact_entry(old_acl, ACCESS_ALLOWED_ACE_TYPE, SUB_CONTAINERS_AND_OBJECTS_INHERIT, GRANT_MASK, sid_ptr)
            and _has_exact_entry(old_acl, ACCESS_DENIED_ACE_TYPE, CONTAINER_INHERIT_ACE, FILE_DELETE_CHILD, world_sid_ptr)
            and _has_exact_entry(
                label_acl,
                SYSTEM_MANDATORY_LABEL_ACE_TYPE,
                SUB_CONTAINERS_AND_OBJECTS_INHERIT,
                SYSTEM_MANDATORY_LABEL_NO_WRITE_UP,
                low_label_sid_ptr,
            )
        ):
            _local_free_checked(descriptor, f"grantWrite({path}) descriptor")
            return
        try:
            low_acl = _build_low_label_acl(low_label_sid_ptr)
        except Exception:
            _local_free_best_effort(descriptor)
            raise
        entries = (
            _build_explicit_access(world_sid_ptr, DENY_ACCESS, FILE_DELETE_CHILD, CONTAINER_INHERIT_ACE)
            + _build_explicit_access(sid_ptr, GRANT_ACCESS, GRANT_MASK)
        )
        _merge_and_apply(path, entries, old_acl, "apply", low_acl, descriptor, "grantWrite")

    _with_path_lock(path, _do)


def revoke_write(path: str, sid_ptr: int) -> bool:
    """Revoke every capability ACE for ``sid_ptr`` on ``path`` and clear Low label if unused."""
    def _do() -> bool:
        old_acl, _label_acl, descriptor = _read_current_security(path)
        if old_acl is None:
            _local_free_checked(descriptor, f"revokeWrite({path}) descriptor")
            return False
        entries = _build_explicit_access(sid_ptr, REVOKE_ACCESS, 0)
        label_kind = "keep" if _has_foreign_grant(old_acl, sid_ptr) else "clear"
        _merge_and_apply(path, entries, old_acl, label_kind, None, descriptor, "revokeWrite")
        return True

    return _with_path_lock(path, _do)


class AclWriteGrant:
    """Provider-lifetime write-SID grant materialization (standing workspace / revocable temp)."""

    def __init__(self, write_sid: str) -> None:
        self.write_sid = write_sid
        self._sid_ptr = _convert_string_sid(write_sid)
        try:
            self._low_label_sid_ptr = _make_well_known_sid(WinLowLabelSid)
            try:
                self._world_sid_ptr = _make_well_known_sid(WinWorldSid)
            except Exception:
                _local_free_best_effort(self._low_label_sid_ptr)
                raise
        except Exception:
            _local_free_best_effort(self._sid_ptr)
            raise
        self._standing_paths: list[str] = []
        self._revocable_paths: list[str] = []
        self._disposed = False

    def add(self, path: str, *, standing: bool = False) -> None:
        """Apply the write grant on ``path`` and record its revocation lifecycle."""
        (self._standing_paths if standing else self._revocable_paths).append(path)
        grant_write(path, self._sid_ptr, self._low_label_sid_ptr, self._world_sid_ptr)

    def dispose(self) -> None:
        """Revoke revocable grants (leaving standing workspace grants intact) and free SIDs."""
        if self._disposed:
            return
        self._disposed = True
        failures: list[Exception] = []
        for path in self._revocable_paths:
            try:
                revoke_write(path, self._sid_ptr)
            except Exception as error:
                failures.append(error)
        for label, ptr in (
            ("write SID", self._sid_ptr),
            ("Low label SID", self._low_label_sid_ptr),
            ("world SID", self._world_sid_ptr),
        ):
            try:
                _local_free_checked(ptr, label)
            except Exception as error:
                failures.append(error)
        if failures:
            raise SandboxPreparationError(
                f"AclWriteGrant dispose completed with {len(failures)} cleanup failure(s): {failures[0]}",
                cause=failures[0],
            )


# ---------------------------------------------------------------------------
# Restricted primary token creation (1:1 packages/sandbox/sandbox-windows-acl/src/token.ts)
# ---------------------------------------------------------------------------


def _open_current_process_token() -> int:
    api = _acl_api()
    k32, a32 = api["k32"], api["a32"]
    pid = os.getpid()
    proc_handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
    if not proc_handle:
        raise Win32ProcessError("OpenProcess", ctypes.get_last_error(), f"pid {pid}")
    token_slot = ctypes.c_void_p(0)
    ok = a32.OpenProcessToken(
        ctypes.c_void_p(proc_handle),
        TOKEN_QUERY | TOKEN_DUPLICATE | TOKEN_ADJUST_DEFAULT | TOKEN_ASSIGN_PRIMARY,
        ctypes.byref(token_slot),
    )
    err = ctypes.get_last_error()
    k32.CloseHandle(ctypes.c_void_p(proc_handle))
    if not ok or not token_slot.value:
        raise Win32ProcessError("OpenProcessToken", err, f"pid {pid}")
    return int(token_slot.value)


def _find_logon_sid(token: int) -> int:
    a32 = _acl_api()["a32"]
    needed = wintypes.DWORD(0)
    a32.GetTokenInformation(ctypes.c_void_p(token), TokenGroups, None, 0, ctypes.byref(needed))
    if needed.value < TOKEN_GROUPS_OFFSET:
        raise Win32ProcessError("GetTokenInformation", ctypes.get_last_error(), "TokenGroups size query")
    groups_buf = ctypes.create_string_buffer(needed.value)
    if not a32.GetTokenInformation(
        ctypes.c_void_p(token),
        TokenGroups,
        groups_buf,
        needed.value,
        ctypes.byref(needed),
    ):
        raise Win32ProcessError("GetTokenInformation", ctypes.get_last_error(), "TokenGroups")
    raw = groups_buf.raw[: needed.value]
    group_count = struct.unpack_from("<I", raw, 0)[0]
    for idx in range(group_count):
        base = TOKEN_GROUPS_OFFSET + idx * SID_AND_ATTRIBUTES_SIZE
        sid_ptr, attrs = struct.unpack_from("<QI", raw, base)
        if not sid_ptr or (attrs & SE_GROUP_LOGON_ID) != SE_GROUP_LOGON_ID:
            continue
        sid_len = a32.GetLengthSid(ctypes.c_void_p(sid_ptr))
        if sid_len == 0:
            raise Win32ProcessError("GetLengthSid", ctypes.get_last_error(), f"logon SID group {idx}")
        copy_ptr = _local_alloc(int(sid_len), f"logon SID copy {idx}")
        if not a32.CopySid(sid_len, ctypes.c_void_p(copy_ptr), ctypes.c_void_p(sid_ptr)):
            err = ctypes.get_last_error()
            _local_free_best_effort(copy_ptr)
            raise Win32ProcessError("CopySid", err, f"logon SID group {idx}")
        return copy_ptr
    raise SandboxPreparationError(f"CreateRestrictedToken prerequisite failed: no logon SID among {group_count} groups")


def _set_token_default_dacl_grant(token: int, sid_ptr: int) -> None:
    a32 = _acl_api()["a32"]
    needed = wintypes.DWORD(0)
    a32.GetTokenInformation(ctypes.c_void_p(token), TokenDefaultDacl, None, 0, ctypes.byref(needed))
    if needed.value == 0:
        raise Win32ProcessError("GetTokenInformation", ctypes.get_last_error(), "TokenDefaultDacl size query")
    buf = ctypes.create_string_buffer(needed.value)
    if not a32.GetTokenInformation(
        ctypes.c_void_p(token),
        TokenDefaultDacl,
        buf,
        needed.value,
        ctypes.byref(needed),
    ):
        raise Win32ProcessError("GetTokenInformation", ctypes.get_last_error(), "TokenDefaultDacl")
    current_dacl = struct.unpack_from("<Q", buf.raw, 0)[0]
    if not current_dacl:
        raise SandboxPreparationError("set_token_default_dacl_grant: token carries no default DACL")
    entry = _build_explicit_access(sid_ptr, GRANT_ACCESS, FILE_ALL_ACCESS)
    entry_buf = ctypes.create_string_buffer(entry, len(entry))
    new_dacl_slot = ctypes.c_void_p(0)
    rc = a32.SetEntriesInAclW(1, entry_buf, ctypes.c_void_p(current_dacl), ctypes.byref(new_dacl_slot))
    if rc != ERROR_SUCCESS or not new_dacl_slot.value:
        raise Win32ProcessError("SetEntriesInAclW", int(rc), "default DACL merge")
    new_dacl = int(new_dacl_slot.value)
    info = struct.pack("<Q", new_dacl)
    info_buf = ctypes.create_string_buffer(info, len(info))
    ok = a32.SetTokenInformation(ctypes.c_void_p(token), TokenDefaultDacl, info_buf, len(info))
    err = ctypes.get_last_error()
    _local_free_best_effort(new_dacl)
    if not ok:
        raise Win32ProcessError("SetTokenInformation", err, "TokenDefaultDacl")


def _restrict_token_integrity(token: int, low_label_sid_ptr: int) -> None:
    a32 = _acl_api()["a32"]
    sid_len = a32.GetLengthSid(ctypes.c_void_p(low_label_sid_ptr))
    if sid_len == 0:
        raise Win32ProcessError("GetLengthSid", ctypes.get_last_error(), "Low integrity label SID")
    info = bytearray(TOKEN_MANDATORY_LABEL_SIZE + int(sid_len))
    struct.pack_into("<Q", info, 0, low_label_sid_ptr)
    struct.pack_into("<I", info, 8, SE_GROUP_INTEGRITY)
    info_buf = (ctypes.c_char * len(info)).from_buffer(info)
    if not a32.SetTokenInformation(ctypes.c_void_p(token), TokenIntegrityLevel, ctypes.byref(info_buf), len(info)):
        raise Win32ProcessError("SetTokenInformation", ctypes.get_last_error(), "TokenIntegrityLevel (Low)")


def create_windows_restricted_token(
    mode: str,
    *,
    write_sids: Sequence[str] = (),
) -> int:
    """Create a ``WRITE_RESTRICTED`` Low-integrity primary token for ``mode``.

    Caller owns the returned token handle and must close it with ``CloseHandle``.
    """
    if mode not in ("read-only", "workspace-write"):
        raise SandboxPreparationError(f"unsupported restricted token mode: {mode}")
    if mode == "workspace-write" and not write_sids:
        raise SandboxPreparationError("workspace-write restricted token requires at least one write SID")

    api = _acl_api()
    k32, a32 = api["k32"], api["a32"]
    current_token = _open_current_process_token()
    allocations: list[int] = []
    restricted_token: int | None = None
    try:
        logon_sid = _find_logon_sid(current_token)
        allocations.append(logon_sid)
        world_sid = _make_well_known_sid(WinWorldSid)
        allocations.append(world_sid)
        low_label_sid = _make_well_known_sid(WinLowLabelSid)
        allocations.append(low_label_sid)

        write_sid_ptrs: list[int] = []
        if mode == "workspace-write":
            for sid_text in write_sids:
                ptr = _convert_string_sid(sid_text)
                allocations.append(ptr)
                write_sid_ptrs.append(ptr)

        sids = [logon_sid, world_sid] if mode == "read-only" else [logon_sid, world_sid, *write_sid_ptrs]
        raw_sids = bytearray(SID_AND_ATTRIBUTES_SIZE * len(sids))
        for idx, sid_ptr in enumerate(sids):
            struct.pack_into("<Q", raw_sids, idx * SID_AND_ATTRIBUTES_SIZE, sid_ptr)
        sids_buf = (ctypes.c_char * len(raw_sids)).from_buffer(raw_sids)

        token_slot = ctypes.c_void_p(0)
        if not a32.CreateRestrictedToken(
            ctypes.c_void_p(current_token),
            DISABLE_MAX_PRIVILEGE | WRITE_RESTRICTED,
            0,
            None,
            0,
            None,
            len(sids),
            ctypes.byref(sids_buf),
            ctypes.byref(token_slot),
        ) or not token_slot.value:
            raise Win32ProcessError("CreateRestrictedToken", ctypes.get_last_error(), f"mode {mode}")

        restricted_token = int(token_slot.value)
        _restrict_token_integrity(restricted_token, low_label_sid)
        default_dacl_sid = write_sid_ptrs[-1] if (mode == "workspace-write" and write_sid_ptrs) else world_sid
        _set_token_default_dacl_grant(restricted_token, default_dacl_sid)
        return restricted_token
    except Exception:
        if restricted_token is not None:
            k32.CloseHandle(ctypes.c_void_p(restricted_token))
        raise
    finally:
        k32.CloseHandle(ctypes.c_void_p(current_token))
        for ptr in allocations:
            _local_free_best_effort(ptr)


class WindowsAclSandboxRunner:
    """Coordinates standing workspace grants, private temp grants, and restricted Job spawns."""

    def __init__(self) -> None:
        self._workspace_grants: dict[str, AclWriteGrant] = {}

    def _ensure_workspace_grant(self, canonical_workspace: str) -> str:
        existing = self._workspace_grants.get(canonical_workspace)
        if existing is not None:
            return existing.write_sid
        sid = workspace_write_sid(canonical_workspace)
        grant = AclWriteGrant(sid)
        try:
            grant.add(canonical_workspace, standing=True)
        except Exception as error:
            try:
                grant.dispose()
            except Exception:
                pass
            raise SandboxPreparationError(
                f"sandbox-local: windows-acl workspace grant failed: {error}. The command did not run; "
                "check that the current user can change permissions on the workspace directory, "
                "or run with danger-full-access.",
                cause=error,
            ) from error
        self._workspace_grants[canonical_workspace] = grant
        return sid

    def spawn_confined(
        self,
        *,
        command: str,
        args: Sequence[str],
        cwd: str,
        workspace_root: str,
        mode: str,
        env: Mapping[str, str],
    ) -> tuple[SpawnedWin32JobProcess, Callable[[], None]]:
        """Prepare ACL grants + restricted token and spawn under a kill-on-close Job.

        Returns ``(process, cleanup)``. Caller MUST invoke ``cleanup()`` after
        the child settles to revoke private temp ACEs and remove the temp dir.
        """
        if sys.platform != "win32":
            raise SandboxUnavailableError(mode, "windows-acl runner requires Windows")

        k32 = _acl_api()["k32"]
        canonical_ws = os.path.realpath(workspace_root)
        if not os.path.isdir(canonical_ws):
            raise SandboxPreparationError(f"workspace root is not an existing directory: {canonical_ws}")

        child_env = dict(env)
        temp_grant: AclWriteGrant | None = None
        private_temp_dir: str | None = None
        token: int | None = None

        def _cleanup() -> None:
            nonlocal temp_grant, private_temp_dir
            if temp_grant is not None:
                g = temp_grant
                temp_grant = None
                try:
                    g.dispose()
                except Exception:
                    pass
            if private_temp_dir is not None:
                d = private_temp_dir
                private_temp_dir = None
                shutil.rmtree(d, ignore_errors=True)

        try:
            write_sids: list[str] = []
            if mode == "workspace-write":
                ws_sid = self._ensure_workspace_grant(canonical_ws)
                temp_parent = os.path.realpath(tempfile.gettempdir())
                assert_temp_root_outside_workspace(canonical_ws, temp_parent)
                private_temp_dir = tempfile.mkdtemp(prefix="dsh-", dir=temp_parent)
                assert_private_temp_disjoint([canonical_ws], private_temp_dir)
                t_sid = temp_write_sid(private_temp_dir)
                temp_grant = AclWriteGrant(t_sid)
                temp_grant.add(private_temp_dir, standing=False)
                write_sids = [ws_sid, t_sid]
                child_env["TMP"] = private_temp_dir
                child_env["TEMP"] = private_temp_dir

            token = create_windows_restricted_token(mode, write_sids=write_sids)
            proc = spawn_piped_job_process(
                command,
                args,
                cwd,
                env=child_env,
                token=token,
            )
            return proc, _cleanup
        except (SandboxPreparationError, SandboxUnavailableError):
            _cleanup()
            raise
        except Exception as error:
            _cleanup()
            raise SandboxUnavailableError(mode, str(error), cause=error) from error
        finally:
            if token is not None:
                k32.CloseHandle(ctypes.c_void_p(token))

    def dispose(self) -> None:
        """Free cached workspace grant SIDs (standing workspace ACEs remain as reuse cache)."""
        for grant in list(self._workspace_grants.values()):
            try:
                grant.dispose()
            except Exception:
                pass
        self._workspace_grants.clear()
