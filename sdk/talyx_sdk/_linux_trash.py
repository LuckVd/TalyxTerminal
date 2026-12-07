"""Recoverable moves to the freedesktop home Trash.

The freedesktop Trash specification (https://specifications.freedesktop.org/trash-spec/) is the only trash a Linux
desktop shows and restores from: a payload under ``$XDG_DATA_HOME/Trash/files`` and a ``.trashinfo`` record beside it
under ``Trash/info``. A path is only ever renamed, never copied or deleted, so a failure leaves it where it was.
"""
from __future__ import annotations

import ctypes
import errno
import os
import stat
from contextlib import ExitStack, suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_from_bytes
from uuid import uuid4

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_RENAME_NOREPLACE = 1


def _private_directory(stack: ExitStack, parent: int, name: str) -> int:
    """A Trash directory this user alone can read and write, opened without following a link."""
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OSError(f"Unsafe permissions on the Trash directory {name!r}.")
    return fd


def _rename_noreplace(source_fd: int, source: str, target_fd: int, target: str) -> None:
    """Rename within one directory tree, never replacing an existing Trash entry."""
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOTSUP, "An atomic, non-replacing Trash move is unavailable.") from exc
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(source_fd, os.fsencode(source), target_fd, os.fsencode(target), _RENAME_NOREPLACE):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), source)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _data_directory() -> Path:
    configured = Path(os.environ.get("XDG_DATA_HOME") or "")
    return (configured if configured.is_absolute() else Path.home() / ".local" / "share").resolve()


def _recorded_path(path: Path, trash: Path) -> str:
    # The home Trash records paths relative to $HOME; anything else is absolute. Both are URL-encoded.
    home = Path.home().resolve()
    shown = path.relative_to(home) if path.is_relative_to(home) else path
    return quote_from_bytes(os.fsencode(shown))


def _trash_info(path: Path, trash: Path) -> bytes:
    header = f"[Trash Info]\nPath={_recorded_path(path, trash)}\nDeletionDate={datetime.now():%Y-%m-%dT%H:%M:%S}\n"
    return header.encode("utf-8")


def recycle(path: Path, expected_identity: tuple[int, int] | None) -> None:
    """Move a file or directory to the home Trash, or raise with the path untouched."""
    # Canonical parent, so the recorded path is the real location; the payload itself is never dereferenced.
    parent = Path(os.path.realpath(path.parent))
    name = path.name
    if not name or name in {".", ".."}:
        raise OSError("A filesystem root cannot be moved to the Linux Trash.")
    path = parent / name

    data = _data_directory()
    trash = data / "Trash"
    if path.is_relative_to(trash) or trash.is_relative_to(path):
        raise OSError("The Linux Trash, or a directory containing it, cannot be recycled.")

    with ExitStack() as stack:
        parent_fd = os.open(parent, _DIRECTORY_FLAGS)
        stack.callback(os.close, parent_fd)
        # Hold the payload's inode open until the move is verified, so its identity cannot be reused meanwhile.
        source_fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent_fd)
        stack.callback(os.close, source_fd)
        source_info = os.fstat(source_fd)
        identity = _identity(source_info)
        if not (stat.S_ISDIR(source_info.st_mode) or stat.S_ISREG(source_info.st_mode)):
            raise OSError("Only a regular file or a directory can be recycled.")
        if expected_identity is not None and expected_identity != identity:
            raise OSError("The path was replaced before it could be recycled.")

        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        data_fd = os.open(data, _DIRECTORY_FLAGS)
        stack.callback(os.close, data_fd)
        trash_fd = _private_directory(stack, data_fd, "Trash")
        files_fd = _private_directory(stack, trash_fd, "files")
        info_fd = _private_directory(stack, trash_fd, "info")
        if os.fstat(files_fd).st_dev != source_info.st_dev:
            raise OSError(errno.EXDEV, "The path is on another filesystem than the Linux Trash; it was not recycled.", path)

        entry = uuid4().hex
        info_name = f"{entry}.trashinfo"
        metadata = os.open(info_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=info_fd)
        moved = False
        try:
            # Record how to restore the item before its payload leaves the original location.
            with os.fdopen(metadata, "w", encoding="utf-8") as output:
                output.write(_trash_info(path, trash).decode("utf-8"))
                output.flush()
                os.fsync(output.fileno())
            os.fsync(info_fd)
            if _identity(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) != identity:
                raise OSError("The path was replaced before it could be recycled.")
            _rename_noreplace(parent_fd, name, files_fd, entry)
            moved = True
            if _identity(os.stat(entry, dir_fd=files_fd, follow_symlinks=False)) != identity:
                # Another writer swapped the name in the final instant: put back what we moved, without
                # overwriting anything that appeared meanwhile.
                try:
                    _rename_noreplace(files_fd, entry, parent_fd, name)
                except OSError as exc:
                    raise OSError(f"The path changed during recycling; the moved item remains in {trash / 'files' / entry}.") from exc
                moved = False
                raise OSError("The path was replaced before it could be recycled.")
        finally:
            if not moved:
                with suppress(OSError):
                    os.unlink(info_name, dir_fd=info_fd)
