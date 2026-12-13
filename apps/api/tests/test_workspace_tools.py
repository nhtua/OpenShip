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
    WorkspaceFsArguments,
    WorkspaceGlobArguments,
    WorkspaceGrepArguments,
    WorkspaceListDirArguments,
    WorkspaceMkdirArguments,
    WorkspaceMoveArguments,
    WorkspaceReadArguments,
    WorkspaceReadFileArguments,
    WorkspaceWriteFileArguments,
)
from src.openship.workspace.store import ConversationWorkspaceStore
from src.openship.workspace.tools import (
    WorkspaceToolError,
    workspace_delete,
    workspace_edit_file,
    workspace_fs,
    workspace_glob,
    workspace_grep,
    workspace_list_dir,
    workspace_mkdir,
    workspace_move,
    workspace_read,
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


def test_trim_helper_is_the_only_shrink_loop():
    """Task 12 (review S2): the fit-check/shrink loop exists exactly once.

    `_fit_under_limit(build, limit)` calls `build(count)` with a count
    shrinking from the handler's own `build.count`, returns the first result
    that fits `limit`, and raises the same `workspace_unavailable` escape the
    old per-handler loops used when even `build(0)` overflows.
    """
    from src.openship.workspace.schemas import WorkspaceGlobResult
    from src.openship.workspace.tools import _fit_under_limit

    calls: list[int] = []

    def build(count: int) -> WorkspaceGlobResult:
        calls.append(count)
        return WorkspaceGlobResult(
            base_path=".",
            pattern="p",
            matches=tuple("x" * 10 for _ in range(count)),
            truncated=False,
        )

    build.count = 5
    # Each kept match adds exactly 12 canonical-JSON bytes (a quoted 10-char
    # string plus its separator), so a limit of empty-result size + 25 fits at
    # most 2 matches: counts 5, 4, 3 overflow and 2 is the first that fits.
    empty = WorkspaceGlobResult(base_path=".", pattern="p", matches=(), truncated=False)
    base = len(canonical_json(empty.model_dump(mode="json")))
    result = _fit_under_limit(build, base + 25)
    assert len(result.matches) == 2
    assert calls == [5, 4, 3, 2]

    calls.clear()

    def build_never_fits(count: int) -> WorkspaceGlobResult:
        calls.append(count)
        return WorkspaceGlobResult(
            base_path=".", pattern="p", matches=("z" * 200,), truncated=False
        )

    build_never_fits.count = 1
    with pytest.raises(WorkspaceToolError) as caught:
        _fit_under_limit(build_never_fits, base)
    assert caught.value.code == "workspace_unavailable"
    assert calls == [1, 0]


@pytest.mark.asyncio
async def test_list_dir_trim_keeps_the_cursor_and_truncated_flag(tmp_path):
    """An over-limit listing shrinks from the tail and keeps paging intact.

    The trim must drop entries from the tail, raise `truncated`, and point
    `next_cursor` at the last kept entry, so the next page resumes exactly
    where the trimmed page stopped - no gaps, no duplicates, even when the
    second page is trimmed too.
    """
    store = ConversationWorkspaceStore(tmp_path, max_bytes=1_000_000, max_files=300)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        names = [f"page-{i:04d}-{'x' * 190}.txt" for i in range(60)]
        for name in names:
            await workspace_write_file(
                WorkspaceWriteFileArguments(path=name, content="body\n"), ctx, ctrl
            )

        first = await workspace_list_dir(
            WorkspaceListDirArguments(depth=1, limit=500), ctx, ctrl
        )
        assert 0 < len(first.entries) < len(names)
        assert first.truncated is True
        assert first.next_cursor == first.entries[-1].path

        seen = [entry.path for entry in first.entries]
        cursor = first.next_cursor
        for _ in range(10):
            page = await workspace_list_dir(
                WorkspaceListDirArguments(depth=1, limit=500, cursor=cursor), ctx, ctrl
            )
            seen.extend(entry.path for entry in page.entries)
            if not page.next_cursor:
                break
            cursor = page.next_cursor
        else:
            pytest.fail("paging did not converge")

        assert seen == sorted(names)


@pytest.mark.asyncio
async def test_workspace_list_dir_reports_hidden_entries(tmp_path):
    """The tool rebuild passes the store's hidden-entry count through (review S2).

    Symlinks, `.openship-tmp-*` remnants of crashed writes and the conversation
    lock file are invisible to the walk but keep eating quota; a listing that
    silently reports zero hidden entries tells the model the tree is emptier
    than it is.
    """
    from src.openship.workspace.posix import _LOCK_NAME, _TMP_PREFIX

    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        conv_dir = store.ensure_conversation_dir(conversation.id)
        os.symlink("visible.txt", conv_dir / "notes_link")
        (conv_dir / f"{_TMP_PREFIX}crashed-write").write_text(
            "leftover", encoding="utf-8"
        )
        await workspace_write_file(
            WorkspaceWriteFileArguments(path="visible.txt", content="hello\n"), ctx, ctrl
        )
        assert (conv_dir / _LOCK_NAME).is_file()

        listed = await workspace_list_dir(
            WorkspaceListDirArguments(depth=1, limit=100), ctx, ctrl
        )
        assert [entry.path for entry in listed.entries] == ["visible.txt"]
        assert listed.hidden_entries >= 2


def test_manifest_result_limit_matches_each_workspace_manifest():
    """The trim limit comes from the manifest, not a second constant (review S2).

    `_manifest_result_limit(capability_id)` must equal the catalog's
    `max_model_result_bytes` for each merged workspace capability that
    trims - the read family now shares one manifest - mirroring the
    gateway's fallback shape, so moving a manifest limit moves the tool
    trims with it.
    """
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.workspace.tools import _manifest_result_limit

    manifest_limits = {
        manifest.id: int(manifest.limits["max_model_result_bytes"])
        for manifest in list_capability_manifests()
        if manifest.id in {"workspace_read", "workspace_edit_file"}
    }
    assert set(manifest_limits) == {"workspace_read", "workspace_edit_file"}
    for capability_id, expected in manifest_limits.items():
        assert _manifest_result_limit(capability_id) == expected


def test_merged_workspace_arguments_enforce_per_operation_requirements():
    """Review S1: the merged doors keep every per-operation requirement.

    ``read_file`` still requires a path, ``glob``/``grep`` a pattern,
    ``mkdir``/``delete`` a path, and ``move`` both endpoints - and the
    provider normalizer's full-defaults dump (every field present) still
    validates, so the dispatcher accepts the wire shape the gateway sends.
    """
    with pytest.raises(ValidationError):
        WorkspaceReadArguments(operation="read_file")
    with pytest.raises(ValidationError):
        WorkspaceReadArguments(operation="glob")
    with pytest.raises(ValidationError):
        WorkspaceReadArguments(operation="grep", pattern=None)
    with pytest.raises(ValidationError):
        WorkspaceFsArguments(operation="mkdir")
    with pytest.raises(ValidationError):
        WorkspaceFsArguments(operation="delete", path=None)
    with pytest.raises(ValidationError):
        WorkspaceFsArguments(operation="move", src_path="a")
    with pytest.raises(ValidationError):
        WorkspaceReadArguments(operation="not_an_operation")

    # The normalizer restores every declared default; the full dump must pass.
    WorkspaceReadArguments(
        operation="list_dir",
        path=None,
        depth=1,
        limit=10,
        cursor=None,
        start_line=1,
        max_lines=200,
        max_bytes=12288,
        pattern=None,
        base_path=".",
        max_results=200,
        file_glob=None,
        fixed_string=True,
        case_sensitive=True,
        context_lines=0,
        max_matches=50,
    )
    WorkspaceFsArguments(
        operation="move",
        path=None,
        parents=True,
        recursive=False,
        src_path="a",
        dst_path="b",
        overwrite=False,
        expected_sha256=None,
    )


def test_merged_read_dispatcher_rejects_bad_operations_without_touching_runtime():
    """Invalid merged arguments fail closed before any runtime lookup."""
    for arguments in (
        {"operation": "read_file"},
        {"operation": "glob"},
        {"operation": "mkdir"},
        {"operation": "delete"},
        {"operation": "move", "src_path": "a"},
        {"operation": "nope"},
    ):
        with pytest.raises(WorkspaceToolError) as refused:
            asyncio.run(
                workspace_read(arguments, None, None)
                if "operation" in arguments
                and arguments["operation"] in {"read_file", "glob"}
                else workspace_fs(arguments, None, None)
            )
        assert refused.value.code == "invalid_arguments"


@pytest.mark.asyncio
async def test_workspace_read_dispatcher_routes_every_operation(tmp_path):
    from src.openship.workspace.schemas import (
        WorkspaceGlobResult,
        WorkspaceGrepResult,
        WorkspaceListDirResult,
        WorkspaceReadFileResult,
    )

    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        wr = await workspace_write_file(
            WorkspaceWriteFileArguments(
                path="src/pkg/app.py", content="alpha\nbeta\n", create_parents=True
            ),
            ctx,
            ctrl,
        )

        listed = await workspace_read({"operation": "list_dir"}, ctx, ctrl)
        assert isinstance(listed.root, WorkspaceListDirResult)
        assert listed.root.path == "."
        assert [entry.path for entry in listed.root.entries] == ["src"]

        rd = await workspace_read(
            {"operation": "read_file", "path": "src/pkg/app.py", "start_line": 2},
            ctx,
            ctrl,
        )
        assert isinstance(rd.root, WorkspaceReadFileResult)
        assert rd.root.content == "2: beta"
        assert rd.root.sha256 == wr.sha256

        gl = await workspace_read(
            {"operation": "glob", "pattern": "**/*.py"}, ctx, ctrl
        )
        assert isinstance(gl.root, WorkspaceGlobResult)
        assert gl.root.matches == ("src/pkg/app.py",)

        gr = await workspace_read(
            {"operation": "grep", "pattern": "beta", "file_glob": "*.py"}, ctx, ctrl
        )
        assert isinstance(gr.root, WorkspaceGrepResult)
        assert len(gr.root.matches) == 1
        assert gr.root.matches[0].line == 2


@pytest.mark.asyncio
async def test_workspace_fs_dispatcher_routes_every_operation(tmp_path):
    from src.openship.workspace.schemas import (
        WorkspaceDeleteResult,
        WorkspaceMkdirResult,
        WorkspaceMoveResult,
    )

    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        mk = await workspace_fs({"operation": "mkdir", "path": "src/pkg"}, ctx, ctrl)
        assert isinstance(mk.root, WorkspaceMkdirResult)
        assert (mk.root.path, mk.root.created) == ("src/pkg", True)

        await workspace_write_file(
            WorkspaceWriteFileArguments(path="src/pkg/app.py", content="alpha\n"),
            ctx,
            ctrl,
        )

        mv = await workspace_fs(
            {"operation": "move", "src_path": "src/pkg", "dst_path": "lib"}, ctx, ctrl
        )
        assert isinstance(mv.root, WorkspaceMoveResult)
        assert (mv.root.src_path, mv.root.dst_path, mv.root.moved) == (
            "src/pkg",
            "lib",
            True,
        )

        dl = await workspace_fs(
            {"operation": "delete", "path": "lib", "recursive": True}, ctx, ctrl
        )
        assert isinstance(dl.root, WorkspaceDeleteResult)
        assert (dl.root.path, dl.root.deleted) == ("lib", True)


def test_merged_argument_doors_document_the_inert_cross_operation_contract():
    """The merged-argument contract is written where callers read it (review S1).

    Both merged doors must state, in their own docstrings - and both
    dispatchers must repeat it: which fields the selected operation
    requires, that the other operations' fields are accepted and IGNORED
    (permissive inertness, not a widened capability), and why the door
    cannot reject cross-operation fields: the provider normalizer restores
    every optional field before validation, so `model_fields_set` is always
    full and cannot tell a model-sent field from a restored default.
    """
    from src.openship.workspace.tools import workspace_fs, workspace_read

    for target in (
        WorkspaceReadArguments,
        WorkspaceFsArguments,
        workspace_read,
        workspace_fs,
    ):
        doc = target.__doc__ or ""
        assert "ignored" in doc.lower(), f"{target.__name__} must say the foreign fields are ignored"
        assert "model_fields_set" in doc, f"{target.__name__} must explain why rejection is not model-expressible"
        assert "normalizer" in doc, f"{target.__name__} must name the provider normalizer as the reason"


@pytest.mark.asyncio
async def test_cross_operation_fields_are_accepted_and_inert(tmp_path):
    """Pins the documented contract: a foreign operation's fields change nothing.

    The merged doors accept every declared field and each dispatcher re-reads
    only the selected operation's fields, so stray fields are inert: they
    neither widen the operation nor fail the call. This is permissive
    inertness - the door stays exactly as capable as the operation it runs -
    not a widened capability, and the model cannot express stricter because
    the provider normalizer fills every optional field before validation.
    """
    from src.openship.workspace.schemas import (
        WorkspaceMkdirResult,
        WorkspaceReadFileResult,
    )

    store = ConversationWorkspaceStore(tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        ctx = _context(user, project, conversation, store)
        ctrl = InvocationControl()

        await workspace_write_file(
            WorkspaceWriteFileArguments(path="notes.txt", content="alpha\n"), ctx, ctrl
        )

        # mkdir carrying move-only and delete-only fields: the directory is
        # created, and the stray fields are ignored - notes.txt stays put and
        # the move destination is never created.
        made = await workspace_fs(
            {
                "operation": "mkdir",
                "path": "inbox",
                "src_path": "notes.txt",
                "dst_path": "archive",
                "overwrite": True,
                "recursive": True,
            },
            ctx,
            ctrl,
        )
        assert isinstance(made.root, WorkspaceMkdirResult)
        assert made.root.path == "inbox"
        # Numbered-line format: the file was neither moved nor rewritten.
        assert store.read_file(conversation.id, "notes.txt")["content"] == "1: alpha"

        listed = await workspace_list_dir(
            WorkspaceListDirArguments(depth=1, limit=100), ctx, ctrl
        )
        assert [entry.path for entry in listed.entries] == ["inbox", "notes.txt"]

        # read_file carrying glob/grep/list_dir-only fields: the file is read,
        # and the stray fields are ignored - no pattern filtering, no paging.
        read = await workspace_read(
            {
                "operation": "read_file",
                "path": "notes.txt",
                "pattern": "*.txt",
                "max_matches": 200,
                "context_lines": 5,
                "depth": 20,
                "limit": 500,
            },
            ctx,
            ctrl,
        )
        assert isinstance(read.root, WorkspaceReadFileResult)
        assert read.root.path == "notes.txt"
        assert read.root.content == "1: alpha"


def test_shared_result_limit_resolver_falls_back_to_the_caller_default():
    """One resolver answers the manifest limit for every enforcement site.

    The workspace handlers keep the fail-closed escape - an unknown capability
    id with no default is `workspace_unavailable`. The gateway and publication
    sites, which already hold their own fallback for a capability the catalog
    does not know, pass it and get the fallback instead of an exception, so no
    rejection is loosened and none is invented: the manifest-declared value
    wins whenever the catalog knows the capability.
    """
    from src.openship.workspace.tools import _manifest_result_limit

    _manifest_result_limit.cache_clear()
    try:
        assert _manifest_result_limit("no_such_capability", 4096) == 4096
        with pytest.raises(WorkspaceToolError) as refused:
            _manifest_result_limit("no_such_capability")
        assert refused.value.code == "workspace_unavailable"
    finally:
        _manifest_result_limit.cache_clear()
