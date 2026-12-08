"""Tests for ConversationWorkspaceStore POSIX safety, quotas, search, and purge."""

from __future__ import annotations

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from src.openship.workspace.store import (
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
    store.move(cid, "a/b/f2.txt", "a/f1_moved.txt", overwrite=True)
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
