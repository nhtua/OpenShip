"""Bounded filesystem tools over a conversation's POSIX workspace."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import cache
from typing import ClassVar, TypeVar

from pydantic import BaseModel

from src.openship.auth.models import User
from src.openship.capabilities.contracts import canonical_json
from src.openship.chat.models import Conversation

from .lifecycle import ArchiveStateError, assert_active_conversation
from .models import ConversationWorkspace, Project
from .schemas import (
    WorkspaceDeleteArguments,
    WorkspaceDeleteResult,
    WorkspaceDirEntry,
    WorkspaceEditFileArguments,
    WorkspaceEditFileResult,
    WorkspaceFsArguments,
    WorkspaceFsResult,
    WorkspaceGlobArguments,
    WorkspaceGlobResult,
    WorkspaceGrepArguments,
    WorkspaceGrepMatch,
    WorkspaceGrepResult,
    WorkspaceListDirArguments,
    WorkspaceListDirResult,
    WorkspaceMkdirArguments,
    WorkspaceMkdirResult,
    WorkspaceMoveArguments,
    WorkspaceMoveResult,
    WorkspaceReadArguments,
    WorkspaceReadFileArguments,
    WorkspaceReadFileResult,
    WorkspaceReadResult,
    WorkspaceRegisterArtifactArguments,
    WorkspaceRegisterArtifactResult,
    WorkspaceWriteFileArguments,
    WorkspaceWriteFileResult,
)
from .store import ConversationWorkspaceStore, WorkspaceStoreError

_ArgsT = TypeVar("_ArgsT", bound=BaseModel)
_ResT = TypeVar("_ResT", bound=BaseModel)


class WorkspaceToolError(Exception):
    """Closed, safe error vocabulary for local workspace tools."""

    _MESSAGES: ClassVar[dict[str, str]] = {
        "workspace_unavailable": "The conversation workspace is unavailable.",
        "invalid_conversation_id": "The conversation identifier is invalid.",
        "invalid_path": "The requested workspace path is invalid.",
        "symlink_not_allowed": "Symbolic links are not allowed in the workspace.",
        "not_regular_file": "The requested path is not a regular file.",
        "path_not_found": "The requested workspace path was not found.",
        "already_exists": "The target workspace path already exists.",
        "not_a_directory": "The target workspace path is not a directory.",
        "is_a_directory": "The target workspace path is a directory.",
        "directory_not_empty": "The directory is not empty.",
        "binary_file": "Binary files are not supported by this text operation.",
        "quota_exceeded": "The conversation workspace storage quota was exceeded.",
        "file_too_large": "The file exceeds the maximum allowed workspace file size.",
        "edit_conflict": "The file changed on disk and did not match expected_sha256.",
        "edit_not_found": "The requested edit target was not found in the file.",
        "edit_ambiguous": "The requested edit target matched multiple locations or was empty.",
        "invalid_pattern": "The search or glob pattern is invalid.",
        "search_timeout": "The workspace search timed out.",
        "workspace_io_error": "The workspace operation failed due to an I/O error.",
        "project_archived": "Restore this project before modifying its workspace.",
        "conversation_archived": "Restore this conversation before modifying its workspace.",
        "invalid_arguments": "The workspace tool arguments are invalid.",
        "invalid_cursor": "The workspace pagination cursor is invalid.",
        "cancelled": "The workspace operation was cancelled.",
        "execution_interrupted": "The workspace operation was interrupted.",
        "artifact_too_large": "The workspace file exceeds the maximum allowed artifact size.",
        "unsupported_artifact_type": "The workspace file type or content is not supported as an artifact.",
        "artifact_storage_unavailable": "Conversation artifact storage is unavailable.",
        "artifact_quota_exceeded": "Conversation artifact storage quota is full.",
        "artifact_request_conflict": "The artifact registration request conflicts with an earlier request.",
    }

    def __init__(self, code: str):
        if code not in self._MESSAGES:
            raise ValueError("unknown workspace tool error code")
        self.code = code
        self.safe_message = self._MESSAGES[code]
        super().__init__(self.safe_message)


def _runtime(context) -> tuple[Callable, ConversationWorkspaceStore]:
    db_factory = getattr(context, "session_factory", None)
    store = getattr(context, "workspace_store", None)
    if (
        db_factory is None
        or store is None
        or context.authorization.action != "execute_tool"
    ):
        raise WorkspaceToolError("workspace_unavailable")
    return db_factory, store


def _authorize_conversation(db, context, *, mutating: bool) -> Conversation:
    authorization = context.authorization
    query = (
        db.query(Conversation, Project, ConversationWorkspace)
        .join(User, User.id == Conversation.user_id)
        .join(Project, Project.id == Conversation.project_id)
        # Outer join: an absent binding row stays allowed (it is created
        # lazily by the workspace service); only the tombstone refuses.
        .outerjoin(
            ConversationWorkspace,
            ConversationWorkspace.conversation_id == Conversation.id,
        )
        .filter(
            Conversation.id == authorization.conversation_id,
            Conversation.project_id == authorization.project_id,
            Conversation.user_id == authorization.principal_id,
        )
    )
    if mutating:
        # The conversation row is the serialization point shared with run
        # admission (workspace/service.py) and with the workspace purge, so a
        # mutation takes it for update instead of racing the tombstone commit.
        query = query.with_for_update(of=Conversation)
    row = query.first()
    if row is None:
        raise WorkspaceToolError("workspace_unavailable")
    conversation, project, workspace = row
    # Review C3: once the purge tombstone lands, every tool door refuses -
    # reads and writes alike - so purged bytes can never be recreated here.
    if workspace is not None and workspace.status == "deleted":
        raise WorkspaceToolError("workspace_unavailable")
    if mutating:
        try:
            assert_active_conversation(conversation, project)
        except ArchiveStateError as exc:
            raise WorkspaceToolError(exc.code) from exc
    return conversation


@cache
def manifest_result_limit(capability_id: str, default: int | None = None) -> int:
    """The manifest-declared model-result byte limit for one capability.

    Every site that trims or size-checks a model result reads the
    manifest-declared value, never a literal, and moving
    `max_model_result_bytes` in a manifest moves them with no code change
    anywhere. Two of them read it through this resolver: the workspace tool
    trims and `execution/publication.py::validate_workspace_result`. The
    gateway's local-result door (`execution/gateway.py:480`) and the
    `publish_*` gates read the same manifest value from the definition
    manifest in their own scope and deliberately do NOT come through this
    cache, so a test that registers a definition dynamically cannot be
    served a cached limit. The catalog import stays lazy (this
    module's import graph must not gain it) and `functools.cache` builds
    the manifest list once per process per capability id, never per handler
    call - a test that changes a declared limit must call `.cache_clear()`.

    The workspace handlers keep the fail-closed escape: an unknown
    capability id with no `default` raises `workspace_unavailable`.
    Enforcement sites that already held their own fallback for a capability
    the catalog does not know (the gateway and the publication size gates)
    pass it and get the fallback instead of an exception, so no rejection
    is loosened and none is invented.
    """
    from src.openship.capabilities.catalog import list_capability_manifests

    for manifest in list_capability_manifests():
        if manifest.id == capability_id:
            return int(manifest.limits.get("max_model_result_bytes", 16 * 1024))
    if default is None:
        raise WorkspaceToolError("workspace_unavailable")
    return default


def _fit_under_limit(build: Callable[[int], BaseModel], limit: int) -> BaseModel:
    """Shrink a tool result until it fits the model-result byte limit.

    `build` maps a shrinking count to the handler's result for that step of
    the shrink: the item handlers (list_dir, glob) keep `count` items, while
    the character-shrinking handlers (read_file, grep, edit_file) index their
    own deterministic candidate ladder - largest first, ending in the empty
    variant - with `build.count - count`. `build.count` is the handler's own
    starting count. This function owns the only fit-check loop; every other
    field (`truncated`, `next_cursor`, ...) stays the handler's. Raises
    `WorkspaceToolError("workspace_unavailable")` when even `build(0)`
    overflows - the same escape the original per-handler loops used.
    """
    count: int = build.count
    while True:
        result = build(count)
        if len(canonical_json(result.model_dump(mode="json"))) <= limit:
            return result
        if count == 0:
            raise WorkspaceToolError("workspace_unavailable")
        count -= 1


async def _run_workspace_op(
    arguments: _ArgsT | dict,
    arg_model: type[_ArgsT],
    context,
    control,
    *,
    mutating: bool,
    fn: Callable[..., _ResT],
    needs_db: bool = False,
) -> _ResT:
    try:
        normalized = (
            arguments
            if isinstance(arguments, arg_model)
            else arg_model.model_validate(arguments)
        )
    except ValueError as exc:
        raise WorkspaceToolError("invalid_arguments") from exc

    db_factory, store = _runtime(context)

    def _execute() -> _ResT:
        control.raise_if_stopped()
        with db_factory() as db:
            conversation = _authorize_conversation(db, context, mutating=mutating)
            try:
                result = (
                    fn(db, store, conversation, normalized)
                    if needs_db
                    else fn(store, conversation, normalized)
                )
            except WorkspaceStoreError as exc:
                raise WorkspaceToolError(exc.code) from exc
            except ValueError as exc:
                raise WorkspaceToolError("invalid_arguments") from exc
        control.raise_if_stopped()
        return result

    # The POSIX doors walk and stat whole trees (list/glob/grep read every entry
    # before a limit applies) and copy file bytes, so they run in a thread: the
    # worker's event loop keeps driving every other run while they work.
    return await asyncio.to_thread(_execute)


async def workspace_list_dir(
    arguments: WorkspaceListDirArguments | dict,
    context,
    control,
) -> WorkspaceListDirResult:
    """List directory entries in the conversation workspace up to a bounded depth."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceListDirArguments,
    ) -> WorkspaceListDirResult:
        raw = store.list_dir(
            conversation.id,
            args.path,
            depth=args.depth,
            limit=args.limit,
            cursor=args.cursor,
        )
        entries = tuple(WorkspaceDirEntry.model_validate(item) for item in raw["entries"])
        truncated = bool(raw["truncated"])
        next_cursor = raw["next_cursor"]
        # The store counts what its filters skipped (reserved names, symlinks);
        # every rebuild must pass that through or the listing under-reports.
        hidden_entries = int(raw.get("hidden_entries", 0))

        def build(count: int) -> WorkspaceListDirResult:
            kept = entries[:count]
            if count == len(entries):
                kept_truncated, kept_cursor = truncated, next_cursor
            else:
                kept_truncated = True
                kept_cursor = kept[-1].path if kept else None
            return WorkspaceListDirResult(
                path=raw["path"],
                entries=kept,
                truncated=kept_truncated,
                next_cursor=kept_cursor,
                hidden_entries=hidden_entries,
            )

        build.count = len(entries)
        return _fit_under_limit(build, manifest_result_limit("workspace_read"))

    return await _run_workspace_op(
        arguments, WorkspaceListDirArguments, context, control, mutating=False, fn=_exec
    )


