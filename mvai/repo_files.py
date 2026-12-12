"""Read a Git-relative file or its leaf link text without following reparse points or links."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path, PureWindowsPath
import stat
from typing import BinaryIO, Iterator


@contextmanager
def _windows_handle(path: Path, *, directory: bool) -> Iterator[tuple[int, int, int]]:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    # OPEN_REPARSE_POINT opens the entry itself. Sharing read access only keeps
    # the component from being renamed, deleted or retargeted while in use.
    flags = 0x00200000 | 0x02000000  # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
    access = 0x80 if directory else 0x80000000  # READ_ATTRIBUTES / GENERIC_READ
    handle = create(str(path), access, 1, None, 3, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    try:
        # FileAttributeTagInfo describes this open handle, including on a
        # junction or symlink opened with OPEN_REPARSE_POINT.
        query = kernel.GetFileInformationByHandleEx
        query.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        query.restype = wintypes.BOOL
        info = (wintypes.DWORD * 2)()
        if not query(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        yield fd, info[0], info[1]
    finally:
        os.close(fd)


@contextmanager
def _open_windows_entry(root: Path, parts: list[str], allow_link: bool) -> Iterator[BinaryIO | str]:
    with ExitStack() as pins:
        parent = root
        for part in ["", *parts[:-1]]:
            parent = parent / part
            _, attrs, _ = pins.enter_context(_windows_handle(parent, directory=True))
            if not attrs & stat.FILE_ATTRIBUTE_DIRECTORY or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("invalid repository directory")
        target = parent / parts[-1]
        fd, attrs, tag = pins.enter_context(_windows_handle(target, directory=False))
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            if allow_link and tag == stat.IO_REPARSE_TAG_SYMLINK:
                yield os.readlink(target)
                return
            raise OSError("unsupported repository reparse point")
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("expected a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream


@contextmanager
def open_repo_entry(root: Path, relative: str, *, allow_link: bool = False) -> Iterator[BinaryIO | str]:
    # Git emits slash-separated names. Never rewrite a raw Git name to refer to
    # a different file (including backslash-separated traversal or a drive).
    parts = relative.split("/")
    if "\\" in relative or "\x00" in relative or any(p in ("", ".", "..") or ":" in p for p in parts):
        raise OSError("invalid repository-relative path")
    if os.name == "nt":
        if hasattr(os.path, "isreserved"):
            reserved = any(os.path.isreserved(p) for p in parts)
        else:
            reserved = any(p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved() for p in parts)
        if reserved:
            raise OSError("invalid Windows path component")
        with _open_windows_entry(root, parts, allow_link) as entry:
            yield entry
        return

    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as pins:
        parent = os.open(root, dir_flags)
        pins.callback(os.close, parent)
        for part in parts[:-1]:
            parent = os.open(part, dir_flags, dir_fd=parent)
            pins.callback(os.close, parent)
        leaf = parts[-1]
        if allow_link and stat.S_ISLNK(os.stat(leaf, dir_fd=parent, follow_symlinks=False).st_mode):
            yield os.readlink(leaf, dir_fd=parent)
            return
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        pins.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("expected a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
