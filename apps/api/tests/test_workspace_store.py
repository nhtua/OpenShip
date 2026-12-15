"""Tests for ConversationWorkspaceStore POSIX safety, quotas, search, purge,
unified-root subdir/storage-id behaviour, verified copies, and the unified
LocalArtifactStore anchor layout."""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any, Self
from uuid import UUID, uuid4

import pytest

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from src.openship.workspace.posix import _LOCK_NAME, _TMP_PREFIX
from src.openship.workspace.store import (
    _READ_CHUNK,
    WORKSPACE_ERROR_CODES,
    ConversationWorkspaceStore,
    WorkspaceStoreError,
)


def _make_store(tmp_path: Path, **kwargs) -> ConversationWorkspaceStore:
    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700, exist_ok=True)
    return ConversationWorkspaceStore(root, **kwargs)


def test_verify_and_ensure_conversation_dir(tmp_path: Path) -> None:
    missing_root = tmp_path / "missing"
    store = ConversationWorkspaceStore(missing_root)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.verify()
    assert exc_info.value.code == "workspace_unavailable"

    file_root = tmp_path / "not_a_dir"
    file_root.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceStoreError) as exc_info:
        ConversationWorkspaceStore(file_root).verify()
    assert exc_info.value.code == "workspace_unavailable"

    real_target = tmp_path / "real_target"
    real_target.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_target)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        ConversationWorkspaceStore(sym_root).verify()
    assert exc_info.value.code == "symlink_not_allowed"

    store = _make_store(tmp_path)
    store.verify()
    cid = uuid4()
    conv_dir = store.ensure_conversation_dir(cid)
    assert conv_dir.is_dir()
    assert stat.S_IMODE(conv_dir.stat().st_mode) == 0o700
    assert store.conversation_usage(cid) == (0, 0)