async def workspace_read_file(
    arguments: WorkspaceReadFileArguments | dict,
    context,
    control,
) -> WorkspaceReadFileResult:
    """Read bounded numbered UTF-8 lines from a regular file in the workspace."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceReadFileArguments,
    ) -> WorkspaceReadFileResult:
        raw = store.read_file(
            conversation.id,
            args.path,
            start_line=args.start_line,
            max_lines=args.max_lines,
            max_bytes=args.max_bytes,
        )
        content: str = raw["content"]
        lines = content.split("\n") if content else []
        line_count = len(lines)
        # Deterministic candidate ladder, largest first: the full window, then
        # trailing lines popped one at a time, then quarter-trims of the single
        # remaining line, ending with the empty-content variant - the same
        # order the original loop walked. The pop stage stays lazy (its joins
        # are O(content) each); the trim ladder is a handful of cheap slices,
        # so it is precomputed.
        trim_end = raw["start_line"] if line_count >= 2 else raw["end_line"]
        trims: list[tuple[str, int]] = []
        if lines and lines[0]:
            text = lines[0]
            while text:
                text = text[:-max(1, len(text) // 4)]
                trims.append((text, trim_end if text else 0))

        def build(count: int) -> WorkspaceReadFileResult:
            step = build.count - count
            if step == 0:
                body, end, over = content, raw["end_line"], bool(raw["truncated"])
            elif step < line_count:
                kept = lines[: line_count - step]
                body = "\n".join(kept)
                end = raw["start_line"] + len(kept) - 1
                over = True
            else:
                body, end = trims[step - line_count]
                over = True
            return WorkspaceReadFileResult(
                path=raw["path"],
                start_line=raw["start_line"],
                end_line=end,
                total_lines=raw["total_lines"],
                truncated=over,
                sha256=raw["sha256"],
                content=body,
            )

        build.count = max(line_count + len(trims) - 1, 0)
        return _fit_under_limit(build, manifest_result_limit("workspace_read"))

    return await _run_workspace_op(
        arguments, WorkspaceReadFileArguments, context, control, mutating=False, fn=_exec
    )


async def workspace_glob(
    arguments: WorkspaceGlobArguments | dict,
    context,
    control,
) -> WorkspaceGlobResult:
    """Find regular workspace files matching a glob pattern."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceGlobArguments,
    ) -> WorkspaceGlobResult:
        raw = store.glob(
            conversation.id,
            args.pattern,
            base_path=args.base_path,
            max_results=args.max_results,
        )
        matches = tuple(raw["matches"])
        truncated = bool(raw["truncated"])

        def build(count: int) -> WorkspaceGlobResult:
            return WorkspaceGlobResult(
                base_path=raw["base_path"],
                pattern=raw["pattern"],
                matches=matches[:count],
                truncated=truncated if count == len(matches) else True,
            )

        build.count = len(matches)
        return _fit_under_limit(build, manifest_result_limit("workspace_read"))

    return await _run_workspace_op(
        arguments, WorkspaceGlobArguments, context, control, mutating=False, fn=_exec
    )


