"""Zero-dependency POSIX conversation workspace store."""

from __future__ import annotations

import codecs
import difflib
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

from .posix import (
    _DIRECTORY_FLAGS,
    _LOCK_NAME,
    _NOFOLLOW,
    _TMP_PREFIX,
    PosixStorageError,
    atomic_write_bytes,
    is_reserved_name,
    map_dir_open_error,
    map_open_error,
    open_dir_rel,
    open_regular_file,
    open_root_fd,
    publish_temp,
    read_storage_id,
    safe_rel_parts,
    write_all,
)

WORKSPACE_ERROR_CODES = frozenset(
    {
        "workspace_unavailable",
        "invalid_conversation_id",
        "invalid_path",
        "symlink_not_allowed",
        "not_regular_file",
        "path_not_found",
        "already_exists",
        "not_a_directory",
        "is_a_directory",
        "directory_not_empty",
        "binary_file",
        "quota_exceeded",
        "file_too_large",
        "edit_conflict",
        "edit_not_found",
        "edit_ambiguous",
        "invalid_pattern",
        "search_timeout",
        "workspace_io_error",
    }
)

_DIFF_MAX_LINES = 200
_DIFF_MAX_BYTES = 12 * 1024
# Regex-only: the subprocess worker is the one hard cancellation Python offers
# against a catastrophic-backtracking pattern, so it keeps its batch caps.
_REGEX_BATCH_MAX_FILES = 256
_REGEX_BATCH_MAX_BYTES = 2 * 1024 * 1024
_LOCK_MAX_ATTEMPTS = 8
_LOCK_RETRY_DELAY_SECONDS = 0.05

_POSIX_ERROR_MAP = {
    "unavailable": "workspace_unavailable",
    "invalid_storage_id": "workspace_unavailable",
    "invalid_path": "invalid_path",
    "symlink_not_allowed": "symlink_not_allowed",
    "not_regular_file": "not_regular_file",
    "path_not_found": "path_not_found",
    "already_exists": "already_exists",
    "not_a_directory": "not_a_directory",
    "is_a_directory": "is_a_directory",
    "directory_not_empty": "directory_not_empty",
    "io_error": "workspace_io_error",
}

_REGEX_WORKER_SCRIPT = """
import json
import re
import sys

payload = json.loads(sys.stdin.read())
compiled = re.compile(payload["pattern"], payload["flags"])
context_lines = payload["context_lines"]
max_matches = payload["max_matches"]
matches = []
truncated = False

for rel_path, text in payload["files"]:
    lines = text.splitlines()
    for idx, line_text in enumerate(lines):
        if compiled.search(line_text):
            entry = {
                "path": rel_path,
                "line": idx + 1,
                "text": line_text,
            }
            if context_lines > 0:
                start_ctx = max(0, idx - context_lines)
                end_ctx = min(len(lines), idx + context_lines + 1)
                entry["before"] = lines[start_ctx:idx]
                entry["after"] = lines[idx + 1 : end_ctx]
            matches.append(entry)
            if len(matches) >= max_matches:
                truncated = True
                break
    if truncated:
        break

sys.stdout.write(json.dumps({"matches": matches, "truncated": truncated}))
"""


class WorkspaceStoreError(RuntimeError):
    """Raised when a workspace operation fails validation or filesystem safety."""

    # Reused from the tool layer's argument-error taxonomy. It stays out of
    # WORKSPACE_ERROR_CODES, whose membership is a fixed filesystem contract.
    _TOOL_ARGUMENT_CODES = frozenset({"invalid_arguments"})

    def __init__(self, code: str, message: str | None = None) -> None:
        if code not in WORKSPACE_ERROR_CODES and code not in self._TOOL_ARGUMENT_CODES:
            raise ValueError(f"Unknown workspace error code: {code}")
        self.code = code
        super().__init__(message or code)


def _validate_conversation_id(conversation_id: UUID | str) -> UUID:
    if isinstance(conversation_id, UUID):
        return conversation_id
    if isinstance(conversation_id, str):
        try:
            return UUID(conversation_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise WorkspaceStoreError(
                "invalid_conversation_id", "conversation_id must be a valid UUID"
            ) from exc
    raise WorkspaceStoreError(
        "invalid_conversation_id", "conversation_id must be a valid UUID"
    )


def _to_workspace_error(exc: PosixStorageError) -> WorkspaceStoreError:
    return WorkspaceStoreError(_POSIX_ERROR_MAP.get(exc.code, "workspace_io_error"), str(exc))


def _parse_rel_path(path: str, *, allow_root: bool = False) -> tuple[str, ...]:
    try:
        return safe_rel_parts(path, allow_root=allow_root)
    except PosixStorageError as exc:
        raise _to_workspace_error(exc) from exc


def _reject_reserved_parts(parts: tuple[str, ...]) -> None:
    """Refuse store-owned reserved names as writable path segments."""
    for part in parts:
        if is_reserved_name(part):
            raise WorkspaceStoreError(
                "invalid_path", f"reserved workspace name is not writable: {part}"
            )


def _new_tmp_name() -> str:
    """The store's reserved staging name: `.openship-tmp-<pid>-<uuid4>`.

    Every in-progress write and move uses this one pattern, so `is_reserved_name`
    hides it from listings, quota, glob and grep, and the maintenance sweep
    `prune_stale_tmp` is the one thing that reaps an abandoned entry.
    """
    return f"{_TMP_PREFIX}{os.getpid()}-{uuid.uuid4().hex}"


def _compile_glob(pattern: str) -> re.Pattern[str]:
    if (
        not isinstance(pattern, str)
        or not pattern
        or len(pattern.encode("utf-8", "strict")) > 512
        or pattern.startswith("/")
        or "\\" in pattern
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in pattern)
    ):
        raise WorkspaceStoreError("invalid_pattern", "glob pattern is invalid")

    segments = pattern.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise WorkspaceStoreError("invalid_pattern", "glob pattern contains invalid segments")

    regex_parts: list[str] = ["^"]
    idx = 0
    while idx < len(segments):
        seg = segments[idx]
        if seg == "**":
            if idx == len(segments) - 1:
                regex_parts.append(".*")
            else:
                regex_parts.append("(?:.*/)?")
            idx += 1
            continue

        seg_re = _glob_segment_to_regex(seg)
        regex_parts.append(seg_re)
        if idx < len(segments) - 1:
            regex_parts.append("/")
        idx += 1

    regex_parts.append("$")
    try:
        return re.compile("".join(regex_parts))
    except re.error as exc:
        raise WorkspaceStoreError("invalid_pattern", f"invalid glob pattern: {exc}") from exc


