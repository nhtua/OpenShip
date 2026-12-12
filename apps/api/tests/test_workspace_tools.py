"""Tests for bounded conversation POSIX workspace tools."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import os
import time
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from src.openship.auth.models import User
from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ExecutionConfig,
    ToolInvocationContext,
    canonical_json,
)
from src.openship.chat.models import Conversation
from src.openship.providers.control import InvocationControl
from src.openship.workspace.models import ConversationWorkspace, Project
from src.openship.workspace.schemas import (
    WorkspaceDeleteArguments,
    WorkspaceEditFileArguments,
    WorkspaceGlobArguments,
    WorkspaceGrepArguments,
    WorkspaceListDirArguments,
    WorkspaceMkdirArguments,
    WorkspaceMoveArguments,
    WorkspaceReadFileArguments,
    WorkspaceWriteFileArguments,
)
from src.openship.workspace.store import ConversationWorkspaceStore
from src.openship.workspace.tools import (
    WorkspaceToolError,
    workspace_delete,
    workspace_edit_file,
    workspace_glob,
    workspace_grep,
    workspace_list_dir,
    workspace_mkdir,
    workspace_move,
    workspace_read_file,
    workspace_write_file,
)
from tests.conftest import TestSessionLocal


def _conversation(db):
    suffix = uuid.uuid4().hex
    user = User(
        username=f"ws_{suffix[:10]}",
        email=f"ws_{suffix}@example.test",
        password_hash="fixture-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Workspace fixture")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="Workspace fixture"
    )
    db.add(conversation)
    db.flush()
    return user, project, conversation


def _context(user, project, conversation, store, *, action="execute_tool"):
    return ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=user.id,
            project_id=project.id,
            conversation_id=conversation.id,
            action=action,
            target_id=str(uuid.uuid4()),
        ),
        execution=ExecutionConfig(graph_kind="chat", graph_version=2),
        credential_resolver=lambda _name: None,
        workspace_store=store,
        session_factory=TestSessionLocal,
    )


def test_workspace_argument_schemas_are_strict_and_bounded():
    with pytest.raises(ValidationError):
        WorkspaceListDirArguments(limit=True)
    with pytest.raises(ValidationError):
        WorkspaceListDirArguments(limit=501)
    with pytest.raises(ValidationError):
        WorkspaceReadFileArguments(path="a.txt", max_bytes=16385)
    with pytest.raises(ValidationError):
        WorkspaceReadFileArguments(path="a.txt", start_line=0, extra="bad")
    with pytest.raises(ValidationError):
        WorkspaceGlobArguments(pattern="*.py", max_results=501)
    with pytest.raises(ValidationError):
        WorkspaceGrepArguments(pattern="foo", context_lines=6)
    with pytest.raises(ValidationError):
        WorkspaceMkdirArguments(path="dir", parents="yes")
    with pytest.raises(ValidationError):
        WorkspaceWriteFileArguments(path="a.txt", content="hi", expected_sha256="bad")
    with pytest.raises(ValidationError):
        WorkspaceEditFileArguments(path="a.txt", new_text="x")
    with pytest.raises(ValidationError):
        WorkspaceEditFileArguments(path="a.txt", old_text="a", start_line=1, new_text="b")
    with pytest.raises(ValidationError):
        WorkspaceEditFileArguments(path="a.txt", start_line=1)
    with pytest.raises(ValidationError):
        WorkspaceDeleteArguments(path="a.txt", recursive=1)
    with pytest.raises(ValidationError):
        WorkspaceMoveArguments(src_path="a", dst_path="b", overwrite="no")
    with pytest.raises(ValidationError):
        WorkspaceMoveArguments(
            src_path="a", dst_path="b", overwrite=True, expected_sha256="bad"
        )


@pytest.mark.asyncio
async def test_workspace_crud_search_and_pagination(tmp_path):
    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        empty = await workspace_list_dir(WorkspaceListDirArguments(), ctx, ctrl)
        assert empty.path == "."
        assert empty.entries == ()
        assert empty.truncated is False
        assert empty.next_cursor is None

        mk = await workspace_mkdir(WorkspaceMkdirArguments(path="src/pkg"), ctx, ctrl)
        assert mk.path == "src/pkg"
        assert mk.created is True

        wr = await workspace_write_file(
            WorkspaceWriteFileArguments(
                path="src/pkg/app.py",
                content="alpha\nbeta\ngamma\nbeta_two\n",
            ),
            ctx,
            ctrl,
        )
        assert wr.path == "src/pkg/app.py"
        assert wr.created is True

        wr2 = await workspace_write_file(
            WorkspaceWriteFileArguments(path="README.md", content="hello🌙\nworld\n"),
            ctx,
            ctrl,
        )
        assert wr2.created is True

        listed = await workspace_list_dir(
            WorkspaceListDirArguments(depth=3, limit=2), ctx, ctrl
        )
        assert len(listed.entries) == 2
        assert listed.truncated is True
        assert listed.next_cursor is not None

        listed_next = await workspace_list_dir(
            WorkspaceListDirArguments(depth=3, limit=10, cursor=listed.next_cursor),
            ctx,
            ctrl,
        )
        all_paths = [e.path for e in (*listed.entries, *listed_next.entries)]
        assert all_paths == ["README.md", "src", "src/pkg", "src/pkg/app.py"]

        rd = await workspace_read_file(
            WorkspaceReadFileArguments(path="src/pkg/app.py", start_line=2, max_lines=2),
            ctx,
            ctrl,
        )
        assert rd.start_line == 2
        assert rd.end_line == 3
        assert rd.total_lines == 4
        assert rd.truncated is True
        assert rd.sha256 == wr.sha256
        assert rd.content == "2: beta\n3: gamma"

        gl = await workspace_glob(WorkspaceGlobArguments(pattern="**/*.py"), ctx, ctrl)
        assert gl.matches == ("src/pkg/app.py",)
        assert gl.truncated is False

        gr = await workspace_grep(
            WorkspaceGrepArguments(
                pattern="beta",
                file_glob="*.py",
                context_lines=1,
            ),
            ctx,
            ctrl,
        )
        assert gr.files_scanned == 1
        assert len(gr.matches) == 2
        assert gr.matches[0].line == 2
        assert gr.matches[0].before == ("alpha",)
        assert gr.matches[0].after == ("gamma",)

        gr_regex = await workspace_grep(
            WorkspaceGrepArguments(
                pattern=r"^BETA",
                fixed_string=False,
                case_sensitive=False,
            ),
            ctx,
            ctrl,
        )
        assert len(gr_regex.matches) == 2

        ed = await workspace_edit_file(
            WorkspaceEditFileArguments(
                path="src/pkg/app.py",
                old_text="gamma",
                new_text="GAMMA",
                expected_sha256=wr.sha256,
            ),
            ctx,
            ctrl,
        )
        assert ed.previous_sha256 == wr.sha256
        assert "-gamma" in ed.diff
        assert "+GAMMA" in ed.diff

        ed_lines = await workspace_edit_file(
            WorkspaceEditFileArguments(
                path="src/pkg/app.py",
                start_line=1,
                end_line=1,
                new_text="ALPHA",
                expected_sha256=ed.sha256,
            ),
            ctx,
            ctrl,
        )
        assert "-alpha" in ed_lines.diff
        assert "+ALPHA" in ed_lines.diff

        mv = await workspace_move(
            WorkspaceMoveArguments(
                src_path="src/pkg/app.py", dst_path="src/pkg/main.py"
            ),
            ctx,
            ctrl,
        )
        assert mv.moved is True

        dl = await workspace_delete(
            WorkspaceDeleteArguments(path="src", recursive=True), ctx, ctrl
        )
        assert dl.deleted is True

        after = await workspace_list_dir(WorkspaceListDirArguments(depth=3), ctx, ctrl)
        assert [e.path for e in after.entries] == ["README.md"]


@pytest.mark.asyncio
async def test_workspace_tools_enforce_authorization_isolation_and_archive_state(
    tmp_path,
):
    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        other_user, other_project, other_conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        other_ctx = _context(other_user, other_project, other_conversation, store)
        ctrl = InvocationControl()

        await workspace_write_file(
            WorkspaceWriteFileArguments(path="secret.txt", content="mine"),
            ctx,
            ctrl,
        )
        other_list = await workspace_list_dir(WorkspaceListDirArguments(), other_ctx, ctrl)
        assert other_list.entries == ()

        # Cross-user mismatch -> workspace_unavailable
        mismatched = _context(other_user, project, conversation, store)
        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_list_dir(WorkspaceListDirArguments(), mismatched, ctrl)
        assert caught.value.code == "workspace_unavailable"

        # Missing workspace_store or wrong action -> workspace_unavailable
        no_store_ctx = _context(user, project, conversation, None)
        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_read_file(
                WorkspaceReadFileArguments(path="secret.txt"), no_store_ctx, ctrl
            )
        assert caught.value.code == "workspace_unavailable"

        wrong_action_ctx = _context(user, project, conversation, store, action="other")
        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_list_dir(WorkspaceListDirArguments(), wrong_action_ctx, ctrl)
        assert caught.value.code == "workspace_unavailable"

        # Archived conversation blocks mutations while allowing reads
        conv_row = db.query(Conversation).filter_by(id=conversation.id).one()
        conv_row.archived_at = datetime.now(UTC)
        db.commit()

        rd = await workspace_read_file(
            WorkspaceReadFileArguments(path="secret.txt"), ctx, ctrl
        )
        assert rd.content == "1: mine"

        for coro in (
            workspace_mkdir(WorkspaceMkdirArguments(path="sub"), ctx, ctrl),
            workspace_write_file(
                WorkspaceWriteFileArguments(path="new.txt", content="x"), ctx, ctrl
            ),
            workspace_edit_file(
                WorkspaceEditFileArguments(
                    path="secret.txt", old_text="mine", new_text="yours"
                ),
                ctx,
                ctrl,
            ),
            workspace_delete(WorkspaceDeleteArguments(path="secret.txt"), ctx, ctrl),
            workspace_move(
                WorkspaceMoveArguments(src_path="secret.txt", dst_path="moved.txt"),
                ctx,
                ctrl,
            ),
        ):
            with pytest.raises(WorkspaceToolError) as caught:
                await coro
            assert caught.value.code == "conversation_archived"


def _tombstoned_workspace(db, project, conversation):
    db.add(
        ConversationWorkspace(
            conversation_id=conversation.id,
            project_id=project.id,
            schema_version=1,
            relative_root=f"projects/{project.id}/conversations/{conversation.id}",
            storage_id=uuid.uuid4(),
            status="deleted",
        )
    )
    db.commit()


@pytest.mark.asyncio
async def test_mutating_tool_refuses_a_deleted_workspace(tmp_path):
    """Review C3: the purge tombstone shuts every tool door, writes included."""
    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        _tombstoned_workspace(db, project, conversation)
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        # Bytes predate the tombstone: the door must refuse, not write through.
        store.write_file(conversation.id, "before.txt", "stale\n")

        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_write_file(
                WorkspaceWriteFileArguments(path="after.txt", content="x"), ctx, ctrl
            )
        assert caught.value.code == "workspace_unavailable"

        raw = store.list_dir(conversation.id, ".", depth=1, limit=10, cursor=None)
        assert [entry["path"] for entry in raw["entries"]] == ["before.txt"]


@pytest.mark.asyncio
async def test_read_tool_refuses_a_deleted_workspace(tmp_path):
    """Review C3: reads are shut by the tombstone too, not just mutations."""
    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        _tombstoned_workspace(db, project, conversation)
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_list_dir(WorkspaceListDirArguments(), ctx, ctrl)
        assert caught.value.code == "workspace_unavailable"


@pytest.mark.asyncio
async def test_workspace_tools_map_store_errors_and_bound_result_size(tmp_path):
    store = ConversationWorkspaceStore(tmp_path, max_bytes=200_000, max_files=50)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_read_file({"path": "../escape.txt"}, ctx, ctrl)
        assert caught.value.code == "invalid_path"

        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_read_file({"path": "missing.txt"}, ctx, ctrl)
        assert caught.value.code == "path_not_found"

        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_write_file({"path": "x.txt"}, ctx, ctrl)
        assert caught.value.code == "invalid_arguments"

        # Symlink refusal
        conv_dir = store.ensure_conversation_dir(conversation.id)
        os.symlink("/etc/passwd", conv_dir / "link.txt")
        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_read_file(
                WorkspaceReadFileArguments(path="link.txt"), ctx, ctrl
            )
        assert caught.value.code == "symlink_not_allowed"

        # CAS conflict
        wr = await workspace_write_file(
            WorkspaceWriteFileArguments(path="cas.txt", content="v1"), ctx, ctrl
        )
        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_write_file(
                WorkspaceWriteFileArguments(
                    path="cas.txt", content="v2", expected_sha256="0" * 64
                ),
                ctx,
                ctrl,
            )
        assert caught.value.code == "edit_conflict"
        assert wr.sha256

        # Oversized single line in read/grep still fits <= 16 KiB canonical JSON
        await workspace_write_file(
            WorkspaceWriteFileArguments(
                path="wide.txt", content='"' * 15000 + "\n"
            ),
            ctx,
            ctrl,
        )
        wide_read = await workspace_read_file(
            WorkspaceReadFileArguments(path="wide.txt", max_bytes=16 * 1024), ctx, ctrl
        )
        assert wide_read.truncated is True
        assert len(canonical_json(wide_read.model_dump(mode="json"))) <= 16 * 1024

        wide_grep = await workspace_grep(
            WorkspaceGrepArguments(pattern='""'), ctx, ctrl
        )
        assert wide_grep.truncated is True
        assert len(canonical_json(wide_grep.model_dump(mode="json"))) <= 16 * 1024


@pytest.mark.asyncio
async def test_workspace_list_dir_runs_the_posix_walk_off_the_event_loop():
    """A deep tree walk must not stall the event loop that drives every other run.

    `list_dir` walks and stats the whole tree before applying `limit`, so the tool
    hands it a thread: the loop keeps ticking while the walk runs.
    """

    class SlowStore:
        def list_dir(self, *_args, **_kwargs):
            time.sleep(0.3)
            return {"path": ".", "entries": [], "truncated": False, "next_cursor": None}

    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, SlowStore())

    ticks = 0
    stop = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not stop.is_set():
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    result = await workspace_list_dir(
        WorkspaceListDirArguments(depth=20, limit=500), ctx, InvocationControl()
    )
    stop.set()
    await task

    assert result.entries == ()
    assert ticks >= 5, "the store walk blocked the event loop"


def test_conversation_lock_entries_are_evicted(tmp_path):
    """S6: per-conversation locks are evicted, not accumulated forever."""
    store = ConversationWorkspaceStore(tmp_path)
    for idx in range(50):
        store.write_file(uuid.uuid4(), f"note-{idx}.txt", "x")

    gc.collect()
    assert len(store._conv_locks) <= 2


@pytest.mark.asyncio
async def test_workspace_move_passes_the_destination_digest_through(tmp_path):
    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()
        await workspace_write_file(
            WorkspaceWriteFileArguments(path="src.txt", content="new\n"), ctx, ctrl
        )
        await workspace_write_file(
            WorkspaceWriteFileArguments(path="dst.txt", content="old\n"), ctx, ctrl
        )

        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_move(
                WorkspaceMoveArguments(
                    src_path="src.txt", dst_path="dst.txt", overwrite=True
                ),
                ctx,
                ctrl,
            )
        assert caught.value.code == "invalid_arguments"

        digest = hashlib.sha256(b"old\n").hexdigest()
        moved = await workspace_move(
            WorkspaceMoveArguments(
                src_path="src.txt",
                dst_path="dst.txt",
                overwrite=True,
                expected_sha256=digest,
            ),
            ctx,
            ctrl,
        )
        assert moved.moved is True
        assert store.read_file(conversation.id, "dst.txt")["content"] == "1: new"