async def workspace_grep(
    arguments: WorkspaceGrepArguments | dict,
    context,
    control,
) -> WorkspaceGrepResult:
    """Search UTF-8 text files in the conversation workspace."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceGrepArguments,
    ) -> WorkspaceGrepResult:
        raw = store.grep(
            conversation.id,
            args.pattern,
            base_path=args.base_path,
            file_glob=args.file_glob,
            fixed_string=args.fixed_string,
            case_sensitive=args.case_sensitive,
            context_lines=args.context_lines,
            max_matches=args.max_matches,
        )
        matches = tuple(
            WorkspaceGrepMatch(
                path=item["path"],
                line=item["line"],
                text=item["text"],
                before=tuple(item["before"]) if "before" in item else None,
                after=tuple(item["after"]) if "after" in item else None,
            )
            for item in raw["matches"]
        )
        truncated = bool(raw["truncated"])
        # Deterministic candidate ladder, largest first: the full match set,
        # tail-dropped sizes, the survivor's context stripped, quarter-trims of
        # its text, and finally the empty set - the same order the original
        # loop walked.
        states: list[tuple[WorkspaceGrepMatch, ...]] = [matches]
        for size in range(len(matches) - 1, 0, -1):
            states.append(matches[:size])
        if matches:
            only = matches[0]
            if only.before is not None or only.after is not None:
                states.append(
                    (WorkspaceGrepMatch(path=only.path, line=only.line, text=only.text),)
                )
            text = only.text
            while text:
                text = text[:-max(1, len(text) // 4)]
                if text:
                    states.append(
                        (WorkspaceGrepMatch(path=only.path, line=only.line, text=text),)
                    )
            states.append(())

        def build(count: int) -> WorkspaceGrepResult:
            step = build.count - count
            return WorkspaceGrepResult(
                base_path=raw["base_path"],
                pattern=raw["pattern"],
                matches=states[step],
                files_scanned=raw["files_scanned"],
                bytes_scanned=raw["bytes_scanned"],
                truncated=truncated if step == 0 else True,
            )

        build.count = len(states) - 1
        return _fit_under_limit(build, manifest_result_limit("workspace_read"))

    return await _run_workspace_op(
        arguments, WorkspaceGrepArguments, context, control, mutating=False, fn=_exec
    )


async def workspace_read(
    arguments: WorkspaceReadArguments | dict,
    context,
    control,
) -> WorkspaceReadResult:
    """Dispatch one bounded read operation inside the conversation workspace.

    Review S1: ``workspace_read`` is the single read capability; the
    ``operation`` field picks one of the four per-operation handlers below.
    The merged arguments are re-scoped to the operation's own argument
    model before delegating, so every handler keeps its own tombstone
    door, per-op limits, and trim ladder untouched.

    Merged-argument contract: the fields of the operations other than the
    selected one are accepted and ignored - permissive inertness, not a
    widened capability. Rejection is not model-expressible: the provider
    normalizer (``providers/openai.py`` ``_normalize_arguments``) restores
    every optional field before validation, so ``model_fields_set`` is
    always full and cannot distinguish a model-sent field from a restored
    default. The re-scoping below reads only the selected operation's
    fields, which is what keeps the ignored fields inert.
    """
    try:
        normalized = (
            arguments
            if isinstance(arguments, WorkspaceReadArguments)
            else WorkspaceReadArguments.model_validate(arguments)
        )
    except ValueError as exc:
        raise WorkspaceToolError("invalid_arguments") from exc

    if normalized.operation == "list_dir":
        return WorkspaceReadResult(
            await workspace_list_dir(
                WorkspaceListDirArguments(
                    # list_dir keeps its original workspace-root default;
                    # the merged model stores the absence as None so the
                    # read_file required-path check stays value-based.
                    path=normalized.path if normalized.path is not None else ".",
                    depth=normalized.depth,
                    limit=normalized.limit,
                    cursor=normalized.cursor,
                ),
                context,
                control,
            )
        )
    if normalized.operation == "read_file":
        return WorkspaceReadResult(
            await workspace_read_file(
                WorkspaceReadFileArguments(
                    path=normalized.path,
                    start_line=normalized.start_line,
                    max_lines=normalized.max_lines,
                    max_bytes=normalized.max_bytes,
                ),
                context,
                control,
            )
        )
    if normalized.operation == "glob":
        return WorkspaceReadResult(
            await workspace_glob(
                WorkspaceGlobArguments(
                    pattern=normalized.pattern or "",
                    base_path=normalized.base_path,
                    max_results=normalized.max_results,
                ),
                context,
                control,
            )
        )
    return WorkspaceReadResult(
        await workspace_grep(
            WorkspaceGrepArguments(
                pattern=normalized.pattern or "",
                base_path=normalized.base_path,
                file_glob=normalized.file_glob,
                fixed_string=normalized.fixed_string,
                case_sensitive=normalized.case_sensitive,
                context_lines=normalized.context_lines,
                max_matches=normalized.max_matches,
            ),
            context,
            control,
        )
    )


async def workspace_mkdir(
    arguments: WorkspaceMkdirArguments | dict,
    context,
    control,
) -> WorkspaceMkdirResult:
    """Create a directory inside the conversation workspace."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceMkdirArguments,
    ) -> WorkspaceMkdirResult:
        raw = store.mkdir(conversation.id, args.path, parents=args.parents)
        return WorkspaceMkdirResult.model_validate(raw)

    return await _run_workspace_op(
        arguments, WorkspaceMkdirArguments, context, control, mutating=True, fn=_exec
    )