def _glob_segment_to_regex(segment: str) -> str:
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and segment[j] in ("!", "^"):
                j += 1
            if j < n and segment[j] == "]":
                j += 1
            while j < n and segment[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                body = segment[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                body = body.replace("\\", "\\\\")
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


def _map_open_error(exc: OSError, message: str) -> WorkspaceStoreError:
    return _to_workspace_error(map_open_error(exc, message))


def _map_dir_open_error(
    exc: OSError, name: str, parent_fd: int, message: str
) -> WorkspaceStoreError:
    return _to_workspace_error(map_dir_open_error(exc, name, parent_fd, message))


def _decode_utf8_text(raw: bytes) -> str:
    if b"\x00" in raw:
        raise WorkspaceStoreError("binary_file", "binary files with NUL bytes are not supported")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise WorkspaceStoreError("binary_file", "file is not valid UTF-8 text") from exc


# Streaming chunk size for every file scan that must not buffer a whole file:
# the windowed read and the literal grep scan.
_READ_CHUNK = 64 * 1024
_LINE_BREAK_RE = re.compile("[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]")


def _stream_windowed_read(
    fd: int,
    st: os.stat_result,
    *,
    start_line: int,
    max_lines: int,
    max_bytes: int,
    max_file_bytes: int,
) -> tuple[list[str], int, int, bool, str]:
    """Read a file once, hashing every byte while retaining only the window.

    The digest and `total_lines` always describe the whole file; the retained
    `content` is bounded by `max_lines` and `max_bytes`. `truncated` keeps its
    old meaning: at least one line after the window was not included. Line
    splitting mirrors `str.splitlines()` (including CRLF and the Unicode break
    characters), but only the current in-window line is buffered.
    """
    if st.st_size > max_file_bytes:
        raise WorkspaceStoreError(
            "file_too_large",
            f"file size {st.st_size} exceeds limit {max_file_bytes}",
        )

    hasher = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")("strict")

    window: list[str] = []
    window_bytes = 0
    total_lines = 0
    end_line = start_line - 1
    truncated = False
    window_open = True
    limit_reached = False
    pending_cr = False
    pending_line = False
    line_parts: list[str] = []
    line_len = 0
    line_oversized = False
    total_read = 0

    def retain_current_line() -> bool:
        return window_open and total_lines + 1 >= start_line

    def append_segment(segment: str) -> None:
        nonlocal line_len, line_oversized
        if not retain_current_line():
            return
        room = max_bytes - line_len
        if room <= 0:
            line_oversized = True
            return
        if len(segment) > room:
            line_parts.append(segment[:room])
            line_len = max_bytes
            line_oversized = True
        else:
            line_parts.append(segment)
            line_len += len(segment)

    def complete_line() -> None:
        nonlocal total_lines, end_line, truncated, window_open, limit_reached
        nonlocal window_bytes, line_parts, line_len, line_oversized, pending_line
        total_lines += 1
        lineno = total_lines
        if window_open and lineno >= start_line:
            formatted = f"{lineno}: {''.join(line_parts)}"
            separator = 1 if window else 0
            encoded = formatted.encode("utf-8")
            if line_oversized or window_bytes + separator + len(encoded) > max_bytes:
                if not window:
                    # Keep a prefix of the first line while honoring max_bytes.
                    window.append(encoded[:max_bytes].decode("utf-8", errors="ignore"))
                    end_line = lineno
                truncated = True
                window_open = False
            else:
                window.append(formatted)
                window_bytes += separator + len(encoded)
                end_line = lineno
                if len(window) >= max_lines:
                    window_open = False
                    limit_reached = True
        elif limit_reached:
            truncated = True
        line_parts = []
        line_len = 0
        line_oversized = False
        pending_line = False

    def consume(text: str, *, final: bool) -> None:
        nonlocal pending_cr, pending_line
        pos = 0
        length = len(text)
        if pending_cr:
            pending_cr = False
            if length and text[0] == "\n":
                pos = 1
        while pos < length:
            match = _LINE_BREAK_RE.search(text, pos)
            if match is None:
                segment = text[pos:]
                if segment:
                    append_segment(segment)
                    pending_line = True
                return
            break_at = match.start()
            segment = text[pos:break_at]
            if segment:
                append_segment(segment)
                pending_line = True
            complete_line()
            if text[break_at] == "\r":
                if break_at + 1 >= length:
                    if not final:
                        pending_cr = True
                        return
                    pos = break_at + 1
                elif text[break_at + 1] == "\n":
                    pos = break_at + 2
                else:
                    pos = break_at + 1
            else:
                pos = break_at + 1

    while True:
        chunk = os.read(fd, _READ_CHUNK)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > max_file_bytes:
            raise WorkspaceStoreError(
                "file_too_large", f"file exceeds limit {max_file_bytes}"
            )
        if b"\x00" in chunk:
            raise WorkspaceStoreError(
                "binary_file", "binary files with NUL bytes are not supported"
            )
        hasher.update(chunk)
        try:
            text = decoder.decode(chunk)
        except UnicodeDecodeError as exc:
            raise WorkspaceStoreError(
                "binary_file", "file is not valid UTF-8 text"
            ) from exc
        if text:
            consume(text, final=False)

    try:
        tail = decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise WorkspaceStoreError("binary_file", "file is not valid UTF-8 text") from exc
    if tail:
        consume(tail, final=True)
    if pending_line:
        complete_line()

    return window, total_lines, end_line, truncated, hasher.hexdigest()


def _bound_unified_diff(diff_lines: list[str]) -> tuple[str, bool]:
    truncated = False
    selected: list[str] = []
    total_bytes = 0
    for line in diff_lines:
        if len(selected) >= _DIFF_MAX_LINES:
            truncated = True
            break
        line_bytes = len(line.encode("utf-8"))
        if total_bytes + line_bytes > _DIFF_MAX_BYTES:
            truncated = True
            break
        selected.append(line)
        total_bytes += line_bytes
    return "".join(selected), truncated


class ConversationWorkspaceStore:
    """Descriptor-relative local POSIX workspace store isolated per conversation.

    Writers take `_conversation_write_lock`, which additionally flocks a
    `.workspace-lock` file inside the conversation dir so writers in different
    processes serialize. The lock file costs one filesystem block per
    conversation and is excluded from quota totals, listings, glob, and grep
    on purpose (see `posix.is_reserved_name`).
    """

    def __init__(
        self,
        root: Path,
        *,
        subdir: str = "workspaces",
        storage_id: UUID | None = None,
        require_storage_id: bool = False,
        max_bytes: int = 256 * 1024 * 1024,
        max_files: int = 10_000,
        max_file_bytes: int = 16 * 1024 * 1024,
        grep_max_files: int = 2_000,
        grep_max_bytes: int = 16 * 1024 * 1024,
        grep_timeout_seconds: float = 2.0,
    ) -> None:
        if max_bytes < 1 or max_files < 1 or max_file_bytes < 1:
            raise ValueError("workspace quota limits must be >= 1")
        if grep_max_files < 1 or grep_max_bytes < 1 or grep_timeout_seconds <= 0:
            raise ValueError("workspace grep limits must be positive")
        self.root = Path(root)
        self.subdir = subdir
        self._subdir_parts: tuple[str, ...] = (
            () if subdir in ("", ".") else _parse_rel_path(subdir, allow_root=False)
        )
        self.storage_id = storage_id
        self.require_storage_id = require_storage_id
        self.max_bytes = max_bytes
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.grep_max_files = grep_max_files
        self.grep_max_bytes = grep_max_bytes
        self.grep_timeout_seconds = grep_timeout_seconds
        self._locks_guard = threading.Lock()
        self._conv_locks: weakref.WeakValueDictionary[UUID, threading.RLock] = (
            weakref.WeakValueDictionary()
        )

    def _conv_rlock(self, conv_id: UUID) -> threading.RLock:
        with self._locks_guard:
            lock = self._conv_locks.get(conv_id)
            if lock is None:
                lock = threading.RLock()
                self._conv_locks[conv_id] = lock
        return lock

    @contextmanager
    def _conversation_read_lock(self, conv_id: UUID) -> Iterator[None]:
        """In-process serialization for readers of one conversation."""
        with self._conv_rlock(conv_id):
            yield

    @contextmanager
    def _conversation_write_lock(self, conv_id: UUID) -> Iterator[None]:
        """Serialize every writer of one conversation, in-process and across processes.

        The durable worker's store and the sandbox bind mount are the two
        writers: the store serializes its own writers here with the in-process
        RLock plus an exclusive flock on `<conversation-dir>/.workspace-lock`,
        the sandbox cooperates by contract (it does not take the lock and the
        store's byte-level checks catch its writes), and the API explorer never
        writes. The lock file is created inside the conversation dir, so a
        writer may materialize an otherwise absent conversation dir.

        Revalidation invariant: purge unlinks the lock file and rmdirs the
        conversation dir while a writer can be blocked on its flock, so a
        writer that wakes may hold a lock on a dead inode that no future
        writer will ever contend on. After every acquisition the lock
        re-checks that the path still resolves to the locked inode
        (`st_ino`/`st_dev`) and retries on a fresh open until it does, so
        held locks stay mutually exclusive.
        """
        with self._conv_rlock(conv_id):
            root_fd = self._open_root()
            conv_fd = -1
            lock_fd = -1
            try:
                for _attempt in range(_LOCK_MAX_ATTEMPTS):
                    conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=True)
                    lock_fd = os.open(
                        _LOCK_NAME,
                        os.O_RDWR | os.O_CREAT | _NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                        0o600,
                        dir_fd=conv_fd,
                    )
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX)
                    except OSError as exc:
                        raise _map_open_error(
                            exc, f"failed to lock conversation {conv_id}"
                        ) from exc
                    try:
                        path_st = os.stat(
                            _LOCK_NAME, dir_fd=conv_fd, follow_symlinks=False
                        )
                        fd_st = os.fstat(lock_fd)
                        stale = (path_st.st_ino, path_st.st_dev) != (
                            fd_st.st_ino,
                            fd_st.st_dev,
                        )
                    except OSError:
                        # The dir was purged away or the file unlinked/replaced:
                        # the lock sits on a dead inode.
                        stale = True
                    if not stale:
                        break
                    # Release the dead-inode lock and retry on a fresh open;
                    # `_open_conv_dir(create=True)` converges on a live inode.
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass  # closing the fd releases the flock regardless
                    os.close(lock_fd)
                    lock_fd = -1
                    os.close(conv_fd)
                    conv_fd = -1
                    time.sleep(_LOCK_RETRY_DELAY_SECONDS)
                else:
                    raise WorkspaceStoreError(
                        "workspace_unavailable",
                        f"conversation lock for {conv_id} kept resolving to a "
                        "purged inode",
                    )
                yield
            finally:
                if lock_fd >= 0:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass  # closing the fd releases the flock regardless
                    os.close(lock_fd)
                if conv_fd >= 0:
                    os.close(conv_fd)
                os.close(root_fd)

    # Readers outside this module (the registration snapshot, the verified
    # download route) take the in-process read lock only; keep the legacy name
    # as an alias so those callers stay read-side.
    _conversation_lock = _conversation_read_lock

    def _open_root(self) -> int:
        try:
            return open_root_fd(self.root, label="workspace root")
        except PosixStorageError as exc:
            raise _to_workspace_error(exc) from exc

    def _open_workspaces_dir(self, root_fd: int, *, create: bool) -> int:
        if not self._subdir_parts:
            return os.dup(root_fd)
        try:
            fd = open_dir_rel(
                root_fd,
                self._subdir_parts,
                create=create,
                mode=0o755,
                fsync_created=create,
            )
            assert fd is not None
            return fd
        except PosixStorageError as exc:
            raise _to_workspace_error(exc) from exc

    def verify(self) -> None:
        """Verify workspace root, optional `.storage-id`, and subdir safety."""
        fd = self._open_root()
        try:
            if self.require_storage_id or self.storage_id is not None:
                try:
                    actual_id = read_storage_id(fd)
                except PosixStorageError as exc:
                    if exc.code == "symlink_not_allowed":
                        raise WorkspaceStoreError("symlink_not_allowed", str(exc)) from exc
                    raise WorkspaceStoreError("workspace_unavailable", str(exc)) from exc
                if self.storage_id is not None and actual_id != self.storage_id:
                    raise WorkspaceStoreError(
                        "workspace_unavailable",
                        "workspace storage identity does not match configuration",
                    )
            if self._subdir_parts:
                try:
                    sub_fd = open_dir_rel(
                        fd, self._subdir_parts, create=False, missing_ok=True
                    )
                except PosixStorageError as exc:
                    raise _to_workspace_error(exc) from exc
                if sub_fd is not None:
                    os.close(sub_fd)
        finally:
            os.close(fd)

    def _open_conv_dir(
        self, root_fd: int, conv_id: UUID, *, create: bool
    ) -> tuple[int, bool]:
        conv_name = str(conv_id)
        created = False
        base_fd = self._open_workspaces_dir(root_fd, create=create)
        try:
            if create:
                try:
                    os.mkdir(conv_name, 0o700, dir_fd=base_fd)
                    created = True
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise _map_open_error(
                        exc, f"failed to create conversation dir {conv_name}"
                    ) from exc
            try:
                conv_fd = os.open(
                    conv_name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=base_fd
                )
            except OSError as exc:
                raise _map_dir_open_error(
                    exc, conv_name, base_fd, f"failed to open conversation dir {conv_name}"
                ) from exc
            try:
                st = os.fstat(conv_fd)
                if not stat.S_ISDIR(st.st_mode):
                    raise WorkspaceStoreError(
                        "not_a_directory", "conversation root is not a directory"
                    )
                if created:
                    os.fchmod(conv_fd, 0o700)
            except BaseException:
                os.close(conv_fd)
                raise
            return conv_fd, created
        finally:
            os.close(base_fd)

    def _open_dir_rel(
        self, base_fd: int, parts: tuple[str, ...], *, create: bool = False
    ) -> int:
        try:
            fd = open_dir_rel(base_fd, parts, create=create, mode=0o700)
            assert fd is not None
            return fd
        except PosixStorageError as exc:
            raise _to_workspace_error(exc) from exc

    def _open_regular_file(
        self, parent_fd: int, leaf: str
    ) -> tuple[int, os.stat_result]:
        try:
            return open_regular_file(parent_fd, leaf)
        except PosixStorageError as exc:
            raise _to_workspace_error(exc) from exc

    def _read_fd_bounded(self, fd: int, st: os.stat_result) -> bytes:
        if st.st_size > self.max_file_bytes:
            raise WorkspaceStoreError(
                "file_too_large",
                f"file size {st.st_size} exceeds limit {self.max_file_bytes}",
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > self.max_file_bytes:
                raise WorkspaceStoreError(
                    "file_too_large", f"file exceeds limit {self.max_file_bytes}"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _atomic_write_in_dir(self, parent_fd: int, leaf: str, data: bytes) -> None:
        try:
            atomic_write_bytes(parent_fd, leaf, data, mode=0o600)
        except PosixStorageError as exc:
            raise _to_workspace_error(exc) from exc

    def _walk_usage(
        self, dir_fd: int, *, stop_after_bytes: int | None = None
    ) -> tuple[int, int]:
        """Sum the conversation's bytes and file count over non-symlink entries.

        `stop_after_bytes` is a writer's quota threshold: `max_bytes` plus the
        size of the file it is replacing, minus the size it is about to write.
        The walk returns the moment the running byte total passes it, because a
        writer only branches on "over" vs "under" and a crossed threshold is
        already an over. Under the threshold the walk runs to the end, so every
        total a caller reports is exact, and `conversation_usage` keeps that
        full walk for the UI summary.
        """
        total_bytes = 0
        file_count = 0
        stack = [os.dup(dir_fd)]
        stopped = False
        try:
            while stack and not stopped:
                cur_fd = stack.pop()
                try:
                    with os.scandir(cur_fd) as it:
                        for entry in it:
                            if is_reserved_name(entry.name):
                                continue
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            if stat.S_ISLNK(st.st_mode):
                                continue
                            if stat.S_ISDIR(st.st_mode):
                                try:
                                    sub_fd = os.open(
                                        entry.name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=cur_fd
                                    )
                                    stack.append(sub_fd)
                                except OSError:
                                    continue
                            elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                                total_bytes += st.st_size
                                file_count += 1
                                if (
                                    stop_after_bytes is not None
                                    and total_bytes > stop_after_bytes
                                ):
                                    stopped = True
                                    break
                finally:
                    os.close(cur_fd)
        finally:
            for rem_fd in stack:
                os.close(rem_fd)
        return total_bytes, file_count

    def _rmtree_fd_children(self, dir_fd: int) -> None:
        with os.scandir(dir_fd) as it:
            entries = list(it)
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                os.unlink(entry.name, dir_fd=dir_fd)
            else:
                sub_fd = os.open(
                    entry.name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=dir_fd
                )
                try:
                    self._rmtree_fd_children(sub_fd)
                finally:
                    os.close(sub_fd)
                os.rmdir(entry.name, dir_fd=dir_fd)

    def conversation_dir(self, conversation_id: UUID) -> Path:
        """Return the expected conversation directory path under `<root>/<subdir>`."""
        conv_id = _validate_conversation_id(conversation_id)
        return self.root.joinpath(*self._subdir_parts, str(conv_id))

    def ensure_conversation_dir(self, conversation_id: UUID) -> Path:
        """Create `<root>/<subdir>/<conversation_id>` with mode 0o700 safely if missing."""
        conv_id = _validate_conversation_id(conversation_id)
        with self._conversation_write_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=True)
                os.close(conv_fd)
            finally:
                os.close(root_fd)
        return self.root.joinpath(*self._subdir_parts, str(conv_id))

    def conversation_usage(self, conversation_id: UUID) -> tuple[int, int]:
        """Return `(total_bytes, file_count)` walking non-symlink entries."""
        conv_id = _validate_conversation_id(conversation_id)
        with self._conversation_read_lock(conv_id):
            root_fd = self._open_root()
            try:
                try:
                    conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                except WorkspaceStoreError as exc:
                    if exc.code == "path_not_found":
                        return (0, 0)
                    raise
                try:
                    return self._walk_usage(conv_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

    def list_dir(
        self,
        conversation_id: UUID,
        path: str = ".",
        *,
        depth: int = 1,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """List directory entries up to `depth` without following symlinks.

        `hidden_entries` counts what the walk's filters skipped at every depth it
        reached: the reserved names (`.workspace-lock`, `.openship-tmp-*`) and
        symlinks. They stay out of `entries` — a crashed write's temp file is not
        an editable path — but the count says so, so a short listing is a complete
        statement about the directory instead of a silent omission.
        """
        if depth < 1:
            raise ValueError("depth must be >= 1")
        if limit < 1:
            raise ValueError("limit must be >= 1")
        conv_id = _validate_conversation_id(conversation_id)
        parts = _parse_rel_path(path, allow_root=True)
        rel_base = "." if not parts else "/".join(parts)

        with self._conversation_read_lock(conv_id):
            root_fd = self._open_root()
            try:
                try:
                    conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                except WorkspaceStoreError as exc:
                    if exc.code == "path_not_found" and not parts:
                        return {
                            "path": ".",
                            "entries": [],
                            "truncated": False,
                            "next_cursor": None,
                            "hidden_entries": 0,
                        }
                    raise
                try:
                    target_fd = self._open_dir_rel(conv_fd, parts, create=False)
                    try:
                        collected: list[dict[str, Any]] = []
                        hidden = [0]
                        self._collect_list_entries(
                            target_fd,
                            prefix="" if not parts else "/".join(parts),
                            remaining_depth=depth,
                            out=collected,
                            hidden=hidden,
                        )
                    finally:
                        os.close(target_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        collected.sort(key=lambda item: item["path"])
        if cursor is not None:
            collected = [item for item in collected if item["path"] > cursor]
        has_more = len(collected) > limit
        page = collected[:limit]
        next_cursor = page[-1]["path"] if has_more and page else None
        return {
            "path": rel_base,
            "entries": page,
            "truncated": has_more,
            "next_cursor": next_cursor,
            "hidden_entries": hidden[0],
        }

    def _collect_list_entries(
        self,
        dir_fd: int,
        *,
        prefix: str,
        remaining_depth: int,
        out: list[dict[str, Any]],
        hidden: list[int],
    ) -> None:
        with os.scandir(dir_fd) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            if is_reserved_name(entry.name):
                hidden[0] += 1
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                hidden[0] += 1
                continue
            rel_path = f"{prefix}/{entry.name}" if prefix else entry.name
            if stat.S_ISDIR(st.st_mode):
                out.append(
                    {"path": rel_path, "name": entry.name, "type": "dir", "size": 0}
                )
                if remaining_depth > 1:
                    sub_fd = os.open(
                        entry.name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=dir_fd
                    )
                    try:
                        self._collect_list_entries(
                            sub_fd,
                            prefix=rel_path,
                            remaining_depth=remaining_depth - 1,
                            out=out,
                            hidden=hidden,
                        )
                    finally:
                        os.close(sub_fd)
            elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                out.append(
                    {
                        "path": rel_path,
                        "name": entry.name,
                        "type": "file",
                        "size": st.st_size,
                    }
                )

    def read_file(
        self,
        conversation_id: UUID,
        path: str,
        *,
        start_line: int = 1,
        max_lines: int = 200,
        max_bytes: int = 12 * 1024,
    ) -> dict[str, Any]:
        """Read bounded numbered lines from a UTF-8 text file."""
        if start_line < 1 or max_lines < 1 or max_bytes < 1:
            raise ValueError("start_line, max_lines, and max_bytes must be >= 1")
        conv_id = _validate_conversation_id(conversation_id)
        parts = _parse_rel_path(path, allow_root=False)

        with self._conversation_read_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                try:
                    parent_fd = self._open_dir_rel(conv_fd, parts[:-1], create=False)
                    try:
                        file_fd, st = self._open_regular_file(parent_fd, parts[-1])
                        try:
                            window, total_lines, end_line, truncated, sha256 = (
                                _stream_windowed_read(
                                    file_fd,
                                    st,
                                    start_line=start_line,
                                    max_lines=max_lines,
                                    max_bytes=max_bytes,
                                    max_file_bytes=self.max_file_bytes,
                                )
                            )
                        finally:
                            os.close(file_fd)
                    finally:
                        os.close(parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        if total_lines == 0 or start_line > total_lines:
            return {
                "path": "/".join(parts),
                "start_line": start_line,
                "end_line": 0,
                "total_lines": total_lines,
                "truncated": False,
                "sha256": sha256,
                "content": "",
            }

        return {
            "path": "/".join(parts),
            "start_line": start_line,
            "end_line": end_line,
            "total_lines": total_lines,
            "truncated": truncated,
            "sha256": sha256,
            "content": "\n".join(window),
        }

    def write_file(
        self,
        conversation_id: UUID,
        path: str,
        content: str,
        *,
        create_parents: bool = True,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Atomically write UTF-8 text with quota enforcement and optional CAS check."""
        if not isinstance(content, str):
            raise TypeError("content must be a str")
        conv_id = _validate_conversation_id(conversation_id)
        parts = _parse_rel_path(path, allow_root=False)
        _reject_reserved_parts(parts)
        data = content.encode("utf-8", errors="strict")
        if len(data) > self.max_file_bytes:
            raise WorkspaceStoreError(
                "file_too_large",
                f"content size {len(data)} exceeds max_file_bytes {self.max_file_bytes}",
            )
        new_sha256 = hashlib.sha256(data).hexdigest()

        with self._conversation_write_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=True)
                try:
                    parent_fd = self._open_dir_rel(
                        conv_fd, parts[:-1], create=create_parents
                    )
                    try:
                        old_size, is_new = self._prepare_existing_for_write(
                            parent_fd, parts[-1], expected_sha256
                        )
                        # The threshold that makes the walk stop at the entry the
                        # projection below first crosses, so a big tree is not paid
                        # for on every write.
                        used_bytes, used_files = self._walk_usage(
                            conv_fd,
                            stop_after_bytes=self.max_bytes + old_size - len(data),
                        )
                        projected_bytes = used_bytes - old_size + len(data)
                        projected_files = used_files + (1 if is_new else 0)
                        if (
                            projected_bytes > self.max_bytes
                            or projected_files > self.max_files
                        ):
                            raise WorkspaceStoreError(
                                "quota_exceeded",
                                "conversation workspace quota exceeded",
                            )
                        self._atomic_write_in_dir(parent_fd, parts[-1], data)
                    finally:
                        os.close(parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        return {
            "path": "/".join(parts),
            "bytes_written": len(data),
            "sha256": new_sha256,
            "created": is_new,
        }

    def _prepare_existing_for_write(
        self, parent_fd: int, leaf: str, expected_sha256: str | None
    ) -> tuple[int, bool]:
        try:
            os.lstat(leaf, dir_fd=parent_fd)
        except FileNotFoundError:
            if expected_sha256 is not None:
                raise WorkspaceStoreError(
                    "edit_conflict", f"target file does not exist for expected_sha256: {leaf}"
                )
            return 0, True

        file_fd, st = self._open_regular_file(parent_fd, leaf)
        try:
            old_size = st.st_size
            if expected_sha256 is not None:
                raw = self._read_fd_bounded(file_fd, st)
                actual_sha256 = hashlib.sha256(raw).hexdigest()
                if actual_sha256 != expected_sha256:
                    raise WorkspaceStoreError(
                        "edit_conflict",
                        f"sha256 mismatch for {leaf}: expected {expected_sha256}, got {actual_sha256}",
                    )
            return old_size, False
        finally:
            os.close(file_fd)

    def edit_file(
        self,
        conversation_id: UUID,
        path: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Apply a unique text replacement or 1-based inclusive line-range edit."""
        if new_text is None or not isinstance(new_text, str):
            raise ValueError("new_text must be a str")
        if old_text is not None and (start_line is not None or end_line is not None):
            raise ValueError("cannot specify both old_text and start_line/end_line")
        if old_text is None and start_line is None:
            raise ValueError("must specify either old_text or start_line")
        if old_text is not None and old_text == "":
            raise WorkspaceStoreError("edit_ambiguous", "old_text must not be empty")
        if start_line is not None:
            if end_line is None:
                end_line = start_line
            if start_line < 1 or end_line < start_line:
                raise WorkspaceStoreError(
                    "edit_not_found", "invalid 1-based inclusive line range"
                )

        conv_id = _validate_conversation_id(conversation_id)
        parts = _parse_rel_path(path, allow_root=False)
        rel_path = "/".join(parts)
        _reject_reserved_parts(parts)

        with self._conversation_write_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                try:
                    parent_fd = self._open_dir_rel(conv_fd, parts[:-1], create=False)
                    try:
                        file_fd, st = self._open_regular_file(parent_fd, parts[-1])
                        try:
                            raw = self._read_fd_bounded(file_fd, st)
                        finally:
                            os.close(file_fd)

                        current_sha256 = hashlib.sha256(raw).hexdigest()
                        if (
                            expected_sha256 is not None
                            and current_sha256 != expected_sha256
                        ):
                            raise WorkspaceStoreError(
                                "edit_conflict",
                                f"sha256 mismatch for {rel_path}",
                            )
                        current_text = _decode_utf8_text(raw)
                        updated_text = self._apply_edit(
                            current_text,
                            old_text=old_text,
                            new_text=new_text,
                            start_line=start_line,
                            end_line=end_line,
                        )
                        new_data = updated_text.encode("utf-8", errors="strict")
                        if len(new_data) > self.max_file_bytes:
                            raise WorkspaceStoreError(
                                "file_too_large",
                                f"edited size {len(new_data)} exceeds max_file_bytes {self.max_file_bytes}",
                            )
                        used_bytes, _ = self._walk_usage(
                            conv_fd,
                            stop_after_bytes=self.max_bytes + st.st_size - len(new_data),
                        )
                        if used_bytes - st.st_size + len(new_data) > self.max_bytes:
                            raise WorkspaceStoreError(
                                "quota_exceeded",
                                "conversation workspace byte quota exceeded",
                            )
                        self._atomic_write_in_dir(parent_fd, parts[-1], new_data)
                    finally:
                        os.close(parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        diff_lines = list(
            difflib.unified_diff(
                current_text.splitlines(keepends=True),
                updated_text.splitlines(keepends=True),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
                n=3,
            )
        )
        diff_text, diff_truncated = _bound_unified_diff(diff_lines)
        return {
            "path": rel_path,
            "sha256": hashlib.sha256(new_data).hexdigest(),
            "previous_sha256": current_sha256,
            "diff": diff_text,
            "diff_truncated": diff_truncated,
            "bytes_written": len(new_data),
        }

    def _apply_edit(
        self,
        current_text: str,
        *,
        old_text: str | None,
        new_text: str,
        start_line: int | None,
        end_line: int | None,
    ) -> str:
        if old_text is not None:
            count = current_text.count(old_text)
            if count == 0:
                raise WorkspaceStoreError("edit_not_found", "old_text not found in file")
            if count > 1:
                raise WorkspaceStoreError(
                    "edit_ambiguous", f"old_text matched {count} times; must be unique"
                )
            return current_text.replace(old_text, new_text, 1)

        assert start_line is not None and end_line is not None
        lines = current_text.splitlines(keepends=True)
        if end_line > len(lines):
            raise WorkspaceStoreError(
                "edit_not_found",
                f"line range [{start_line}, {end_line}] exceeds file length {len(lines)}",
            )
        replacement = new_text
        if replacement != "" and not replacement.endswith(("\n", "\r")):
            last_target = lines[end_line - 1]
            if last_target.endswith("\r\n"):
                replacement += "\r\n"
            elif last_target.endswith("\n"):
                replacement += "\n"
            elif last_target.endswith("\r"):
                replacement += "\r"
        new_lines = lines[: start_line - 1] + ([replacement] if replacement else []) + lines[end_line:]
        return "".join(new_lines)

    def mkdir(
        self, conversation_id: UUID, path: str, *, parents: bool = True
    ) -> dict[str, Any]:
        """Create a directory inside the conversation workspace."""
        conv_id = _validate_conversation_id(conversation_id)
        parts = _parse_rel_path(path, allow_root=False)
        _reject_reserved_parts(parts)

        with self._conversation_write_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=True)
                try:
                    parent_fd = self._open_dir_rel(conv_fd, parts[:-1], create=parents)
                    try:
                        leaf = parts[-1]
                        created = False
                        try:
                            os.mkdir(leaf, 0o700, dir_fd=parent_fd)
                            created = True
                        except FileExistsError:
                            if not parents:
                                try:
                                    st = os.lstat(leaf, dir_fd=parent_fd)
                                except OSError as exc:
                                    raise _map_open_error(exc, f"failed to stat {leaf}") from exc
                                if stat.S_ISLNK(st.st_mode):
                                    raise WorkspaceStoreError(
                                        "symlink_not_allowed", f"symlink not allowed: {leaf}"
                                    )
                                raise WorkspaceStoreError(
                                    "already_exists", f"path already exists: {'/'.join(parts)}"
                                )
                        except OSError as exc:
                            raise _map_open_error(exc, f"failed to mkdir {leaf}") from exc

                        leaf_fd = os.open(
                            leaf, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=parent_fd
                        )
                        try:
                            if created:
                                os.fchmod(leaf_fd, 0o700)
                        finally:
                            os.close(leaf_fd)
                    except OSError as exc:
                        raise _map_dir_open_error(
                            exc, parts[-1], parent_fd, f"failed to verify dir {parts[-1]}"
                        ) from exc
                    finally:
                        os.close(parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        return {"path": "/".join(parts), "created": created}

    def glob(
        self,
        conversation_id: UUID,
        pattern: str,
        *,
        base_path: str = ".",
        max_results: int = 200,
    ) -> dict[str, Any]:
        """Find regular files matching a glob pattern without following symlinks."""
        if max_results < 1:
            raise ValueError("max_results must be >= 1")
        conv_id = _validate_conversation_id(conversation_id)
        base_parts = _parse_rel_path(base_path, allow_root=True)
        compiled = _compile_glob(pattern)
        rel_base = "." if not base_parts else "/".join(base_parts)

        with self._conversation_read_lock(conv_id):
            root_fd = self._open_root()
            try:
                try:
                    conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                except WorkspaceStoreError as exc:
                    if exc.code == "path_not_found" and not base_parts:
                        return {
                            "base_path": ".",
                            "pattern": pattern,
                            "matches": [],
                            "truncated": False,
                        }
                    raise
                try:
                    base_fd = self._open_dir_rel(conv_fd, base_parts, create=False)
                    try:
                        all_files = self._walk_regular_files(
                            base_fd,
                            base_prefix="" if not base_parts else "/".join(base_parts),
                        )
                    finally:
                        os.close(base_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        matched: list[str] = []
        for conv_rel, sub_rel in sorted(all_files, key=lambda pair: pair[0]):
            if compiled.match(sub_rel):
                matched.append(conv_rel)

        truncated = len(matched) > max_results
        return {
            "base_path": rel_base,
            "pattern": pattern,
            "matches": matched[:max_results],
            "truncated": truncated,
        }

    def _walk_regular_files(
        self, dir_fd: int, *, base_prefix: str
    ) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        stack: list[tuple[int, str, str]] = [(os.dup(dir_fd), base_prefix, "")]
        try:
            while stack:
                cur_fd, conv_pref, sub_pref = stack.pop()
                try:
                    with os.scandir(cur_fd) as it:
                        entries = sorted(it, key=lambda e: e.name)
                    for entry in entries:
                        if is_reserved_name(entry.name):
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISLNK(st.st_mode):
                            continue
                        conv_rel = f"{conv_pref}/{entry.name}" if conv_pref else entry.name
                        sub_rel = f"{sub_pref}/{entry.name}" if sub_pref else entry.name
                        if stat.S_ISDIR(st.st_mode):
                            try:
                                sub_fd = os.open(
                                    entry.name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=cur_fd
                                )
                                stack.append((sub_fd, conv_rel, sub_rel))
                            except OSError:
                                continue
                        elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                            results.append((conv_rel, sub_rel))
                finally:
                    os.close(cur_fd)
        finally:
            for rem_fd, _, _ in stack:
                os.close(rem_fd)
        return results

    def grep(
        self,
        conversation_id: UUID,
        pattern: str,
        *,
        base_path: str = ".",
        file_glob: str | None = None,
        fixed_string: bool = True,
        case_sensitive: bool = True,
        context_lines: int = 0,
        max_matches: int = 50,
    ) -> dict[str, Any]:
        """Search UTF-8 text files using literal or timeout-guarded regex matching."""
        if not isinstance(pattern, str) or not pattern:
            raise WorkspaceStoreError("invalid_pattern", "pattern must be non-empty")
        if context_lines < 0 or max_matches < 1:
            raise ValueError("context_lines must be >= 0 and max_matches >= 1")

        conv_id = _validate_conversation_id(conversation_id)
        base_parts = _parse_rel_path(base_path, allow_root=True)
        rel_base = "." if not base_parts else "/".join(base_parts)

        glob_re: re.Pattern[str] | None = None
        glob_has_slash = False
        if file_glob is not None:
            glob_re = _compile_glob(file_glob)
            glob_has_slash = "/" in file_glob

        regex_flags = 0 if case_sensitive else re.IGNORECASE
        if not fixed_string:
            try:
                re.compile(pattern, regex_flags)
            except re.error as exc:
                raise WorkspaceStoreError("invalid_pattern", f"invalid regex: {exc}") from exc

        deadline = time.monotonic() + self.grep_timeout_seconds
        needle = pattern if case_sensitive else pattern.lower()

        with self._conversation_read_lock(conv_id):
            root_fd = self._open_root()
            try:
                try:
                    conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                except WorkspaceStoreError as exc:
                    if exc.code == "path_not_found" and not base_parts:
                        return {
                            "base_path": ".",
                            "pattern": pattern,
                            "matches": [],
                            "files_scanned": 0,
                            "bytes_scanned": 0,
                            "truncated": False,
                        }
                    raise
                try:
                    candidates = self._select_grep_candidates(
                        conv_fd,
                        base_parts=base_parts,
                        glob_re=glob_re,
                        glob_has_slash=glob_has_slash,
                        deadline=deadline,
                    )
                    if fixed_string:
                        # Literal patterns scan in-process: 64 KiB chunked reads,
                        # str.find, and an early exit at max_matches. No spawn.
                        matches, files_scanned, bytes_scanned, truncated = (
                            self._run_literal_grep(
                                conv_fd,
                                candidates,
                                needle=needle,
                                case_sensitive=case_sensitive,
                                context_lines=context_lines,
                                max_matches=max_matches,
                                deadline=deadline,
                            )
                        )
                    else:
                        texts, files_scanned, bytes_scanned, cap_truncated = (
                            self._collect_grep_texts(
                                conv_fd, candidates, deadline=deadline
                            )
                        )
                        matches, regex_truncated = self._run_regex_grep_batches(
                            texts,
                            pattern=pattern,
                            flags=regex_flags,
                            context_lines=context_lines,
                            max_matches=max_matches,
                            deadline=deadline,
                        )
                        truncated = cap_truncated or regex_truncated
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        return {
            "base_path": rel_base,
            "pattern": pattern,
            "matches": matches,
            "files_scanned": files_scanned,
            "bytes_scanned": bytes_scanned,
            "truncated": truncated,
        }

    def _select_grep_candidates(
        self,
        conv_fd: int,
        *,
        base_parts: tuple[str, ...],
        glob_re: re.Pattern[str] | None,
        glob_has_slash: bool,
        deadline: float,
    ) -> list[str]:
        """Resolve `base_path` and return the conversation-relative files grep searches."""
        if not base_parts:
            walked = self._walk_regular_files(conv_fd, base_prefix="")
        else:
            parent_fd = self._open_dir_rel(conv_fd, base_parts[:-1], create=False)
            try:
                leaf = base_parts[-1]
                st = os.lstat(leaf, dir_fd=parent_fd)
                if stat.S_ISLNK(st.st_mode):
                    raise WorkspaceStoreError("symlink_not_allowed", f"symlink not allowed: {leaf}")
                if stat.S_ISDIR(st.st_mode):
                    base_fd = os.open(leaf, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=parent_fd)
                    try:
                        walked = self._walk_regular_files(
                            base_fd, base_prefix="/".join(base_parts)
                        )
                    finally:
                        os.close(base_fd)
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    walked = [("/".join(base_parts), leaf)]
                else:
                    raise WorkspaceStoreError("not_regular_file", f"not a regular file: {leaf}")
            except OSError as exc:
                raise _map_open_error(exc, f"failed to open {base_parts[-1]}") from exc
            finally:
                os.close(parent_fd)

        walked.sort(key=lambda pair: pair[0])
        selected: list[str] = []
        for conv_rel, sub_rel in walked:
            if time.monotonic() >= deadline:
                raise WorkspaceStoreError("search_timeout", "grep search timed out")
            if glob_re is not None:
                target = sub_rel if glob_has_slash else sub_rel.rsplit("/", 1)[-1]
                if not glob_re.match(target):
                    continue
            selected.append(conv_rel)
        return selected

    def _collect_grep_texts(
        self,
        conv_fd: int,
        candidates: list[str],
        *,
        deadline: float,
    ) -> tuple[list[tuple[str, str]], int, int, bool]:
        """Read whole candidate files for the regex worker, honoring the scan caps.

        Regex mode needs whole-file text: `re` has no incremental match, and the
        worker subprocess is the cancellation guard for a backtracking pattern.
        """
        texts: list[tuple[str, str]] = []
        files_scanned = 0
        bytes_scanned = 0
        cap_truncated = False

        for conv_rel in candidates:
            if time.monotonic() >= deadline:
                raise WorkspaceStoreError("search_timeout", "grep search timed out")
            if files_scanned >= self.grep_max_files or bytes_scanned >= self.grep_max_bytes:
                cap_truncated = True
                break

            parts = tuple(conv_rel.split("/"))
            parent_fd = self._open_dir_rel(conv_fd, parts[:-1], create=False)
            try:
                try:
                    file_fd, st = self._open_regular_file(parent_fd, parts[-1])
                except WorkspaceStoreError:
                    continue
                try:
                    if st.st_size > self.max_file_bytes:
                        continue
                    if bytes_scanned + st.st_size > self.grep_max_bytes and files_scanned > 0:
                        cap_truncated = True
                        break
                    raw = self._read_fd_bounded(file_fd, st)
                finally:
                    os.close(file_fd)
            finally:
                os.close(parent_fd)

            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                continue

            files_scanned += 1
            bytes_scanned += len(raw)
            texts.append((conv_rel, text))

        return texts, files_scanned, bytes_scanned, cap_truncated

    def _run_literal_grep(
        self,
        conv_fd: int,
        candidates: list[str],
        *,
        needle: str,
        case_sensitive: bool,
        context_lines: int,
        max_matches: int,
        deadline: float,
    ) -> tuple[list[dict[str, Any]], int, int, bool]:
        """Search candidate files in-process, stopping at the first cap reached.

        `files_scanned` and `bytes_scanned` count what this scan actually read,
        so a search that stops at `max_matches` stops reading files there.
        """
        matches: list[dict[str, Any]] = []
        files_scanned = 0
        bytes_scanned = 0
        truncated = False

        for conv_rel in candidates:
            if time.monotonic() >= deadline:
                raise WorkspaceStoreError("search_timeout", "grep search timed out")
            if files_scanned >= self.grep_max_files or bytes_scanned >= self.grep_max_bytes:
                truncated = True
                break

            parts = tuple(conv_rel.split("/"))
            parent_fd = self._open_dir_rel(conv_fd, parts[:-1], create=False)
            try:
                try:
                    file_fd, st = self._open_regular_file(parent_fd, parts[-1])
                except WorkspaceStoreError:
                    continue
                try:
                    if st.st_size > self.max_file_bytes:
                        continue
                    if bytes_scanned + st.st_size > self.grep_max_bytes and files_scanned > 0:
                        truncated = True
                        break
                    found = self._grep_literal_matches(
                        file_fd,
                        conv_rel,
                        needle=needle,
                        case_sensitive=case_sensitive,
                        context_lines=context_lines,
                        max_matches=max_matches - len(matches),
                        deadline=deadline,
                    )
                finally:
                    os.close(file_fd)
            finally:
                os.close(parent_fd)

            if found is None:
                continue
            file_matches, file_bytes = found
            files_scanned += 1
            bytes_scanned += file_bytes
            matches.extend(file_matches)
            if len(matches) >= max_matches:
                truncated = True
                break

        return matches, files_scanned, bytes_scanned, truncated

    def _grep_literal_matches(
        self,
        fd: int,
        rel_path: str,
        *,
        needle: str,
        case_sensitive: bool,
        context_lines: int,
        max_matches: int,
        deadline: float,
    ) -> tuple[list[dict[str, Any]], int] | None:
        """Stream one file in `_READ_CHUNK` bytes and find `needle` with `str.find`.

        Lines are cut on the same boundaries as `str.splitlines()`; only the
        current line is buffered, so a large file costs one chunk of memory.
        Once `max_matches` is reached the scan stops matching but keeps
        draining the file in chunks, so the tail still passes the whole-file
        text classification before any match is accepted. Returns the matches
        and the bytes read, or None for a file the whole-file reader skips:
        NUL bytes, or bytes that are not UTF-8.
        """
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        bytes_read = 0

        def read_piece() -> bytes:
            nonlocal bytes_read
            # The deadline is checked per read chunk: a single very long line
            # yields nothing until it ends, so the per-line check in the
            # consumer loop cannot bound a slow read on its own.
            if time.monotonic() >= deadline:
                raise WorkspaceStoreError("search_timeout", "grep search timed out")
            chunk = os.read(fd, _READ_CHUNK)
            if not chunk:
                return chunk
            bytes_read += len(chunk)
            if bytes_read > self.max_file_bytes:
                raise WorkspaceStoreError(
                    "file_too_large", f"file exceeds limit {self.max_file_bytes}"
                )
            if b"\x00" in chunk:
                # Same "not text" rule as `_decode_utf8_text`: skip the file.
                raise UnicodeDecodeError("utf-8", chunk, 0, len(chunk), "NUL byte")
            return chunk

        def lines() -> Iterator[str]:
            parts: list[str] = []
            pending_line = False
            pending_cr = False
            while True:
                chunk = read_piece()
                final = not chunk
                piece = decoder.decode(chunk, final=final)
                pos = 0
                length = len(piece)
                if pending_cr:
                    pending_cr = False
                    if length and piece[0] == "\n":
                        pos = 1
                while pos < length:
                    break_match = _LINE_BREAK_RE.search(piece, pos)
                    if break_match is None:
                        parts.append(piece[pos:])
                        pending_line = True
                        break
                    at = break_match.start()
                    segment = piece[pos:at]
                    if segment:
                        parts.append(segment)
                        pending_line = True
                    if piece[at] == "\r":
                        if at + 1 >= length and not final:
                            # A trailing "\r" is undecided until the next chunk.
                            pending_cr = True
                        pos = at + 2 if at + 1 < length and piece[at + 1] == "\n" else at + 1
                    else:
                        pos = at + 1
                    yield "".join(parts)
                    parts = []
                    pending_line = False
                if final:
                    break
            if pending_line:
                yield "".join(parts)

        matches: list[dict[str, Any]] = []
        before: deque[str] = deque(maxlen=context_lines)
        # Matches whose "after" context is still arriving: (entry, lines needed).
        after_open: list[tuple[dict[str, Any], int]] = []
        line_index = 0
        capped = False

        try:
            for line in lines():
                if line_index % 512 == 0 and time.monotonic() >= deadline:
                    raise WorkspaceStoreError("search_timeout", "grep search timed out")
                line_index += 1
                if context_lines > 0:
                    # This line is after-context for the matches above it.
                    still_open: list[tuple[dict[str, Any], int]] = []
                    for entry, needed in after_open:
                        entry["after"].append(line)
                        if needed > 1:
                            still_open.append((entry, needed - 1))
                    after_open = still_open
                if capped:
                    # Stop matching, but keep draining: the file tail must pass
                    # the same NUL/UTF-8 classification as the whole-file
                    # reader, so a non-text tail rejects the whole file.
                    continue
                haystack = line if case_sensitive else line.lower()
                if haystack.find(needle) >= 0:
                    entry: dict[str, Any] = {
                        "path": rel_path,
                        "line": line_index,
                        "text": line,
                    }
                    if context_lines > 0:
                        entry["before"] = list(before)
                        entry["after"] = []
                        after_open.append((entry, context_lines))
                    matches.append(entry)
                    if len(matches) >= max_matches:
                        capped = True
                if context_lines > 0:
                    before.append(line)
        except UnicodeDecodeError:
            return None

        return matches, bytes_read

    def _run_regex_grep_batches(
        self,
        texts: list[tuple[str, str]],
        *,
        pattern: str,
        flags: int,
        context_lines: int,
        max_matches: int,
        deadline: float,
    ) -> tuple[list[dict[str, Any]], bool]:
        if not texts:
            return [], False

        all_matches: list[dict[str, Any]] = []
        truncated = False
        idx = 0
        n = len(texts)

        while idx < n and len(all_matches) < max_matches:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkspaceStoreError("search_timeout", "regex search timed out")

            batch: list[tuple[str, str]] = []
            batch_bytes = 0
            while idx < n and len(batch) < _REGEX_BATCH_MAX_FILES:
                item_bytes = len(texts[idx][1].encode("utf-8"))
                if batch and batch_bytes + item_bytes > _REGEX_BATCH_MAX_BYTES:
                    break
                batch.append(texts[idx])
                batch_bytes += item_bytes
                idx += 1

            payload = json.dumps(
                {
                    "pattern": pattern,
                    "flags": flags,
                    "context_lines": context_lines,
                    "max_matches": max_matches - len(all_matches),
                    "files": batch,
                }
            )
            try:
                proc = subprocess.run(
                    [sys.executable, "-S", "-c", _REGEX_WORKER_SCRIPT],
                    input=payload,
                    text=True,
                    capture_output=True,
                    timeout=remaining,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise WorkspaceStoreError(
                    "search_timeout", "regex search exceeded timeout"
                ) from exc

            if proc.returncode != 0:
                raise WorkspaceStoreError(
                    "workspace_io_error",
                    f"regex worker failed: {proc.stderr.strip() or proc.returncode}",
                )
            result = json.loads(proc.stdout)
            all_matches.extend(result["matches"])
            if result.get("truncated"):
                truncated = True
                break

        return all_matches, truncated

    def delete(
        self, conversation_id: UUID, path: str, *, recursive: bool = False
    ) -> dict[str, Any]:
        """Delete a file or directory (refuses deleting workspace root `.`)."""
        conv_id = _validate_conversation_id(conversation_id)
        parts = _parse_rel_path(path, allow_root=True)
        if not parts:
            raise WorkspaceStoreError("invalid_path", "refusing to delete workspace root '.'")
        _reject_reserved_parts(parts)

        with self._conversation_write_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                try:
                    parent_fd = self._open_dir_rel(conv_fd, parts[:-1], create=False)
                    try:
                        leaf = parts[-1]
                        try:
                            st = os.lstat(leaf, dir_fd=parent_fd)
                        except OSError as exc:
                            raise _map_open_error(exc, f"path not found: {leaf}") from exc

                        if stat.S_ISLNK(st.st_mode):
                            raise WorkspaceStoreError(
                                "symlink_not_allowed", f"symlink not allowed: {leaf}"
                            )
                        if stat.S_ISDIR(st.st_mode):
                            if not recursive:
                                try:
                                    os.rmdir(leaf, dir_fd=parent_fd)
                                except OSError as exc:
                                    raise _map_open_error(
                                        exc, f"failed to remove directory {leaf}"
                                    ) from exc
                            else:
                                dir_fd = os.open(
                                    leaf, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=parent_fd
                                )
                                try:
                                    self._rmtree_fd_children(dir_fd)
                                finally:
                                    os.close(dir_fd)
                                os.rmdir(leaf, dir_fd=parent_fd)
                        elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                            os.unlink(leaf, dir_fd=parent_fd)
                        else:
                            raise WorkspaceStoreError(
                                "not_regular_file", f"cannot delete non-regular entry: {leaf}"
                            )
                    except OSError as exc:
                        raise _map_open_error(exc, f"failed to delete {parts[-1]}") from exc
                    finally:
                        os.close(parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        return {"path": "/".join(parts), "deleted": True}

    def move(
        self,
        conversation_id: UUID,
        src_path: str,
        dst_path: str,
        *,
        overwrite: bool = False,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Move or rename a file or directory safely within the conversation workspace.

        `expected_sha256` is the digest of the destination regular file being
        clobbered: with `overwrite=True` on an existing file it is mandatory,
        and a mismatch raises `edit_conflict` before the destination changes.
        """
        conv_id = _validate_conversation_id(conversation_id)
        src_parts = _parse_rel_path(src_path, allow_root=False)
        dst_parts = _parse_rel_path(dst_path, allow_root=False)

        if len(dst_parts) > len(src_parts) and dst_parts[: len(src_parts)] == src_parts:
            raise WorkspaceStoreError(
                "invalid_path", "cannot move directory into its own subdirectory"
            )
        _reject_reserved_parts(src_parts)
        _reject_reserved_parts(dst_parts)

        with self._conversation_write_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
                try:
                    src_parent_fd = self._open_dir_rel(conv_fd, src_parts[:-1], create=False)
                    try:
                        src_leaf = src_parts[-1]
                        try:
                            src_st = os.lstat(src_leaf, dir_fd=src_parent_fd)
                        except OSError as exc:
                            raise _map_open_error(exc, f"source not found: {src_leaf}") from exc

                        if stat.S_ISLNK(src_st.st_mode):
                            raise WorkspaceStoreError(
                                "symlink_not_allowed", f"symlink not allowed: {src_leaf}"
                            )
                        if not stat.S_ISDIR(src_st.st_mode) and (
                            not stat.S_ISREG(src_st.st_mode) or src_st.st_nlink != 1
                        ):
                            raise WorkspaceStoreError(
                                "not_regular_file", f"unsupported entry type: {src_leaf}"
                            )

                        if src_parts == dst_parts:
                            return {
                                "src_path": "/".join(src_parts),
                                "dst_path": "/".join(dst_parts),
                                "moved": False,
                            }

                        dst_parent_fd = self._open_dir_rel(
                            conv_fd, dst_parts[:-1], create=False
                        )
                        try:
                            dst_leaf = dst_parts[-1]
                            try:
                                dst_st = os.lstat(dst_leaf, dir_fd=dst_parent_fd)
                            except FileNotFoundError:
                                dst_st = None
                            if dst_st is not None:
                                if stat.S_ISLNK(dst_st.st_mode):
                                    raise WorkspaceStoreError(
                                        "symlink_not_allowed",
                                        f"destination is a symlink: {dst_leaf}",
                                    )
                                if not overwrite:
                                    raise WorkspaceStoreError(
                                        "already_exists",
                                        f"destination already exists: {'/'.join(dst_parts)}",
                                    )
                                # The digest only describes a regular file's
                                # bytes: reject it for any other existing
                                # destination before the source/destination
                                # type checks can mask it (review finding).
                                if (
                                    expected_sha256 is not None
                                    and not stat.S_ISREG(dst_st.st_mode)
                                ):
                                    raise WorkspaceStoreError(
                                        "invalid_arguments",
                                        "expected_sha256 applies only to a regular "
                                        f"destination file: {'/'.join(dst_parts)}",
                                    )
                                if stat.S_ISDIR(dst_st.st_mode) and not stat.S_ISDIR(src_st.st_mode):
                                    raise WorkspaceStoreError(
                                        "is_a_directory",
                                        f"cannot overwrite directory with file: {dst_leaf}",
                                    )
                                if not stat.S_ISDIR(dst_st.st_mode) and stat.S_ISDIR(src_st.st_mode):
                                    raise WorkspaceStoreError(
                                        "not_a_directory",
                                        f"cannot overwrite file with directory: {dst_leaf}",
                                    )
                                if stat.S_ISREG(dst_st.st_mode):
                                    # The sandbox writes through the bind mount
                                    # without this lock, so clobbering its bytes
                                    # needs a compare-and-set on the destination.
                                    if expected_sha256 is None:
                                        raise WorkspaceStoreError(
                                            "invalid_arguments",
                                            "expected_sha256 is required to overwrite "
                                            f"destination file: {'/'.join(dst_parts)}",
                                        )
                                    dst_fd, _dst_open_st = self._open_regular_file(
                                        dst_parent_fd, dst_leaf
                                    )
                                    try:
                                        actual_sha256 = self._hash_fd(dst_fd)
                                    finally:
                                        os.close(dst_fd)
                                    if actual_sha256 != expected_sha256:
                                        raise WorkspaceStoreError(
                                            "edit_conflict",
                                            f"sha256 mismatch for {dst_leaf}: expected "
                                            f"{expected_sha256}, got {actual_sha256}",
                                        )

                            try:
                                os.rename(
                                    src_leaf,
                                    dst_leaf,
                                    src_dir_fd=src_parent_fd,
                                    dst_dir_fd=dst_parent_fd,
                                )
                            except OSError as exc:
                                raise _map_open_error(
                                    exc, f"failed to move {src_path} to {dst_path}"
                                ) from exc
                        finally:
                            os.close(dst_parent_fd)
                    finally:
                        os.close(src_parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        return {
            "src_path": "/".join(src_parts),
            "dst_path": "/".join(dst_parts),
            "moved": True,
        }

    @staticmethod
    def _hash_fd(fd: int) -> str:
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()

    def _stream_atomic_write_in_dir(
        self,
        parent_fd: int,
        leaf: str,
        source: BinaryIO,
        *,
        used_bytes: int,
        used_files: int,
        old_size: int,
        is_new: bool,
        expected_sha256: str | None,
        overwrite: bool = True,
    ) -> tuple[int, str]:
        tmp_name = _new_tmp_name()
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | _NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        tmp_fd = -1
        created = False
        digest = hashlib.sha256()
        size = 0
        projected_files = used_files + (1 if is_new else 0)
        if projected_files > self.max_files:
            raise WorkspaceStoreError(
                "quota_exceeded", "conversation workspace quota exceeded"
            )
        try:
            tmp_fd = os.open(tmp_name, flags, 0o600, dir_fd=parent_fd)
            created = True
            while True:
                chunk = source.read(65536)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise TypeError("source stream must yield bytes")
                data = bytes(chunk)
                size += len(data)
                if size > self.max_file_bytes:
                    raise WorkspaceStoreError(
                        "file_too_large",
                        f"content size {size} exceeds max_file_bytes {self.max_file_bytes}",
                    )
                if used_bytes - old_size + size > self.max_bytes:
                    raise WorkspaceStoreError(
                        "quota_exceeded",
                        "conversation workspace quota exceeded",
                    )
                write_all(tmp_fd, data)
                digest.update(data)

            actual_sha256 = digest.hexdigest()
            if expected_sha256 is not None and actual_sha256 != expected_sha256:
                raise WorkspaceStoreError(
                    "workspace_io_error",
                    f"source sha256 mismatch for {leaf}",
                )
            os.fsync(tmp_fd)
            info = os.fstat(tmp_fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size != size
            ):
                raise WorkspaceStoreError(
                    "not_regular_file", f"temporary file is not safe: {leaf}"
                )
            os.close(tmp_fd)
            tmp_fd = -1
            publish_temp(parent_fd, tmp_name, leaf, overwrite=overwrite)
            created = False
            os.fsync(parent_fd)
            return size, actual_sha256
        except PosixStorageError as exc:
            raise _to_workspace_error(exc) from exc
        except OSError as exc:
            raise _map_open_error(exc, f"failed to write {leaf}") from exc
        finally:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            if created:
                try:
                    os.unlink(tmp_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass

    def copy_verified_file(
        self,
        conversation_id: UUID,
        path: str,
        source: BinaryIO | bytes | bytearray | memoryview,
        *,
        expected_sha256: str | None = None,
        overwrite: bool = False,
        create_parents: bool = True,
    ) -> dict[str, Any]:
        """Copy verified binary or text bytes into the workspace safely via O_NOFOLLOW + os.replace."""
        conv_id = _validate_conversation_id(conversation_id)
        parts = _parse_rel_path(path, allow_root=False)
        rel_path = "/".join(parts)
        _reject_reserved_parts(parts)

        with self._conversation_write_lock(conv_id):
            root_fd = self._open_root()
            try:
                conv_fd, _ = self._open_conv_dir(root_fd, conv_id, create=True)
                try:
                    parent_fd = self._open_dir_rel(
                        conv_fd, parts[:-1], create=create_parents
                    )
                    try:
                        leaf = parts[-1]
                        try:
                            os.lstat(leaf, dir_fd=parent_fd)
                            exists = True
                        except FileNotFoundError:
                            exists = False

                        if exists:
                            existing_fd, existing_st = self._open_regular_file(
                                parent_fd, leaf
                            )
                            try:
                                existing_sha256 = self._hash_fd(existing_fd)
                            finally:
                                os.close(existing_fd)
                            if (
                                expected_sha256 is not None
                                and existing_sha256 == expected_sha256
                            ):
                                return {
                                    "path": rel_path,
                                    "bytes_written": existing_st.st_size,
                                    "sha256": existing_sha256,
                                    "created": False,
                                    "unchanged": True,
                                }
                            if not overwrite:
                                raise WorkspaceStoreError(
                                    "already_exists",
                                    f"destination already exists: {rel_path}",
                                )
                            old_size = existing_st.st_size
                            is_new = False
                        else:
                            old_size = 0
                            is_new = True

                        # The walk stops at the entry the projection below first
                        # crosses, so a big tree is not paid for on every copy. A
                        # stream has no incoming size to fold into that threshold,
                        # and its quota check is incremental per chunk in
                        # `_stream_atomic_write_in_dir`, so it keeps the exact walk.
                        raw = (
                            bytes(source)
                            if isinstance(source, (bytes, bytearray, memoryview))
                            else None
                        )
                        used_bytes, used_files = self._walk_usage(
                            conv_fd,
                            stop_after_bytes=(
                                None
                                if raw is None
                                else self.max_bytes + old_size - len(raw)
                            ),
                        )
                        if raw is not None:
                            size = len(raw)
                            if size > self.max_file_bytes:
                                raise WorkspaceStoreError(
                                    "file_too_large",
                                    f"content size {size} exceeds max_file_bytes {self.max_file_bytes}",
                                )
                            projected_bytes = used_bytes - old_size + size
                            projected_files = used_files + (1 if is_new else 0)
                            if (
                                projected_bytes > self.max_bytes
                                or projected_files > self.max_files
                            ):
                                raise WorkspaceStoreError(
                                    "quota_exceeded",
                                    "conversation workspace quota exceeded",
                                )
                            actual_sha256 = hashlib.sha256(raw).hexdigest()
                            if (
                                expected_sha256 is not None
                                and actual_sha256 != expected_sha256
                            ):
                                raise WorkspaceStoreError(
                                    "workspace_io_error",
                                    f"source sha256 mismatch for {rel_path}",
                                )
                            try:
                                atomic_write_bytes(
                                    parent_fd,
                                    leaf,
                                    raw,
                                    mode=0o600,
                                    fsync_parent=True,
                                    overwrite=overwrite,
                                )
                            except PosixStorageError as exc:
                                raise _to_workspace_error(exc) from exc
                        else:
                            size, actual_sha256 = self._stream_atomic_write_in_dir(
                                parent_fd,
                                leaf,
                                source,
                                used_bytes=used_bytes,
                                used_files=used_files,
                                old_size=old_size,
                                is_new=is_new,
                                expected_sha256=expected_sha256,
                                overwrite=overwrite,
                            )
                    finally:
                        os.close(parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)

        return {
            "path": rel_path,
            "bytes_written": size,
            "sha256": actual_sha256,
            "created": is_new,
            "unchanged": False,
        }

    def purge_conversation_dir(self, conversation_id: UUID) -> bool:
        """Safely remove `<root>/<subdir>/<conversation_id>` via dir_fd + O_NOFOLLOW."""
        conv_id = _validate_conversation_id(conversation_id)
        conv_name = str(conv_id)
        # The write lock hosts `.workspace-lock` inside the conversation dir
        # and creates that dir, so probe first: an absent conversation must
        # stay a False return, and an unavailable root must keep raising.
        root_fd = self._open_root()
        try:
            try:
                probe_fd, _ = self._open_conv_dir(root_fd, conv_id, create=False)
            except WorkspaceStoreError as exc:
                if exc.code == "path_not_found":
                    return False
                raise
            os.close(probe_fd)
        finally:
            os.close(root_fd)

        with self._conversation_write_lock(conv_id):
            # The widest destructive operation the workspace has. A bound store
            # first proves this root carries the identity it is configured for:
            # a `WORKSPACE_ROOT` repointed at another installation passes every
            # database-side purge check, so the anchor is the last line.
            if self.storage_id is not None or self.require_storage_id:
                self.verify()
            root_fd = self._open_root()
            base_fd = -1
            try:
                if self._subdir_parts:
                    try:
                        maybe_fd = open_dir_rel(
                            root_fd, self._subdir_parts, create=False, missing_ok=True
                        )
                    except PosixStorageError as exc:
                        raise _to_workspace_error(exc) from exc
                    if maybe_fd is None:
                        return False
                    base_fd = maybe_fd
                else:
                    base_fd = os.dup(root_fd)

                try:
                    st = os.lstat(conv_name, dir_fd=base_fd)
                except FileNotFoundError:
                    return False
                except OSError as exc:
                    raise _map_open_error(exc, f"failed to stat {conv_name}") from exc

                if stat.S_ISLNK(st.st_mode):
                    raise WorkspaceStoreError(
                        "symlink_not_allowed", "conversation dir must not be a symlink"
                    )
                if not stat.S_ISDIR(st.st_mode):
                    raise WorkspaceStoreError(
                        "not_a_directory", "conversation root is not a directory"
                    )

                conv_fd = os.open(
                    conv_name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=base_fd
                )
                try:
                    self._rmtree_fd_children(conv_fd)
                finally:
                    os.close(conv_fd)
                os.rmdir(conv_name, dir_fd=base_fd)
                return True
            except OSError as exc:
                raise _map_open_error(exc, f"failed to purge {conv_name}") from exc
            finally:
                if base_fd >= 0:
                    os.close(base_fd)
                os.close(root_fd)
