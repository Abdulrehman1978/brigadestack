"""Descriptor-relative private storage for the master roster client."""

from __future__ import annotations

import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from . import dirfd, fleet_client


def _verify_file(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("master roster cache requires a single-link regular file")
    if os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise OSError("master roster cache file is not private")
    # Windows file opens verify the owner and protected DACL on the held handle.


def _open_file(parent: int, name: str, flags: int) -> int:
    if dirfd.nt_available():
        from .work_cmd import nt_private

        fd = nt_private.open_file(parent, name, flags)
    else:
        with suppress(FileNotFoundError):
            _verify_file(dirfd.stat_child(parent, name))
        fd = dirfd.open_child_file(parent, name, dirfd.file_flags(flags | os.O_NONBLOCK))
    try:
        info = os.fstat(fd)
        _verify_file(info)
        if not os.path.samestat(info, dirfd.stat_child(parent, name)):
            raise OSError("master roster cache entry changed during open")
    except OSError:
        os.close(fd)
        raise
    return fd


def _open_posix_directory(path: Path) -> int:
    # Walk from the anchor without following links or trusting replaceable
    # ancestors. A sticky directory owned by root or us may contain our tree.
    uid = os.geteuid()
    fd = dirfd.open_directory_nofollow(Path(path.anchor))
    try:
        for part in path.parts[1:]:
            info = os.fstat(fd)
            if info.st_uid not in {0, uid} or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
                raise OSError("unsafe master roster cache ancestor")
            try:
                child = dirfd.open_child_directory(fd, part)
            except FileNotFoundError:
                with suppress(FileExistsError):
                    dirfd.mkdir_child(fd, part)
                child = dirfd.open_child_directory(fd, part)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError("master roster cache directory is not private")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_directory(path: Path) -> int:
    if not path.is_absolute() or path == path.parent:
        raise OSError("master roster cache directory must be absolute and have a parent")
    if dirfd.posix_available():
        return _open_posix_directory(path)
    if dirfd.nt_available():
        from .work_cmd import nt_private

        parent = dirfd.open_directory_chain(path.parent, create=True)
        try:
            try:
                return nt_private.open_child_directory(parent, path.name, create=True)
            except FileExistsError:
                return nt_private.open_child_directory(parent, path.name)
        finally:
            os.close(parent)
    raise OSError("private cache is unavailable")


@contextmanager
def locked(path: Path, name: str) -> Iterator[int]:
    """Serialize fetch, replacement and refusal for this Hub and node."""
    parent = _open_directory(path)
    try:
        lock = name + ".lock"
        if dirfd.nt_available():
            from .work_cmd import nt_private

            fd = nt_private.open_lock_file(parent, lock)
        else:
            fd = _open_file(parent, lock, os.O_RDWR | os.O_CREAT)
        try:
            _verify_file(os.fstat(fd))
            if fleet_client.fcntl is not None:
                fleet_client.fcntl.flock(fd, fleet_client.fcntl.LOCK_EX | fleet_client.fcntl.LOCK_NB)
            elif fleet_client.msvcrt is not None:
                try:
                    fleet_client.msvcrt.locking(fd, fleet_client.msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise BlockingIOError("master roster cache is busy") from exc
            else:
                raise OSError("private cache locking is unavailable")
            yield parent
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def read(parent: int, name: str, *, limit: int) -> bytes:
    fd = _open_file(parent, name, os.O_RDONLY)
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("master roster cache exceeds its size limit")
        info = os.fstat(fd)
        _verify_file(info)
        if not os.path.samestat(info, dirfd.stat_child(parent, name)):
            raise OSError("master roster cache changed during read")
        return data


def replace(parent: int, name: str, data: bytes) -> None:
    # A corrupt regular file is replaceable. Unsafe entries require removal
    # by the owner before writing a new record.
    with suppress(FileNotFoundError):
        os.close(_open_file(parent, name, os.O_RDONLY))
    stage = name + "." + secrets.token_hex(12) + ".tmp"
    fd = _open_file(parent, stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        dirfd.replace_children(parent, stage, name)
        dirfd.fsync_directory(parent)
    finally:
        with suppress(FileNotFoundError):
            dirfd.unlink_child(parent, stage)


def invalidate(parent: int, name: str) -> None:
    with suppress(FileNotFoundError):
        dirfd.unlink_child(parent, name)
        dirfd.fsync_directory(parent)