async def workspace_write_file(
    arguments: WorkspaceWriteFileArguments | dict,
    context,
    control,
) -> WorkspaceWriteFileResult:
    """Atomically write a UTF-8 text file inside the conversation workspace."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceWriteFileArguments,
    ) -> WorkspaceWriteFileResult:
        raw = store.write_file(
            conversation.id,
            args.path,
            args.content,
            create_parents=args.create_parents,
            expected_sha256=args.expected_sha256,
        )
        return WorkspaceWriteFileResult.model_validate(raw)

    return await _run_workspace_op(
        arguments, WorkspaceWriteFileArguments, context, control, mutating=True, fn=_exec
    )


async def workspace_edit_file(
    arguments: WorkspaceEditFileArguments | dict,
    context,
    control,
) -> WorkspaceEditFileResult:
    """Apply a unique string replacement or inclusive line-range edit."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceEditFileArguments,
    ) -> WorkspaceEditFileResult:
        raw = store.edit_file(
            conversation.id,
            args.path,
            old_text=args.old_text,
            new_text=args.new_text,
            start_line=args.start_line,
            end_line=args.end_line,
            expected_sha256=args.expected_sha256,
        )
        diff: str = raw["diff"]
        diff_truncated = bool(raw["diff_truncated"])
        # Quarter-trim ladder on the diff, largest first, ending with the
        # empty diff - the same order the original loop walked.
        states: list[str] = [diff]
        text = diff
        while text:
            text = text[:-max(1, len(text) // 4)]
            states.append(text)

        def build(count: int) -> WorkspaceEditFileResult:
            step = build.count - count
            return WorkspaceEditFileResult(
                path=raw["path"],
                sha256=raw["sha256"],
                previous_sha256=raw["previous_sha256"],
                diff=states[step],
                diff_truncated=diff_truncated if step == 0 else True,
                bytes_written=raw["bytes_written"],
            )

        build.count = len(states) - 1
        return _fit_under_limit(build, manifest_result_limit("workspace_edit_file"))

    return await _run_workspace_op(
        arguments, WorkspaceEditFileArguments, context, control, mutating=True, fn=_exec
    )


async def workspace_delete(
    arguments: WorkspaceDeleteArguments | dict,
    context,
    control,
) -> WorkspaceDeleteResult:
    """Delete a file or directory inside the conversation workspace."""

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceDeleteArguments,
    ) -> WorkspaceDeleteResult:
        raw = store.delete(conversation.id, args.path, recursive=args.recursive)
        return WorkspaceDeleteResult.model_validate(raw)

    return await _run_workspace_op(
        arguments, WorkspaceDeleteArguments, context, control, mutating=True, fn=_exec
    )


async def workspace_move(
    arguments: WorkspaceMoveArguments | dict,
    context,
    control,
) -> WorkspaceMoveResult:
    """Move or rename a file or directory inside the conversation workspace.

    Overwriting an existing file requires `expected_sha256`, the digest of its
    current bytes; a mismatch refuses the move instead of clobbering it.
    """

    def _exec(
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceMoveArguments,
    ) -> WorkspaceMoveResult:
        raw = store.move(
            conversation.id,
            args.src_path,
            args.dst_path,
            overwrite=args.overwrite,
            expected_sha256=args.expected_sha256,
        )
        return WorkspaceMoveResult.model_validate(raw)

    return await _run_workspace_op(
        arguments, WorkspaceMoveArguments, context, control, mutating=True, fn=_exec
    )


async def workspace_fs(
    arguments: WorkspaceFsArguments | dict,
    context,
    control,
) -> WorkspaceFsResult:
    """Dispatch one filesystem operation inside the conversation workspace.

    Review S1: ``workspace_fs`` is the single mutating-filesystem
    capability; the ``operation`` field picks one of the three
    per-operation handlers. The merged arguments are re-scoped to the
    operation's own argument model before delegating, so every handler
    keeps its own tombstone door, archive check, and quota enforcement
    untouched.

    Merged-argument contract: the fields of the operations other than the
    selected one are accepted and ignored - permissive inertness, not a
    widened capability. Rejection is not model-expressible: the provider
    normalizer (``providers/openai.py`` ``_normalize_arguments``) restores
    every optional field before validation, so ``model_fields_set`` is
    always full and cannot distinguish a model-sent field from a restored
    default. The re-scoping below reads only the selected operation's
    fields, which is what keeps the ignored fields inert.
    """
    try:
        normalized = (
            arguments
            if isinstance(arguments, WorkspaceFsArguments)
            else WorkspaceFsArguments.model_validate(arguments)
        )
    except ValueError as exc:
        raise WorkspaceToolError("invalid_arguments") from exc

    if normalized.operation == "mkdir":
        return WorkspaceFsResult(
            await workspace_mkdir(
                WorkspaceMkdirArguments(
                    path=normalized.path,
                    parents=normalized.parents,
                ),
                context,
                control,
            )
        )
    if normalized.operation == "move":
        return WorkspaceFsResult(
            await workspace_move(
                WorkspaceMoveArguments(
                    src_path=normalized.src_path or "",
                    dst_path=normalized.dst_path or "",
                    overwrite=normalized.overwrite,
                    expected_sha256=normalized.expected_sha256,
                ),
                context,
                control,
            )
        )
    return WorkspaceFsResult(
        await workspace_delete(
            WorkspaceDeleteArguments(
                path=normalized.path,
                recursive=normalized.recursive,
            ),
            context,
            control,
        )
    )


async def workspace_register_artifact(
    arguments: WorkspaceRegisterArtifactArguments | dict,
    context,
    control,
) -> WorkspaceRegisterArtifactResult:
    """Snapshot a regular workspace file into immutable artifact storage."""
    from .registration import (
        WorkspaceRegistrationError,
        register_workspace_file_as_artifact,
    )

    def _exec(
        db,
        store: ConversationWorkspaceStore,
        conversation: Conversation,
        args: WorkspaceRegisterArtifactArguments,
    ) -> WorkspaceRegisterArtifactResult:
        operation_id = getattr(context, "operation_id", None)
        claim = getattr(context, "claim", None)
        run_id = getattr(context, "run_id", None)
        if run_id is None and claim is not None:
            run_id = getattr(claim, "run_id", None)
        # Review C5: the idempotency key is the artifact's alias scope, so the
        # registered file is keyed by the display name the step declared (the
        # workspace leaf by default). reserve_artifact accepts "<uuid>:<alias>"
        # for analysis outputs; a None operation keeps the uuid4 fallback.
        display_name = (
            args.display_name
            if args.display_name is not None
            else args.path.split("/")[-1]
        )
        request_key = (
            f"{operation_id}:{display_name}" if operation_id is not None else None
        )
        try:
            artifact = register_workspace_file_as_artifact(
                db,
                user_id=conversation.user_id,
                conversation_id=conversation.id,
                relative_path=args.path,
                display_name=args.display_name,
                media_type=args.media_type,
                kind="analysis_output",
                source="tool",
                request_key=request_key,
                originating_run_id=run_id,
                originating_operation_id=operation_id,
                workspace_store=store,
                artifact_store=getattr(context, "artifact_store", None),
            )
            db.commit()
        except WorkspaceRegistrationError as exc:
            db.rollback()
            if exc.code in WorkspaceToolError._MESSAGES:
                raise WorkspaceToolError(exc.code) from exc
            if exc.code in ("invalid_artifact_name", "invalid_idempotency_key"):
                raise WorkspaceToolError("invalid_arguments") from exc
            raise WorkspaceToolError("artifact_storage_unavailable") from exc
        return WorkspaceRegisterArtifactResult(
            path=args.path,
            artifact_id=artifact.id,
            name=artifact.display_name,
            media_type=artifact.media_type,
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
            kind=artifact.kind,
            source=artifact.source,
            status=artifact.status,
        )

    return await _run_workspace_op(
        arguments,
        WorkspaceRegisterArtifactArguments,
        context,
        control,
        mutating=True,
        fn=_exec,
        needs_db=True,
    )