def test_invalid_conversation_id_and_invalid_paths(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.ensure_conversation_dir("not-a-uuid")  # type: ignore[arg-type]
    assert exc_info.value.code == "invalid_conversation_id"

    cid = uuid4()
    for bad in ("", ".", "../escape", "a/../b", "/etc/passwd", "a\\b", "a\x00b", "a//b"):
        with pytest.raises(WorkspaceStoreError) as exc_info:
            store.write_file(cid, bad, "hello")
        assert exc_info.value.code == "invalid_path", f"bad={bad!r}"

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.delete(cid, ".", recursive=True)
    assert exc_info.value.code == "invalid_path"


def test_symlink_escape_blocked_everywhere(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    conv_dir = store.ensure_conversation_dir(cid)

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("top-secret\n", encoding="utf-8")

    (conv_dir / "link_file.txt").symlink_to(outside_file)
    (conv_dir / "link_dir").symlink_to(outside_dir)

    for fn in (
        lambda: store.read_file(cid, "link_file.txt"),
        lambda: store.read_file(cid, "link_dir/secret.txt"),
        lambda: store.write_file(cid, "link_file.txt", "overwrite"),
        lambda: store.write_file(cid, "link_dir/new.txt", "escape"),
        lambda: store.edit_file(cid, "link_file.txt", old_text="top", new_text="no"),
        lambda: store.mkdir(cid, "link_dir/sub"),
        lambda: store.list_dir(cid, "link_dir"),
        lambda: store.delete(cid, "link_file.txt"),
        lambda: store.move(cid, "link_file.txt", "moved.txt"),
        lambda: store.glob(cid, "*.txt", base_path="link_dir"),
        lambda: store.grep(cid, "top-secret", base_path="link_dir"),
    ):
        with pytest.raises(WorkspaceStoreError) as exc_info:
            fn()
        assert exc_info.value.code == "symlink_not_allowed"

    # Root listing/usage/glob/grep must ignore symlinks and never expose outside content.
    assert store.conversation_usage(cid) == (0, 0)
    assert store.list_dir(cid, ".", depth=3)["entries"] == []
    assert store.glob(cid, "**/*")["matches"] == []
    assert store.grep(cid, "top-secret")["matches"] == []
    assert outside_file.read_text(encoding="utf-8") == "top-secret\n"


def test_fifo_and_hardlink_rejection(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    conv_dir = store.ensure_conversation_dir(cid)

    fifo_path = conv_dir / "pipe"
    os.mkfifo(fifo_path)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.read_file(cid, "pipe")
    assert exc_info.value.code == "not_regular_file"

    outside = tmp_path / "outside.txt"
    outside.write_text("shared\n", encoding="utf-8")
    hardlink = conv_dir / "hardlink.txt"
    os.link(outside, hardlink)

    for fn in (
        lambda: store.read_file(cid, "hardlink.txt"),
        lambda: store.write_file(cid, "hardlink.txt", "pwn"),
        lambda: store.edit_file(cid, "hardlink.txt", old_text="shared", new_text="pwn"),
        lambda: store.move(cid, "hardlink.txt", "other.txt"),
    ):
        with pytest.raises(WorkspaceStoreError) as exc_info:
            fn()
        assert exc_info.value.code == "not_regular_file"

    assert store.conversation_usage(cid) == (0, 0)
    assert store.grep(cid, "shared")["matches"] == []
    assert outside.read_text(encoding="utf-8") == "shared\n"


def test_write_read_cas_and_binary_refusal(tmp_path: Path) -> None:
    store = _make_store(tmp_path, max_file_bytes=200)
    cid = uuid4()

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.write_file(cid, "missing_parent/a.txt", "hi", create_parents=False)
    assert exc_info.value.code == "path_not_found"

    res = store.write_file(cid, "dir/a.txt", "alpha\nbeta\ngamma\n")
    assert res["created"] is True
    sha1 = res["sha256"]

    # Overwrite with matching expected_sha256 succeeds
    res2 = store.write_file(cid, "dir/a.txt", "one\ntwo\nthree\nfour\n", expected_sha256=sha1)
    assert res2["created"] is False
    sha2 = res2["sha256"]
    assert sha2 != sha1

    # Stale expected_sha256 triggers edit_conflict
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.write_file(cid, "dir/a.txt", "conflict", expected_sha256=sha1)
    assert exc_info.value.code == "edit_conflict"

    # Bounded read_file with numbered lines
    read_res = store.read_file(cid, "dir/a.txt", start_line=2, max_lines=2)
    assert read_res["total_lines"] == 4
    assert read_res["start_line"] == 2
    assert read_res["end_line"] == 3
    assert read_res["truncated"] is True
    assert read_res["sha256"] == sha2
    assert read_res["content"] == "2: two\n3: three"

    # Byte-bounded read_file
    byte_limited = store.read_file(cid, "dir/a.txt", start_line=1, max_lines=10, max_bytes=8)
    assert byte_limited["truncated"] is True
    assert len(byte_limited["content"].encode("utf-8")) <= 8

    # File size limit enforcement
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.write_file(cid, "big.txt", "x" * 201)
    assert exc_info.value.code == "file_too_large"

    # Binary NUL and invalid UTF-8 checks
    conv_dir = store.ensure_conversation_dir(cid)
    (conv_dir / "nul.bin").write_bytes(b"abc\x00def")
    (conv_dir / "bad_utf8.bin").write_bytes(b"\xff\xfe\xfd")
    for name in ("nul.bin", "bad_utf8.bin"):
        with pytest.raises(WorkspaceStoreError) as exc_info:
            store.read_file(cid, name)
        assert exc_info.value.code == "binary_file"


def test_read_file_buffers_only_the_requested_window(tmp_path: Path) -> None:
    import gc
    import tracemalloc

    store = _make_store(tmp_path, max_file_bytes=16 * 1024 * 1024)
    cid = uuid4()
    line_count = 200_000
    lines = [f"{i:07d} " + "x" * 55 for i in range(1, line_count + 1)]
    full = ("\n".join(lines) + "\n").encode("utf-8")
    assert len(full) > 12 * 1024 * 1024

    conv_dir = store.ensure_conversation_dir(cid)
    (conv_dir / "large.txt").write_bytes(full)
    expected_sha256 = hashlib.sha256(full).hexdigest()
    del full, lines
    gc.collect()

    tracemalloc.start()
    try:
        result = store.read_file(
            cid, "large.txt", start_line=150_001, max_lines=50, max_bytes=64 * 1024
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # The whole 12 MB file must never be buffered: only the requested window.
    assert peak < 4 * 1024 * 1024
    expected = "\n".join(f"{n}: {n:07d} " + "x" * 55 for n in range(150_001, 150_051))
    assert result["content"] == expected
    assert len(result["content"].encode("utf-8")) <= 64 * 1024
    assert result["path"] == "large.txt"
    assert result["start_line"] == 150_001
    assert result["end_line"] == 150_050
    assert result["total_lines"] == line_count
    assert result["truncated"] is True
    # The digest covers the whole file even though only one window was kept.
    assert result["sha256"] == expected_sha256


def test_read_file_stops_at_the_byte_cap_for_a_wide_window(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    body = "".join(f"{i:03d}-" + "y" * 76 + "\n" for i in range(1, 401))
    store.write_file(cid, "wide.txt", body)

    result = store.read_file(cid, "wide.txt", start_line=1, max_lines=400, max_bytes=4096)

    assert len(result["content"].encode("utf-8")) <= 4096
    assert result["truncated"] is True
    assert result["total_lines"] == 400
    assert result["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()
    rendered = result["content"].split("\n")
    assert rendered[0] == "1: 001-" + "y" * 76
    for line in rendered:
        lineno, _, content = line.partition(": ")
        assert content == f"{int(lineno):03d}-" + "y" * 76


def test_read_file_handles_a_crlf_split_across_read_chunks(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    # The first read chunk ends exactly on the CR of the first CRLF pair.
    text = "a" * 65535 + "\r\n" + "second\r\nthird\n"
    store.write_file(cid, "boundary.txt", text)

    result = store.read_file(cid, "boundary.txt", start_line=2, max_lines=1)

    assert result["content"] == "2: second"
    assert result["start_line"] == 2
    assert result["end_line"] == 2
    assert result["total_lines"] == 3
    assert result["truncated"] is True
    assert result["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_read_file_splits_lines_like_str_splitlines(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    text = "a\r\nb\rc\vd\fe\x1cf\x1dg\x1eh\x85i\u2028j\u2029k\n"
    store.write_file(cid, "mixed.txt", text)
    expected = text.splitlines()

    result = store.read_file(
        cid, "mixed.txt", start_line=1, max_lines=100, max_bytes=64 * 1024
    )

    assert result["total_lines"] == len(expected)
    assert result["content"] == "\n".join(
        f"{offset + 1}: {line}" for offset, line in enumerate(expected)
    )
    assert result["truncated"] is False


def test_edit_file_unique_ambiguous_and_line_range(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    w = store.write_file(cid, "app.py", "a = 1\nb = 2\na = 1\nc = 3\n")

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.edit_file(cid, "app.py", old_text="a = 1", new_text="a = 9")
    assert exc_info.value.code == "edit_ambiguous"

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.edit_file(cid, "app.py", old_text="missing", new_text="x")
    assert exc_info.value.code == "edit_not_found"

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.edit_file(cid, "app.py", old_text="b = 2", new_text="b = 20", expected_sha256="0" * 64)
    assert exc_info.value.code == "edit_conflict"

    e1 = store.edit_file(
        cid, "app.py", old_text="b = 2", new_text="b = 20", expected_sha256=w["sha256"]
    )
    assert "-b = 2" in e1["diff"]
    assert "+b = 20" in e1["diff"]
    assert e1["sha256"] != w["sha256"]

    # Inclusive 1-based line-range replacement
    e2 = store.edit_file(cid, "app.py", start_line=3, end_line=4, new_text="a = 99\nc = 30")
    assert "-a = 1" in e2["diff"]
    assert "+c = 30" in e2["diff"]
    final_read = store.read_file(cid, "app.py")
    assert final_read["content"] == "1: a = 1\n2: b = 20\n3: a = 99\n4: c = 30"

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.edit_file(cid, "app.py", start_line=4, end_line=9, new_text="x")
    assert exc_info.value.code == "edit_not_found"


def test_quota_enforcement(tmp_path: Path) -> None:
    store = _make_store(tmp_path, max_bytes=20, max_files=2)
    cid = uuid4()

    store.write_file(cid, "a.txt", "1234567890")  # 10 bytes, 1 file
    store.write_file(cid, "b.txt", "1234567890")  # 20 bytes, 2 files
    assert store.conversation_usage(cid) == (20, 2)

    # Exceed max_files
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.write_file(cid, "c.txt", "x")
    assert exc_info.value.code == "quota_exceeded"

    # Overwrite within quota succeeds
    store.write_file(cid, "b.txt", "12345")
    assert store.conversation_usage(cid) == (15, 2)

    # Exceed max_bytes via write_file and edit_file
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.write_file(cid, "b.txt", "12345678901")
    assert exc_info.value.code == "quota_exceeded"

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.edit_file(cid, "b.txt", old_text="12345", new_text="12345678901")
    assert exc_info.value.code == "quota_exceeded"


class _CountingScandir:
    """Wrap an `os.scandir` iterator, recording every entry the caller visits."""

    def __init__(self, inner: Any, visited: list[str]) -> None:
        self._inner = inner
        self._visited = visited

    def __enter__(self) -> Self:
        self._inner.__enter__()
        return self

    def __exit__(self, *exc: object) -> Any:
        return self._inner.__exit__(*exc)

    def close(self) -> None:
        self._inner.close()

    def __iter__(self) -> Iterator[Any]:
        for entry in self._inner:
            self._visited.append(entry.name)
            yield entry


def test_quota_check_stops_after_the_first_file_over_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer's quota walk stops at the entry that crosses the limit (review S4).

    A conversation with thousands of files pays for every one of them on every
    write, while the writer only needs to know "over" vs "under". The UI usage
    summary keeps walking the whole tree, so its totals stay exact.
    """
    cid = uuid4()
    # Seed the tree through a store with room to write it; both stores share the
    # same root, which is how the API and the durable worker share a workspace.
    seed = _make_store(tmp_path)
    for name in ("a.txt", "b.txt", "c.txt"):
        seed.write_file(cid, name, "x" * 6_000)  # every file is over half the limit
    store = _make_store(tmp_path, max_bytes=10_000)

    visited: list[str] = []
    real_scandir = os.scandir
    monkeypatch.setattr(
        "src.openship.workspace.store.os.scandir",
        lambda path, *args, **kwargs: _CountingScandir(
            real_scandir(path, *args, **kwargs), visited
        ),
    )

    # The usage summary keeps the full walk, and its figures stay exact.
    assert store.conversation_usage(cid) == (18_000, 3)
    full_tree = len(visited)
    assert full_tree == 4  # 3 files plus the conversation lock file
    visited.clear()

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.write_file(cid, "d.txt", "x")
    assert exc_info.value.code == "quota_exceeded"
    # The walk stopped: it never reached the whole tree.
    assert len(visited) < full_tree

    visited.clear()
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.edit_file(cid, "a.txt", old_text="x" * 6_000, new_text="x" * 6_001)
    assert exc_info.value.code == "quota_exceeded"
    assert len(visited) < full_tree

    visited.clear()
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.copy_verified_file(cid, "d.bin", b"xyz")
    assert exc_info.value.code == "quota_exceeded"
    assert len(visited) < full_tree

    # A stream is measured chunk by chunk, so it keeps the exact walk.
    visited.clear()
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.copy_verified_file(cid, "e.bin", BytesIO(b"xyz"))
    assert exc_info.value.code == "quota_exceeded"
    assert len(visited) == full_tree


def test_mkdir_list_dir_move_and_delete(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()

    assert store.list_dir(cid, ".")["entries"] == []

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.mkdir(cid, "a/b", parents=False)
    assert exc_info.value.code == "path_not_found"

    assert store.mkdir(cid, "a/b", parents=True)["created"] is True
    assert store.mkdir(cid, "a/b", parents=True)["created"] is False

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.mkdir(cid, "a/b", parents=False)
    assert exc_info.value.code == "already_exists"

    store.write_file(cid, "a/b/f1.txt", "one")
    store.write_file(cid, "a/b/f2.txt", "two")
    store.write_file(cid, "a/top.txt", "top")

    page1 = store.list_dir(cid, ".", depth=3, limit=2)
    assert len(page1["entries"]) == 2
    assert page1["truncated"] is True
    page2 = store.list_dir(cid, ".", depth=3, limit=2, cursor=page1["next_cursor"])
    page3 = store.list_dir(cid, ".", depth=3, limit=2, cursor=page2["next_cursor"])
    all_paths = [e["path"] for e in page1["entries"] + page2["entries"] + page3["entries"]]
    assert all_paths == ["a", "a/b", "a/b/f1.txt", "a/b/f2.txt", "a/top.txt"]
    assert page3["truncated"] is False

    # Move + overwrite rules
    store.move(cid, "a/b/f1.txt", "a/f1_moved.txt")
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.move(cid, "a/b/f2.txt", "a/f1_moved.txt", overwrite=False)
    assert exc_info.value.code == "already_exists"
    store.move(
        cid,
        "a/b/f2.txt",
        "a/f1_moved.txt",
        overwrite=True,
        expected_sha256=hashlib.sha256(b"one").hexdigest(),
    )
    assert store.read_file(cid, "a/f1_moved.txt")["content"] == "1: two"

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.move(cid, "a", "a/sub")
    assert exc_info.value.code == "invalid_path"

    # Non-empty dir delete requires recursive=True
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.delete(cid, "a", recursive=False)
    assert exc_info.value.code == "directory_not_empty"
    store.delete(cid, "a", recursive=True)
    assert store.conversation_usage(cid) == (0, 0)


def test_move_overwrite_requires_the_destination_digest(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    store.write_file(cid, "src.txt", "new\n")
    store.write_file(cid, "dst.txt", "old\n")
    conv_dir = store.conversation_dir(cid)

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.move(cid, "src.txt", "dst.txt", overwrite=True)
    assert exc_info.value.code == "invalid_arguments"

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.move(
            cid,
            "src.txt",
            "dst.txt",
            overwrite=True,
            expected_sha256="0" * 64,
        )
    assert exc_info.value.code == "edit_conflict"
    assert (conv_dir / "dst.txt").read_bytes() == b"old\n"
    assert (conv_dir / "src.txt").read_bytes() == b"new\n"


def test_move_overwrite_with_the_matching_digest_replaces_the_target(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    store.write_file(cid, "src.txt", "new\n")
    store.write_file(cid, "dst.txt", "old\n")
    conv_dir = store.conversation_dir(cid)
    digest = hashlib.sha256(b"old\n").hexdigest()

    moved = store.move(
        cid,
        "src.txt",
        "dst.txt",
        overwrite=True,
        expected_sha256=digest,
    )

    assert moved["moved"] is True
    assert not (conv_dir / "src.txt").exists()
    assert (conv_dir / "dst.txt").read_bytes() == b"new\n"


def test_move_rejects_the_digest_for_a_non_regular_destination(
    tmp_path: Path,
) -> None:
    """A digest describes only a regular file's bytes.

    With a regular source and a directory destination, the type check would
    otherwise raise is_a_directory first; the non-regular digest rejection
    must win so the contract is the same wherever expected_sha256 is invalid.
    """
    store = _make_store(tmp_path)
    cid = uuid4()
    store.write_file(cid, "src.txt", "new\n")
    store.mkdir(cid, "dir")

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.move(
            cid,
            "src.txt",
            "dir",
            overwrite=True,
            expected_sha256=hashlib.sha256(b"anything").hexdigest(),
        )
    assert exc_info.value.code == "invalid_arguments"

    # Without a digest the original type-mismatch contract is unchanged.
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.move(cid, "src.txt", "dir", overwrite=True)
    assert exc_info.value.code == "is_a_directory"


def test_glob_and_grep_caps_and_redos_timeout(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path, grep_max_files=3, grep_max_bytes=200, grep_timeout_seconds=0.2
    )
    cid = uuid4()

    store.write_file(cid, "src/a.py", "def alpha():\n    return 'Hello'\n")
    store.write_file(cid, "src/nested/b.py", "def beta():\n    return 'hello world'\n")
    store.write_file(cid, "docs/readme.md", "hello docs\n")
    conv_dir = store.ensure_conversation_dir(cid)
    (conv_dir / "src" / "bin.py").write_bytes(b"\x00\x01\x02")

    g1 = store.glob(cid, "**/*.py")
    assert g1["matches"] == ["src/a.py", "src/bin.py", "src/nested/b.py"]
    assert g1["truncated"] is False

    g2 = store.glob(cid, "*.py", base_path="src", max_results=1)
    assert g2["matches"] == ["src/a.py"]
    assert g2["truncated"] is True

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.glob(cid, "../bad")
    assert exc_info.value.code == "invalid_pattern"

    # Literal grep with file_glob, case_sensitive=False, context_lines=1
    lit = store.grep(
        cid,
        "hello",
        file_glob="*.py",
        fixed_string=True,
        case_sensitive=False,
        context_lines=1,
    )
    assert [m["path"] for m in lit["matches"]] == ["src/a.py", "src/nested/b.py"]
    assert lit["matches"][0]["before"] == ["def alpha():"]

    # Regex grep works for safe patterns
    rx = store.grep(cid, r"def (alpha|beta)\(\):", fixed_string=False)
    assert len(rx["matches"]) == 2

    # Invalid regex rejected
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.grep(cid, r"[unclosed", fixed_string=False)
    assert exc_info.value.code == "invalid_pattern"

    # ReDoS pattern hits search_timeout without hanging
    store.write_file(cid, "evil.txt", ("a" * 35) + "!\n")
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.grep(cid, r"^(a+)+$", base_path="evil.txt", fixed_string=False)
    assert exc_info.value.code == "search_timeout"

    # File cap enforcement in grep
    for idx in range(5):
        store.write_file(cid, f"many/f{idx}.txt", f"needle {idx}\n")
    capped = store.grep(cid, "needle", base_path="many")
    assert capped["files_scanned"] == 3
    assert capped["truncated"] is True


def test_purge_conversation_dir_leaves_symlink_targets_untouched(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    assert store.purge_conversation_dir(cid) is False

    conv_dir = store.ensure_conversation_dir(cid)
    store.write_file(cid, "sub/file.txt", "bye")

    outside_dir = tmp_path / "outside_keep"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("must-survive", encoding="utf-8")

    (conv_dir / "escape_dir").symlink_to(outside_dir)
    (conv_dir / "sub" / "escape_file").symlink_to(outside_file)

    assert store.purge_conversation_dir(cid) is True
    assert not conv_dir.exists()
    assert outside_file.read_text(encoding="utf-8") == "must-survive"
    assert store.purge_conversation_dir(cid) is False


def test_concurrent_writes_per_conversation_lock(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()

    def write_worker(idx: int) -> None:
        store.write_file(cid, f"w/{idx}.txt", f"payload-{idx}\n")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write_worker, range(24)))

    total_bytes, file_count = store.conversation_usage(cid)
    assert file_count == 24
    assert total_bytes > 0
    assert len(WORKSPACE_ERROR_CODES) == 19


def _cross_process_write(root: str, cid: str, index: int) -> None:
    """Child-process writer: builds its own store, as the API, worker, and
    sync consumer each do per process."""
    ConversationWorkspaceStore(Path(root)).write_file(
        UUID(cid), f"notes/{index}.md", "x" * 4096
    )


def test_concurrent_processes_writing_one_conversation_do_not_drift(
    tmp_path: Path,
) -> None:
    """Review C1: serialized writers are processes, not just threads."""
    store = _make_store(tmp_path, max_files=100, max_bytes=1_000_000)
    cid = uuid4()

    with ProcessPoolExecutor(max_workers=8) as pool:
        list(
            pool.map(
                _cross_process_write,
                [str(store.root)] * 8,
                [str(cid)] * 8,
                list(range(8)),
            )
        )

    used_bytes, file_count = store.conversation_usage(cid)
    assert file_count == 8
    assert used_bytes == 8 * 4096
    leftovers = [
        entry.name
        for entry in store.conversation_dir(cid).rglob("*")
        if entry.name.startswith(_TMP_PREFIX)
    ]
    assert leftovers == []


def _wait_for_second_fd_on(path: Path, timeout: float = 10.0) -> None:
    """Wait until this process holds two fds on ``path``.

    The main thread's own fd plus the writer thread's: that proves the writer
    opened the lock file and is about to block on the flock the main thread
    holds. Polling real state (not sleeps) keeps the interleaving
    deterministic — the writer cannot acquire while the external LOCK_EX is
    held on that inode, so the purge race below is exercised every run.
    """
    target = str(path)
    deadline = time.monotonic() + timeout
    while True:
        count = 0
        try:
            fd_entries = list(Path("/proc/self/fd").iterdir())
        except OSError:
            fd_entries = []
        for fd_path in fd_entries:
            try:
                if os.readlink(fd_path) == target:
                    count += 1
            except OSError:
                continue
        if count >= 2:
            return
        if time.monotonic() > deadline:
            pytest.fail(f"writer never opened {target}")
        time.sleep(0.01)


def test_write_file_succeeds_when_the_held_lock_inode_is_purged(
    tmp_path: Path,
) -> None:
    """Regression guard: passes pre-fix because the write recreates the
    conversation; the RED proof of the revalidation fix is
    test_write_lock_revalidates_after_the_lock_inode_is_purged below."""
    store = _make_store(tmp_path)
    cid = uuid4()
    store.write_file(cid, "seed.txt", "seed\n")
    conv_dir = store.conversation_dir(cid)
    lock_path = conv_dir / _LOCK_NAME

    held_fd = os.open(lock_path, os.O_RDWR)
    fcntl.flock(held_fd, fcntl.LOCK_EX)
    done = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            store.write_file(cid, "after.txt", "payload\n")
        except Exception as exc:  # noqa: BLE001 - surface writer failures on the main thread.
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        _wait_for_second_fd_on(lock_path)
        # Simulate purge_conversation_dir: unlink the children (including the
        # lock file the writer is blocked on), then rmdir the conversation
        # dir, then release the external flock so the writer wakes.
        os.unlink(lock_path)
        for entry in os.scandir(conv_dir):
            os.unlink(entry.path)
        os.rmdir(conv_dir)
        fcntl.flock(held_fd, fcntl.LOCK_UN)
        os.close(held_fd)
        held_fd = -1
        assert done.wait(timeout=10), "writer never finished"
        assert not errors, f"writer failed across the purge race: {errors}"
        assert store.read_file(cid, "after.txt")["content"] == "1: payload"
    finally:
        if held_fd >= 0:
            os.close(held_fd)
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_write_lock_revalidates_after_the_lock_inode_is_purged(
    tmp_path: Path,
) -> None:
    """Review defect: a writer blocked on flock against inode I wakes after
    purge unlinked `.workspace-lock` and rmdirs the conversation dir. Holding
    the dead-inode lock silently breaks serialization, so the lock must
    revalidate the inode after acquisition and retry onto a live one."""
    store = _make_store(tmp_path)
    cid = uuid4()
    store.write_file(cid, "seed.txt", "seed\n")
    conv_dir = store.conversation_dir(cid)
    lock_path = conv_dir / _LOCK_NAME

    held_fd = os.open(lock_path, os.O_RDWR)
    fcntl.flock(held_fd, fcntl.LOCK_EX)
    acquired = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            with store._conversation_write_lock(cid):
                acquired.set()
                release.wait(timeout=10)
        except Exception as exc:  # noqa: BLE001 - surface writer failures on the main thread.
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        _wait_for_second_fd_on(lock_path)
        # The writer cannot have acquired yet: it must flock the same inode
        # the external fd holds LOCK_EX on.
        assert not acquired.is_set()
        # Simulate purge_conversation_dir's unlink + rmdir, then release.
        os.unlink(lock_path)
        for entry in os.scandir(conv_dir):
            os.unlink(entry.path)
        os.rmdir(conv_dir)
        fcntl.flock(held_fd, fcntl.LOCK_UN)
        os.close(held_fd)
        held_fd = -1
        assert acquired.wait(timeout=10), "writer never re-acquired after the purge"
        assert not errors, f"writer failed across the purge race: {errors}"
        # The writer must now hold a LIVE inode: the lock path exists again
        # and is exclusively locked, so a non-blocking external flock is
        # refused. Pre-fix the writer sits on the dead inode and the purged
        # dir is gone, so the probe raises FileNotFoundError instead.
        probe_fd = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)
    finally:
        if held_fd >= 0:
            os.close(held_fd)
        release.set()
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_quota_walk_and_listings_ignore_the_lock_file(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    store.write_file(cid, "notes/a.txt", "hello\n")

    lock_path = store.conversation_dir(cid) / _LOCK_NAME
    assert lock_path.is_file()
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

    used_bytes, file_count = store.conversation_usage(cid)
    assert file_count == 1
    assert used_bytes == len(b"hello\n")

    entries = store.list_dir(cid, ".")["entries"]
    assert [entry["name"] for entry in entries] == ["notes"]


def test_the_lock_name_is_not_a_writable_path(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()

    for path in (_LOCK_NAME, f"sub/{_LOCK_NAME}", ".openship-tmp-42-abc"):
        with pytest.raises(WorkspaceStoreError) as exc_info:
            store.write_file(cid, path, "x")
        assert exc_info.value.code == "invalid_path", f"path={path!r}"

    # The rejection covers every mutating door, not just write_file.
    for fn in (
        lambda: store.edit_file(cid, _LOCK_NAME, old_text="a", new_text="b"),
        lambda: store.mkdir(cid, _LOCK_NAME),
        lambda: store.delete(cid, _LOCK_NAME),
        lambda: store.move(cid, _LOCK_NAME, "elsewhere.txt"),
        lambda: store.move(cid, "elsewhere.txt", _LOCK_NAME),
        lambda: store.copy_verified_file(cid, _LOCK_NAME, b"x"),
    ):
        with pytest.raises(WorkspaceStoreError) as exc_info:
            fn()
        assert exc_info.value.code == "invalid_path"


def test_grep_and_glob_skip_the_lock_file(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    store.write_file(cid, "notes/a.txt", "needle here\n")

    # The writer's lock file exists in the conversation dir ...
    assert (store.conversation_dir(cid) / _LOCK_NAME).is_file()
    # ... but stays invisible to glob, grep, and explicit matches.
    assert _LOCK_NAME not in store.glob(cid, "**/*")["matches"]
    assert store.glob(cid, _LOCK_NAME)["matches"] == []
    scanned = store.grep(cid, "needle")
    assert scanned["files_scanned"] == 1
    assert [match["path"] for match in scanned["matches"]] == ["notes/a.txt"]


def test_fixed_string_grep_runs_without_a_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _explode(*args, **kwargs) -> None:
        raise AssertionError("literal grep must not spawn a child process")

    # The literal search is the common agent search: it runs in the API process.
    monkeypatch.setattr(subprocess, "Popen", _explode)

    store = _make_store(tmp_path)
    cid = uuid4()
    hits = {"f007.txt", "f200.txt", "f499.txt"}
    body = "header {idx}\nneedle {idx}\nfooter\n"
    for idx in range(500):
        name = f"f{idx:03d}.txt"
        text = body.format(idx=idx)
        if name not in hits:
            text = text.replace("needle", "n33dle")
        store.write_file(cid, f"tree/{name}", text)

    result = store.grep(cid, "needle")

    assert set(result) == {
        "base_path",
        "pattern",
        "matches",
        "files_scanned",
        "bytes_scanned",
        "truncated",
    }
    assert [match["path"] for match in result["matches"]] == [
        f"tree/{name}" for name in sorted(hits)
    ]
    assert [match["line"] for match in result["matches"]] == [2, 2, 2]
    assert result["matches"][0]["text"] == "needle 7"
    assert result["files_scanned"] == 500
    assert result["bytes_scanned"] == sum(
        len(body.format(idx=idx)) for idx in range(500)
    )
    assert result["truncated"] is False


def test_grep_stops_at_max_matches(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    bodies = [f"match line {idx}\n" for idx in range(100)]
    for idx, body in enumerate(bodies):
        store.write_file(cid, f"hits/f{idx:03d}.txt", body)

    result = store.grep(cid, "match line", max_matches=5)

    assert [match["path"] for match in result["matches"]] == [
        f"hits/f{idx:03d}.txt" for idx in range(5)
    ]
    assert result["truncated"] is True
    # The cap is the end of the search: the 95 files after the fifth match
    # are never opened, so the scan counters report what the search really did.
    assert result["files_scanned"] == 5
    assert result["bytes_scanned"] == sum(len(text) for text in bodies[:5])


@pytest.mark.parametrize(
    ("tail", "context_lines"),
    [
        (b"\x00\x01\x02 binary tail", 0),
        (b"\x00\x01\x02 binary tail", 1),
        (b"\xc3\x28 not utf-8", 0),
        (b"\xc3\x28 not utf-8", 1),
    ],
    ids=[
        "nul-no-context",
        "nul-with-context",
        "bad-utf8-no-context",
        "bad-utf8-with-context",
    ],
)
def test_literal_grep_classifies_whole_file_before_reporting_matches(
    tmp_path: Path, tail: bytes, context_lines: int
) -> None:
    """The match cap must not outrun the whole-file text classification.

    A file whose first read chunk holds the needle but whose tail carries a
    NUL byte or invalid UTF-8 is not text: the literal scan must reject it
    exactly like the whole-file regex collector, even though the cap was
    already satisfied by its first line.
    """
    store = _make_store(tmp_path)
    cid = uuid4()
    conv_dir = store.ensure_conversation_dir(cid)

    # The needle sits in the first 64 KiB chunk; the padding pushes the tail
    # into a later chunk, so an early exit would never look at it.
    pad = "a" * 100 + "\n"
    body = ("needle\n" + pad * (_READ_CHUNK // len(pad) + 1)).encode("utf-8")
    assert len(body) > _READ_CHUNK

    (conv_dir / "bad.txt").write_bytes(body + tail)
    (conv_dir / "good.txt").write_bytes(body)

    result = store.grep(cid, "needle", context_lines=context_lines, max_matches=1)

    # "bad.txt" sorts first: it must be skipped, leaving "good.txt" as the
    # single match; a skipped file is not counted as scanned.
    assert [match["path"] for match in result["matches"]] == ["good.txt"]
    assert result["files_scanned"] == 1
    assert result["truncated"] is True

    # Regex mode reads whole files and has always skipped the bad tail.
    rx = store.grep(cid, "needle", fixed_string=False, max_matches=1)
    assert [match["path"] for match in rx["matches"]] == ["good.txt"]
    assert rx["files_scanned"] == 1


def test_literal_grep_deadline_fires_between_read_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grep deadline must bound slow chunked reads, not only line yields.

    A single very long line yields nothing until it ends, so the every-512-
    line check cannot fire during the reads. A fake clock that advances only
    when a chunk is actually read proves the timeout stops the scan between
    chunks instead of after the last one.
    """
    store = _make_store(tmp_path, grep_timeout_seconds=2.0)
    cid = uuid4()
    conv_dir = store.ensure_conversation_dir(cid)
    total_chunks = 10
    (conv_dir / "huge.txt").write_bytes(b"x" * (total_chunks * _READ_CHUNK))

    class FakeClock:
        """monotonic() advances only inside the patched os.read below."""

        def __init__(self) -> None:
            self.now = 0.0

        def monotonic(self) -> float:
            return self.now

    clock = FakeClock()
    real_read = os.read
    state = {"chunks_read": 0}

    def advancing_read(fd: int, size: int) -> bytes:
        data = real_read(fd, size)
        if data:
            state["chunks_read"] += 1
            clock.now += 1.0
        return data

    monkeypatch.setattr("src.openship.workspace.store.time", clock)
    monkeypatch.setattr("src.openship.workspace.store.os.read", advancing_read)

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.grep(cid, "needle")

    assert exc_info.value.code == "search_timeout"
    # The deadline is 2.0 fake seconds and every chunk burns one: the scan
    # must stop after about two chunks, not read all ten and only notice at
    # the final line yield.
    assert state["chunks_read"] <= 3


def test_subdir_parameter_layout(tmp_path: Path) -> None:
    root = tmp_path / "unified-root"
    root.mkdir()
    cid = uuid4()

    # Default subdir is "workspaces": conversation trees live one level down.
    default_store = ConversationWorkspaceStore(root)
    assert default_store.subdir == "workspaces"
    default_dir = default_store.ensure_conversation_dir(cid)
    assert default_dir == root / "workspaces" / str(cid)
    assert default_dir.is_dir()
    default_store.write_file(cid, "notes/a.txt", "default\n")
    assert (default_dir / "notes" / "a.txt").read_text(encoding="utf-8") == "default\n"
    assert default_store.read_file(cid, "notes/a.txt")["content"] == "1: default"

    # A custom subdir is honored for both writes and reads.
    custom_store = ConversationWorkspaceStore(root, subdir="team-a")
    custom_dir = custom_store.ensure_conversation_dir(cid)
    assert custom_dir == root / "team-a" / str(cid)
    custom_store.write_file(cid, "notes/a.txt", "custom\n")
    assert custom_store.read_file(cid, "notes/a.txt")["content"] == "1: custom"

    # Subdirs are isolated: a third subdir sees an empty tree for the same id.
    empty_store = ConversationWorkspaceStore(root, subdir="team-b")
    empty_store.ensure_conversation_dir(cid)
    assert empty_store.list_dir(cid, ".")["entries"] == []

    # subdir="" and "." both mean "conversation dirs sit directly at the root".
    for flat in ("", "."):
        flat_store = ConversationWorkspaceStore(root, subdir=flat)
        flat_dir = flat_store.ensure_conversation_dir(cid)
        assert flat_dir == root / str(cid)
        assert flat_dir.is_dir()
    flat_store.write_file(cid, "flat.txt", "flat\n")
    dot_store = ConversationWorkspaceStore(root, subdir=".")
    assert dot_store.read_file(cid, "flat.txt")["content"] == "1: flat"

    # Traversal/absolute/backslash subdirs are refused at construction.
    for bad in ("../escape", "/etc", "a\\b", ".."):
        with pytest.raises(WorkspaceStoreError) as exc_info:
            ConversationWorkspaceStore(root, subdir=bad)
        assert exc_info.value.code == "invalid_path", f"subdir={bad!r}"


def test_storage_id_anchor_enforcement(tmp_path: Path) -> None:
    root = tmp_path / "anchor"
    root.mkdir()
    cid = uuid4()
    identity = uuid4()

    # Without a marker, a store that requires (or is bound to) an identity
    # refuses to verify.
    strict = ConversationWorkspaceStore(root, require_storage_id=True)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        strict.verify()
    assert exc_info.value.code == "workspace_unavailable"

    bound = ConversationWorkspaceStore(root, storage_id=identity)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        bound.verify()
    assert exc_info.value.code == "workspace_unavailable"

    # A wrong marker is rejected ...
    (root / ".storage-id").write_text(f"{uuid4()}\n", encoding="ascii")
    with pytest.raises(WorkspaceStoreError) as exc_info:
        bound.verify()
    assert exc_info.value.code == "workspace_unavailable"

    # ... while the matching marker verifies and allows normal operation.
    (root / ".storage-id").write_text(f"{identity}\n", encoding="ascii")
    bound.verify()
    strict.verify()  # require_storage_id only needs a *valid* marker present
    bound.write_file(cid, "ok.txt", "fine\n")
    assert bound.read_file(cid, "ok.txt")["content"] == "1: fine"

    # A symlinked marker is never followed.
    sym_root = tmp_path / "symlink-anchor"
    sym_root.mkdir()
    real_marker = tmp_path / "real-marker.txt"
    real_marker.write_text(f"{identity}\n", encoding="ascii")
    (sym_root / ".storage-id").symlink_to(real_marker)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        ConversationWorkspaceStore(sym_root, storage_id=identity).verify()
    assert exc_info.value.code == "symlink_not_allowed"

    # An unbound store stays lenient: no marker required (legacy behaviour).
    legacy_root = tmp_path / "legacy-root"
    legacy_root.mkdir()
    ConversationWorkspaceStore(legacy_root).verify()


def test_purge_conversation_dir_refuses_a_root_with_the_wrong_identity(tmp_path: Path) -> None:
    """The dir wipe is gated on the identity the store is bound to.

    A `WORKSPACE_ROOT` repointed at another installation's tree clears every
    database-side check a purge makes, so the destructive path has to refuse on
    the anchor itself: bound store, foreign marker, no wipe.
    """
    root = tmp_path / "foreign-install"
    root.mkdir()
    marker = uuid4()
    (root / ".storage-id").write_text(f"{marker}\n", encoding="ascii")
    cid = uuid4()
    store = ConversationWorkspaceStore(root, storage_id=uuid4())
    store.write_file(cid, "notes.txt", "keep me\n")

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.purge_conversation_dir(cid)
    assert exc_info.value.code == "workspace_unavailable"
    notes = root / "workspaces" / str(cid) / "notes.txt"
    assert notes.read_text(encoding="ascii") == "keep me\n"

    # The matching marker lets the same purge through.
    ConversationWorkspaceStore(root, storage_id=marker).purge_conversation_dir(cid)
    assert not notes.exists()


def test_unified_anchor_shares_storage_id_with_workspace_store(tmp_path: Path) -> None:
    anchor = tmp_path / "unified-root"
    identity = uuid4()
    artifact_store = LocalArtifactStore(
        anchor / "artifacts", identity, anchor_root=anchor
    )
    artifact_store.initialize()
    assert (anchor / ".storage-id").read_text(encoding="ascii").strip() == str(identity)

    # The workspace store bound to the same anchor verifies against its marker.
    ConversationWorkspaceStore(anchor, storage_id=identity).verify()
    # A different identity is refused.
    with pytest.raises(WorkspaceStoreError) as exc_info:
        ConversationWorkspaceStore(anchor, storage_id=uuid4()).verify()
    assert exc_info.value.code == "workspace_unavailable"


def test_copy_verified_file_no_clobber_survives_a_mid_copy_destination_create(
    tmp_path: Path, monkeypatch
) -> None:
    """``overwrite=False`` must stay no-clobber when a leaf lands after the check.

    The api and the worker share the workspace tree with process-local locks
    only, so the absence check is a race window. Publishing must fail
    atomically with ``already_exists`` and never replace the other writer's file.
    """
    store = _make_store(tmp_path)
    cid = uuid4()
    conv_dir = store.ensure_conversation_dir(cid)
    winner = b"written by the other writer\n"
    payload = b"upload copy\n"
    digest = hashlib.sha256(payload).hexdigest()
    (conv_dir / "race.bin").write_bytes(winner)

    # Simulate the competing writer: the leaf exists, but the store's
    # existence check is served the pre-race answer.
    real_lstat = os.lstat
    hide = {"once": True}

    def lstat_hiding_the_leaf(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and path == "race.bin" and hide["once"]:
            hide["once"] = False
            raise FileNotFoundError
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("src.openship.workspace.store.os.lstat", lstat_hiding_the_leaf)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.copy_verified_file(cid, "race.bin", payload, expected_sha256=digest)
    monkeypatch.undo()

    assert exc_info.value.code == "already_exists"
    dest = conv_dir / "race.bin"
    assert dest.read_bytes() == winner
    assert dest.stat().st_nlink == 1
    # No temporary publish debris is left behind; the conversation lock file
    # is store-owned infrastructure, not debris.
    leftovers = [
        p.name for p in conv_dir.iterdir() if p.name not in {"race.bin", _LOCK_NAME}
    ]
    assert leftovers == []

    # The same helper still publishes when the leaf is genuinely free,
    # and still replaces on explicit request.
    fresh = store.copy_verified_file(cid, "fresh.bin", payload, expected_sha256=digest)
    assert fresh["created"] is True
    assert (conv_dir / "fresh.bin").read_bytes() == payload
    assert (conv_dir / "fresh.bin").stat().st_nlink == 1
    replaced = store.copy_verified_file(
        cid, "fresh.bin", winner, overwrite=True
    )
    assert replaced["created"] is False
    assert (conv_dir / "fresh.bin").read_bytes() == winner


def test_copy_verified_file_is_independent_and_digest_checked(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cid = uuid4()
    payload = b"\x00\x01\xffbinary-payload\n"
    digest = hashlib.sha256(payload).hexdigest()
    conv_dir = store.ensure_conversation_dir(cid)

    # Bytes source: verified copy lands as a new regular file.
    result = store.copy_verified_file(cid, "imports/data.bin", payload, expected_sha256=digest)
    assert result["created"] is True
    assert result["unchanged"] is False
    assert result["bytes_written"] == len(payload)
    assert result["sha256"] == digest
    dest = conv_dir / "imports" / "data.bin"
    assert dest.read_bytes() == payload
    # The copy is an independent regular file, never a hardlink.
    assert dest.stat().st_nlink == 1

    # Streaming from a file object is independent too: mutating the source
    # afterwards cannot change the copy.
    source = tmp_path / "source.bin"
    source.write_bytes(payload)
    with source.open("rb") as handle:
        streamed = store.copy_verified_file(
            cid, "imports/stream.bin", handle, expected_sha256=digest
        )
    assert streamed["sha256"] == digest
    dest_stream = conv_dir / "imports" / "stream.bin"
    assert dest_stream.read_bytes() == payload
    assert dest_stream.stat().st_nlink == 1
    assert dest_stream.stat().st_ino != source.stat().st_ino
    source.write_bytes(b"tampered")
    assert dest_stream.read_bytes() == payload

    # Digest mismatch refuses (bytes and stream paths) and leaves no partial file.
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.copy_verified_file(cid, "imports/bad.bin", b"other", expected_sha256="0" * 64)
    assert exc_info.value.code == "workspace_io_error"
    assert not (conv_dir / "imports" / "bad.bin").exists()

    bad_source = tmp_path / "bad-source.bin"
    bad_source.write_bytes(b"other")
    with (
        bad_source.open("rb") as handle,
        pytest.raises(WorkspaceStoreError) as exc_info,
    ):
        store.copy_verified_file(
            cid, "imports/bad2.bin", handle, expected_sha256="0" * 64
        )
    assert exc_info.value.code == "workspace_io_error"
    assert not (conv_dir / "imports" / "bad2.bin").exists()

    # Overwrite rules: refused by default, explicit replacement when allowed.
    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.copy_verified_file(cid, "imports/data.bin", b"replacement")
    assert exc_info.value.code == "already_exists"

    replaced = store.copy_verified_file(
        cid, "imports/data.bin", b"replacement", overwrite=True
    )
    assert replaced["created"] is False
    assert replaced["unchanged"] is False
    assert dest.read_bytes() == b"replacement"

    # Idempotent replay: a matching expected digest is a verified no-op.
    replay = store.copy_verified_file(
        cid,
        "imports/data.bin",
        b"replacement",
        expected_sha256=hashlib.sha256(b"replacement").hexdigest(),
    )
    assert replay["created"] is False
    assert replay["unchanged"] is True
    assert dest.read_bytes() == b"replacement"

    # A symlinked destination is refused and the target stays untouched.
    sym_root = tmp_path / "sym-dest"
    sym_root.mkdir()
    sym_store = ConversationWorkspaceStore(sym_root)
    sym_cid = uuid4()
    outside = tmp_path / "outside-dest.bin"
    outside.write_bytes(payload)
    sym_dir = sym_store.ensure_conversation_dir(sym_cid)
    (sym_dir / "target.bin").symlink_to(outside)
    with pytest.raises(WorkspaceStoreError) as exc_info:
        sym_store.copy_verified_file(sym_cid, "target.bin", payload, expected_sha256=digest)
    assert exc_info.value.code == "symlink_not_allowed"
    assert outside.read_bytes() == payload

    # Per-file size cap applies to verified copies too.
    capped_root = tmp_path / "capped"
    capped_root.mkdir()
    capped = ConversationWorkspaceStore(capped_root, max_file_bytes=4)
    capped_cid = uuid4()
    with pytest.raises(WorkspaceStoreError) as exc_info:
        capped.copy_verified_file(capped_cid, "big.bin", b"12345")
    assert exc_info.value.code == "file_too_large"
    assert not (capped_root / "workspaces" / str(capped_cid) / "big.bin").exists()


def test_local_artifact_store_unified_anchor_layout(tmp_path: Path) -> None:
    anchor = tmp_path / "unified"
    identity = uuid4()
    store = LocalArtifactStore(anchor / "artifacts", identity, anchor_root=anchor)
    store.initialize()

    # initialize() creates the anchor marker plus both workspaces/ and artifacts/.
    assert (anchor / ".storage-id").read_text(encoding="ascii").strip() == str(identity)
    assert (anchor / "workspaces").is_dir()
    assert (anchor / "artifacts").is_dir()
    assert store.anchor_root == anchor
    assert store.root == anchor / "artifacts"
    # The marker lives on the anchor, not inside the artifact root.
    assert not (store.root / ".storage-id").exists()

    # Re-initializing is idempotent and keeps the same identity.
    store.initialize()
    assert (anchor / ".storage-id").read_text(encoding="ascii").strip() == str(identity)

    # Published blobs land under artifacts/, keyed by relative_storage_key,
    # and never under the workspaces/ sibling.
    project_id, conversation_id, artifact_id = uuid4(), uuid4(), uuid4()
    body = b"registered bytes"
    ref = ArtifactRef(
        id=artifact_id,
        sha256=hashlib.sha256(body).hexdigest(),
        size_bytes=len(body),
        media_type="text/plain",
    )
    staged = store.stage(
        artifact_id, [body], ref, project_id=project_id, conversation_id=conversation_id
    )
    key = (
        f"projects/{project_id}/conversations/{conversation_id}/"
        f"artifacts/{artifact_id}/content"
    )
    store.publish_file(staged, key)
    assert (store.root / key).read_bytes() == body
    assert not (anchor / "workspaces" / "projects").exists()

    # A different identity on the same anchor is refused.
    other = LocalArtifactStore(anchor / "artifacts", uuid4(), anchor_root=anchor)
    with pytest.raises(ArtifactStorageError) as exc_info:
        other.initialize()
    assert "identity does not match" in str(exc_info.value)

    # A non-empty anchor without its marker is refused ...
    stray_anchor = tmp_path / "stray"
    stray_anchor.mkdir()
    (stray_anchor / "junk.txt").write_text("x", encoding="utf-8")
    stray = LocalArtifactStore(
        stray_anchor / "artifacts", uuid4(), anchor_root=stray_anchor
    )
    with pytest.raises(ArtifactStorageError):
        stray.initialize()

    # ... but a pre-created EMPTY workspaces/ subdir is accepted.
    pre_anchor = tmp_path / "pre"
    (pre_anchor / "workspaces").mkdir(parents=True)
    pre = LocalArtifactStore(pre_anchor / "artifacts", uuid4(), anchor_root=pre_anchor)
    pre.initialize()
    assert (pre_anchor / ".storage-id").exists()
    assert (pre_anchor / "artifacts").is_dir()


def test_local_artifact_store_legacy_mode_without_anchor(tmp_path: Path) -> None:
    legacy_root = tmp_path / "legacy-artifacts"
    identity = uuid4()
    store = LocalArtifactStore(legacy_root, identity)
    assert store.anchor_root == store.root
    store.initialize()

    # Legacy layout: marker inside the root, no workspaces/ sibling created.
    assert (legacy_root / ".storage-id").read_text(encoding="ascii").strip() == str(identity)
    assert not (legacy_root / "workspaces").exists()
    store.verify()
    store.initialize()  # idempotent under the same identity

    # A non-empty root without a marker is still refused.
    dirty_root = tmp_path / "dirty-artifacts"
    dirty_root.mkdir()
    (dirty_root / "stray.bin").write_bytes(b"x")
    with pytest.raises(ArtifactStorageError):
        LocalArtifactStore(dirty_root, uuid4()).initialize()
