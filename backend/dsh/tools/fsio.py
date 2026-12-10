"""Atomic staged local-file write with fsync, pre-publish abort check, and Windows replace.

1:1 Python port of ``atomicWrite()`` in ``packages/fs/fs-local/src/fsio.ts``:

1. Check cancellation before touching the filesystem and after ``mkdir``.
2. Create an owner-only staging directory (``0o700``) alongside the destination
   and an exclusively created temp file (``0o600``).
3. On Windows overwrites, copy the existing file's protected DACL onto the
   empty temp file before writing content.
4. Write UTF-8 bytes, ``os.fsync()``, restore POSIX mode if present, and close.
5. Re-check cancellation right before publication so an aborted write never
   modifies the destination and removes its staging directory.
6. Publish via ``ReplaceFileW`` (Windows existing target, falling back to
   ``os.replace`` on ``ENOENT``) or ``os.replace`` (new file / POSIX).
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import stat as stat_mod
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .errors import FsError
from .win32_fs import copy_file_dacl_win32, replace_file_win32

__all__ = ["AtomicWriteInternals", "atomic_write_text"]

_WRITE_CHUNK_BYTES = 262_144


@dataclass
class AtomicWriteInternals:
    """Optional fault-injection and inspection hooks mirroring ``FsIoInternals``."""

    platform: str | None = None
    copy_file_dacl: Callable[[str, str], None] | None = None
    replace_file: Callable[[str, str], None] | None = None
    inspect_temp: Callable[[Path, Path], None] | None = None
    write_chunk: Callable[[int, bytes], int] | None = None
    fsync: Callable[[int], None] | None = None


def _throw_if_aborted(signal: asyncio.Event | None) -> None:
    if signal is not None and signal.is_set():
        raise FsError("write aborted", "FS_ABORTED")


def _write_io_error(display: str, error: Exception) -> FsError:
    if isinstance(error, FsError):
        return error
    err_no = getattr(error, "errno", None)
    if err_no in (errno.EACCES, errno.EPERM):
        return FsError(f'cannot write "{display}": {error}', "FS_PERMISSION_DENIED", cause=error)
    return FsError(f'cannot write "{display}": {error}', "FS_IO_ERROR", cause=error)


def _remove_staging_best_effort(staging_dir: Path) -> None:
    try:
        shutil.rmtree(staging_dir, ignore_errors=True)
    except OSError:
        pass


def atomic_write_text(
    path: Path,
    content: str,
    *,
    display_path: str | None = None,
    signal: asyncio.Event | None = None,
    existing_destination: bool | None = None,
    mode: int | None = None,
    internals: AtomicWriteInternals | None = None,
) -> None:
    """Atomically stage, fsync, abort-check, and publish UTF-8 text to ``path``.

    :param path: resolved destination file path.
    :param content: exact UTF-8 text to write (line endings preserved as given).
    :param display_path: path used in error diagnostics.
    :param signal: optional cancellation event checked before and right before publish.
    :param existing_destination: whether destination already exists; auto-detected when ``None``.
    :param mode: optional POSIX file mode to preserve on the staged file.
    :param internals: optional test hooks for fault injection and inspection.
    :raises FsError: ``FS_ABORTED``, ``FS_PERMISSION_DENIED``, or ``FS_IO_ERROR``.
    """
    shown = display_path or str(path)
    hooks = internals or AtomicWriteInternals()
    platform = hooks.platform or sys.platform
    copy_dacl = hooks.copy_file_dacl or copy_file_dacl_win32
    replace_file = hooks.replace_file or replace_file_win32
    write_fn = hooks.write_chunk or os.write
    fsync_fn = hooks.fsync or os.fsync

    if existing_destination is None:
        existing_destination = path.exists()
    if mode is None and existing_destination and platform != "win32":
        try:
            mode = stat_mod.S_IMODE(path.stat().st_mode)
        except OSError:
            mode = None

    _throw_if_aborted(signal)
    directory = path.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise _write_io_error(shown, error) from error

    _throw_if_aborted(signal)
    staging_dir = directory / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmpdir"
    temp_path = staging_dir / f"{path.name}.tmp"

    fd: int | None = None
    staging_created = False
    try:
        os.mkdir(staging_dir, 0o700)
        staging_created = True
        if platform != "win32":
            os.chmod(staging_dir, 0o700)

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(temp_path), flags, 0o600)
        if platform != "win32":
            os.chmod(temp_path, 0o600)

        if platform == "win32" and existing_destination:
            copy_dacl(str(path), str(temp_path))

        raw = content.encode("utf-8")
        offset = 0
        while offset < len(raw):
            _throw_if_aborted(signal)
            chunk = raw[offset : offset + _WRITE_CHUNK_BYTES]
            written = write_fn(fd, chunk)
            if written <= 0:
                raise OSError(errno.EIO, "short write")
            offset += written

        fsync_fn(fd)
        if hooks.inspect_temp is not None:
            hooks.inspect_temp(staging_dir, temp_path)
        if mode is not None and platform != "win32":
            os.chmod(temp_path, mode)
        os.close(fd)
        fd = None

        # Final cancellation check immediately before atomic publication.
        _throw_if_aborted(signal)

        if platform == "win32" and existing_destination:
            try:
                replace_file(str(path), str(temp_path))
            except OSError as error:
                if error.errno != errno.ENOENT:
                    raise
                os.replace(temp_path, path)
        else:
            os.replace(temp_path, path)

        # Target is committed; staging cleanup failure must not turn a commit into an error.
        _remove_staging_best_effort(staging_dir)
    except Exception as error:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging_created:
            _remove_staging_best_effort(staging_dir)
        raise _write_io_error(shown, error) from error
