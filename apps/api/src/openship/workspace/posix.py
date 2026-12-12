"""Zero-dependency POSIX descriptor-relative filesystem primitives."""

from __future__ import annotations

import errno
import os
import stat
import uuid
from collections.abc import Iterable
from pathlib import Path

_DIRECTORY_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_FILE_FLAGS = (
    os.O_RDONLY
    | _NOFOLLOW
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_TMP_PREFIX = ".openship-tmp-"
_LOCK_NAME = ".workspace-lock"
_STORAGE_ID_FILE = ".storage-id"


def is_reserved_name(name: str) -> bool:
    """True for store-owned entry names: atomic-write temps and the lock file.

    Reserved names are skipped by quota walks, listings, glob, and grep, and
    are rejected as writable paths, so they never distort accounting or get
    clobbered by a writer that cannot see them.
    """
    return name.startswith(_TMP_PREFIX) or name == _LOCK_NAME


class PosixStorageError(RuntimeError):
    """Raised when a POSIX descriptor-relative operation fails safety or I/O checks."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def map_open_error(exc: OSError, message: str) -> PosixStorageError:
    """Map an OSError into a canonical PosixStorageError code."""
    if exc.errno == errno.ELOOP:
        return PosixStorageError("symlink_not_allowed", message)
    if exc.errno == errno.ENOTDIR:
        return PosixStorageError("not_a_directory", message)
    if exc.errno == errno.EISDIR:
        return PosixStorageError("is_a_directory", message)
    if exc.errno == errno.ENOENT:
        return PosixStorageError("path_not_found", message)
    if exc.errno == errno.EEXIST:
        return PosixStorageError("already_exists", message)
    if exc.errno == errno.ENOTEMPTY:
        return PosixStorageError("directory_not_empty", message)
    return PosixStorageError("io_error", f"{message}: {exc}")


def map_dir_open_error(
    exc: OSError, name: str, parent_fd: int, message: str
) -> PosixStorageError:
    """Map directory open errors, detecting symlink components on ENOTDIR."""
    if exc.errno == errno.ENOTDIR:
        try:
            st = os.lstat(name, dir_fd=parent_fd)
            if stat.S_ISLNK(st.st_mode):
                return PosixStorageError("symlink_not_allowed", message)
        except OSError:
            pass
    return map_open_error(exc, message)


def safe_rel_parts(
    path: str, *, allow_root: bool = False, max_bytes: int = 1024
) -> tuple[str, ...]:
    """Validate a relative POSIX path and return its clean path segments."""
    if not isinstance(path, str) or not path:
        raise PosixStorageError("invalid_path", "path must be a non-empty string")
    try:
        encoded_len = len(path.encode("utf-8", "strict"))
    except UnicodeEncodeError as exc:
        raise PosixStorageError("invalid_path", "path is not valid UTF-8") from exc
    if (
        encoded_len > max_bytes
        or path.startswith("/")
        or "\\" in path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
    ):
        raise PosixStorageError("invalid_path", "path contains invalid characters")
    if path == ".":
        if allow_root:
            return ()
        raise PosixStorageError("invalid_path", "path cannot be '.'")
    parts = tuple(path.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        raise PosixStorageError("invalid_path", "path contains invalid segments")
    return parts


def write_all(fd: int, data: bytes) -> None:
    """Write all bytes in `data` to `fd`, retrying partial writes."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise PosixStorageError("io_error", "incomplete file write")
        view = view[written:]


def open_root_fd(root: Path | str, *, label: str = "storage root") -> int:
    """Open an existing non-symlink directory root safely via O_NOFOLLOW + fstat."""
    if os.name != "posix":
        raise PosixStorageError("unavailable", f"{label} requires a POSIX filesystem")
    root_path = Path(root)
    try:
        before = os.lstat(root_path)
    except OSError as exc:
        raise PosixStorageError("unavailable", f"{label} is unavailable") from exc
    if stat.S_ISLNK(before.st_mode):
        raise PosixStorageError(
            "symlink_not_allowed", f"{label} must not be a symlink"
        )
    if not stat.S_ISDIR(before.st_mode):
        raise PosixStorageError("unavailable", f"{label} is not a directory")
    try:
        fd = os.open(root_path, _DIRECTORY_FLAGS | _NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PosixStorageError(
                "symlink_not_allowed", f"{label} must not be a symlink"
            ) from exc
        raise PosixStorageError("unavailable", f"{label} is unavailable") from exc
    try:
        after = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise PosixStorageError("unavailable", f"{label} fstat failed") from exc
    if not stat.S_ISDIR(after.st_mode) or (before.st_dev, before.st_ino) != (
        after.st_dev,
        after.st_ino,
    ):
        os.close(fd)
        raise PosixStorageError("unavailable", f"{label} changed during open")
    return fd


def open_dir_rel(
    base_fd: int,
    parts: Iterable[str],
    *,
    create: bool = False,
    mode: int = 0o700,
    missing_ok: bool = False,
    fsync_created: bool = False,
) -> int | None:
    """Walk `parts` relative to `base_fd` without following symlinks."""
    cur_fd = os.dup(base_fd)
    try:
        for part in parts:
            if part in ("", ".", "..") or "/" in part or "\\" in part:
                raise PosixStorageError("invalid_path", f"invalid directory segment: {part}")
            created_step = False
            if create:
                try:
                    os.mkdir(part, mode, dir_fd=cur_fd)
                    created_step = True
                    if fsync_created:
                        os.fsync(cur_fd)
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise map_open_error(exc, f"failed to create directory {part}") from exc
            try:
                next_fd = os.open(part, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=cur_fd)
            except OSError as exc:
                if missing_ok and not create and exc.errno == errno.ENOENT:
                    os.close(cur_fd)
                    cur_fd = -1
                    return None
                raise map_dir_open_error(
                    exc, part, cur_fd, f"failed to open directory {part}"
                ) from exc
            try:
                st = os.fstat(next_fd)
                if not stat.S_ISDIR(st.st_mode):
                    raise PosixStorageError(
                        "not_a_directory", f"path component is not a directory: {part}"
                    )
                if created_step:
                    os.fchmod(next_fd, mode)
            except BaseException:
                os.close(next_fd)
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        if cur_fd >= 0:
            os.close(cur_fd)
        raise


def open_regular_file(
    parent_fd: int, leaf: str
) -> tuple[int, os.stat_result]:
    """Open `leaf` under `parent_fd`, verifying non-symlink, regular, and nlink == 1."""
    try:
        before = os.lstat(leaf, dir_fd=parent_fd)
    except OSError as exc:
        raise map_open_error(exc, f"path not found: {leaf}") from exc

    if stat.S_ISLNK(before.st_mode):
        raise PosixStorageError("symlink_not_allowed", f"symlink not allowed: {leaf}")
    if stat.S_ISDIR(before.st_mode):
        raise PosixStorageError("is_a_directory", f"path is a directory: {leaf}")
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise PosixStorageError(
            "not_regular_file", f"entry is not an unlinked regular file: {leaf}"
        )

    try:
        fd = os.open(leaf, _FILE_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        raise map_open_error(exc, f"failed to open file: {leaf}") from exc

    try:
        after = os.fstat(fd)
        if stat.S_ISDIR(after.st_mode):
            raise PosixStorageError("is_a_directory", f"path is a directory: {leaf}")
        if (
            not stat.S_ISREG(after.st_mode)
            or after.st_nlink != 1
            or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        ):
            raise PosixStorageError(
                "not_regular_file",
                f"file changed or is not a safe regular file: {leaf}",
            )
        return fd, after
    except BaseException:
        os.close(fd)
        raise


def publish_temp(parent_fd: int, tmp_name: str, leaf: str, *, overwrite: bool = True) -> None:
    """Move the exclusive temp file onto `leaf`; refuse a leaf that exists at publish.

    ``os.replace`` clobbers a leaf a competing process created after the caller's
    existence check, so the no-clobber contract publishes with ``link``, which
    fails atomically with EEXIST on exactly that race. The caller keeps owning
    the temp file's cleanup.
    """
    if overwrite:
        os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        return
    os.link(
        tmp_name,
        leaf,
        src_dir_fd=parent_fd,
        dst_dir_fd=parent_fd,
        follow_symlinks=False,
    )
    os.unlink(tmp_name, dir_fd=parent_fd)


def atomic_write_bytes(
    parent_fd: int,
    leaf: str,
    data: bytes,
    *,
    mode: int = 0o600,
    fsync_parent: bool = False,
    overwrite: bool = True,
) -> None:
    """Atomically write `data` to `leaf` under `parent_fd` via exclusive temp + os.replace."""
    tmp_name = f"{_TMP_PREFIX}{os.getpid()}-{uuid.uuid4().hex}"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | _NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
    )
    tmp_fd = -1
    created = False
    try:
        tmp_fd = os.open(tmp_name, flags, mode, dir_fd=parent_fd)
        created = True
        write_all(tmp_fd, data)
        os.fsync(tmp_fd)
        info = os.fstat(tmp_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PosixStorageError(
                "not_regular_file", f"temporary file is not safe: {leaf}"
            )
        os.close(tmp_fd)
        tmp_fd = -1
        publish_temp(parent_fd, tmp_name, leaf, overwrite=overwrite)
        created = False
        if fsync_parent:
            os.fsync(parent_fd)
    except PosixStorageError:
        raise
    except OSError as exc:
        raise map_open_error(exc, f"failed to write {leaf}") from exc
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if created:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass


def read_storage_id(anchor_fd: int, *, filename: str = _STORAGE_ID_FILE) -> uuid.UUID:
    """Read and validate the UUID identity marker inside `anchor_fd`."""
    try:
        fd = os.open(filename, _FILE_FLAGS, dir_fd=anchor_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PosixStorageError(
                "symlink_not_allowed", f"{filename} must not be a symlink"
            ) from exc
        if exc.errno == errno.ENOENT:
            raise PosixStorageError(
                "path_not_found", f"storage identity marker {filename} is unavailable"
            ) from exc
        raise PosixStorageError(
            "unavailable", f"storage identity marker {filename} is unavailable"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 64:
            raise PosixStorageError(
                "invalid_storage_id", "storage identity marker is invalid"
            )
        data = os.read(fd, 65)
        if len(data) > 64:
            raise PosixStorageError(
                "invalid_storage_id", "storage identity marker is invalid"
            )
        try:
            return uuid.UUID(data.decode("ascii").strip())
        except (UnicodeDecodeError, ValueError) as exc:
            raise PosixStorageError(
                "invalid_storage_id", "storage identity marker is invalid"
            ) from exc
    finally:
        os.close(fd)


def write_storage_id(
    anchor_fd: int,
    storage_id: uuid.UUID,
    *,
    filename: str = _STORAGE_ID_FILE,
    exclusive: bool = True,
) -> None:
    """Write the UUID identity marker inside `anchor_fd` without following symlinks."""
    payload = (str(storage_id) + "\n").encode("ascii")
    if exclusive:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | _NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            marker_fd = os.open(filename, flags, 0o600, dir_fd=anchor_fd)
        except OSError as exc:
            raise PosixStorageError(
                "io_error", f"storage identity marker {filename} could not be created"
            ) from exc
        try:
            write_all(marker_fd, payload)
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)
        os.fsync(anchor_fd)
        return
    atomic_write_bytes(anchor_fd, filename, payload, mode=0o600, fsync_parent=True)
