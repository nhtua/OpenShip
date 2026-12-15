"""Strict bounded contracts for persistent conversation workspaces."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictBool,
    StrictInt,
    model_validator,
)

from src.openship.sandboxes.contracts import OutputMediaType


class WorkspaceContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class WorkspaceQuotaSummary(WorkspaceContract):
    committed_bytes: int = Field(ge=0)
    committed_count: int = Field(ge=0)
    reserved_bytes: int = Field(ge=0)
    reserved_count: int = Field(ge=0)
    max_bytes: int = Field(ge=1)
    max_count: int = Field(ge=1)


class WorkspaceSummary(WorkspaceContract):
    id: UUID
    conversation_id: UUID
    project_id: UUID
    schema_version: Literal[1] = 1
    storage_id: UUID
    status: Literal["available", "unavailable", "deleted"]
    created_at: datetime
    quota: WorkspaceQuotaSummary
    # The tree's own bytes and file count (`store.conversation_usage`), beside the
    # artifact door's quota ledger: the numbers a workspace write is checked against.
    fs_bytes: int = Field(ge=0)
    fs_files: int = Field(ge=0)


class WorkspaceListDirArguments(WorkspaceContract):
    path: str = Field(default=".", min_length=1, max_length=1024)
    depth: StrictInt = Field(default=1, ge=1, le=20)
    limit: StrictInt = Field(default=100, ge=1, le=500)
    cursor: str | None = Field(default=None, max_length=1024)


class WorkspaceDirEntry(WorkspaceContract):
    path: str
    name: str
    type: Literal["file", "dir"]
    size: int = Field(ge=0)


class WorkspaceListDirResult(WorkspaceContract):
    path: str
    entries: tuple[WorkspaceDirEntry, ...]
    truncated: bool
    next_cursor: str | None = None
    # Entries the store's filters skipped: reserved names and symlinks. Defaulted
    # so a caller that reports only the listed entries stays valid.
    hidden_entries: int = Field(default=0, ge=0)


class WorkspaceReadFileArguments(WorkspaceContract):
    path: str = Field(min_length=1, max_length=1024)
    start_line: StrictInt = Field(default=1, ge=1)
    max_lines: StrictInt = Field(default=200, ge=1, le=2000)
    max_bytes: StrictInt = Field(default=12288, ge=1, le=16 * 1024)


class WorkspaceReadFileResult(WorkspaceContract):
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=0)
    total_lines: int = Field(ge=0)
    truncated: bool
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    content: str


class WorkspaceGlobArguments(WorkspaceContract):
    pattern: str = Field(min_length=1, max_length=512)
    base_path: str = Field(default=".", min_length=1, max_length=1024)
    max_results: StrictInt = Field(default=200, ge=1, le=500)


class WorkspaceGlobResult(WorkspaceContract):
    base_path: str
    pattern: str
    matches: tuple[str, ...]
    truncated: bool


class WorkspaceGrepArguments(WorkspaceContract):
    pattern: str = Field(min_length=1, max_length=512)
    base_path: str = Field(default=".", min_length=1, max_length=1024)
    file_glob: str | None = Field(default=None, min_length=1, max_length=512)
    fixed_string: StrictBool = True
    case_sensitive: StrictBool = True
    context_lines: StrictInt = Field(default=0, ge=0, le=5)
    max_matches: StrictInt = Field(default=50, ge=1, le=200)


class WorkspaceGrepMatch(WorkspaceContract):
    path: str
    line: int = Field(ge=1)
    text: str
    before: tuple[str, ...] | None = None
    after: tuple[str, ...] | None = None


class WorkspaceGrepResult(WorkspaceContract):
    base_path: str
    pattern: str
    matches: tuple[WorkspaceGrepMatch, ...]
    files_scanned: int = Field(ge=0)
    bytes_scanned: int = Field(ge=0)
    truncated: bool


class WorkspaceReadArguments(WorkspaceContract):
    """The merged read-family arguments: `operation` picks the field set.

    Review S1 collapsed list_dir, read_file, glob, and grep into one
    ``workspace_read`` capability. Every field keeps its per-operation
    bound. The validator enforces each operation's required fields by
    value, so the door stays as strict as the four it replaces even after
    the provider normalizer restores defaults: ``read_file`` requires a
    non-null ``path`` and ``glob``/``grep`` require a non-null ``pattern``.
    ``list_dir`` defaults ``path`` to the workspace root in the dispatcher.

    Merged-argument contract: ``operation`` selects the field set, and the
    fields of the other operations are accepted and ignored - permissive
    inertness, not a widened capability. A ``read_file`` call carrying
    ``pattern`` still just reads the file; the stray field changes nothing,
    because the dispatcher re-reads only the selected operation's fields.
    The door cannot reject cross-operation fields model-side: the provider
    normalizer (``providers/openai.py`` ``_normalize_arguments``) restores
    every optional field to its default before validation, so
    ``model_fields_set`` is always full and cannot tell a model-sent field
    from a restored default.
    """

    operation: Literal["list_dir", "read_file", "glob", "grep"]
    # list_dir fields
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    depth: StrictInt = Field(default=1, ge=1, le=20)
    limit: StrictInt = Field(default=100, ge=1, le=500)
    cursor: str | None = Field(default=None, max_length=1024)
    # read_file fields
    start_line: StrictInt = Field(default=1, ge=1)
    max_lines: StrictInt = Field(default=200, ge=1, le=2000)
    max_bytes: StrictInt = Field(default=12288, ge=1, le=16 * 1024)
    # glob and grep fields
    pattern: str | None = Field(default=None, min_length=1, max_length=512)
    base_path: str = Field(default=".", min_length=1, max_length=1024)
    max_results: StrictInt = Field(default=200, ge=1, le=500)
    # grep-only fields
    file_glob: str | None = Field(default=None, min_length=1, max_length=512)
    fixed_string: StrictBool = True
    case_sensitive: StrictBool = True
    context_lines: StrictInt = Field(default=0, ge=0, le=5)
    max_matches: StrictInt = Field(default=50, ge=1, le=200)

    @model_validator(mode="after")
    def _validate_operation_requirements(self) -> WorkspaceReadArguments:
        if self.operation == "read_file" and self.path is None:
            raise ValueError("read_file requires path")
        if self.operation in ("glob", "grep") and self.pattern is None:
            raise ValueError(f"{self.operation} requires pattern")
        return self


class WorkspaceReadResult(
    RootModel[
        WorkspaceListDirResult
        | WorkspaceReadFileResult
        | WorkspaceGlobResult
        | WorkspaceGrepResult
    ]
):
    """The merged read-family result: one of the four per-operation results.

    Every member is strict with ``extra="forbid"`` and the members' field
    sets are pairwise incompatible, so the smart union resolves each result
    back to exactly its operation's model.
    """


class WorkspaceMkdirArguments(WorkspaceContract):
    path: str = Field(min_length=1, max_length=1024)
    parents: StrictBool = True


class WorkspaceMkdirResult(WorkspaceContract):
    path: str
    created: bool


class WorkspaceWriteFileArguments(WorkspaceContract):
    path: str = Field(min_length=1, max_length=1024)
    content: str
    create_parents: StrictBool = True
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class WorkspaceWriteFileResult(WorkspaceContract):
    path: str
    bytes_written: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created: bool


class WorkspaceEditFileArguments(WorkspaceContract):
    path: str = Field(min_length=1, max_length=1024)
    old_text: str | None = None
    new_text: str | None = None
    start_line: StrictInt | None = Field(default=None, ge=1)
    end_line: StrictInt | None = Field(default=None, ge=1)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_edit_mode(self) -> WorkspaceEditFileArguments:
        if self.new_text is None:
            raise ValueError("new_text must be provided")
        if self.old_text is not None and (
            self.start_line is not None or self.end_line is not None
        ):
            raise ValueError("cannot specify both old_text and start_line/end_line")
        if self.old_text is None and self.start_line is None:
            raise ValueError("must specify either old_text or start_line")
        return self


class WorkspaceEditFileResult(WorkspaceContract):
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    previous_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    diff: str
    diff_truncated: bool
    bytes_written: int = Field(ge=0)


class WorkspaceDeleteArguments(WorkspaceContract):
    path: str = Field(min_length=1, max_length=1024)
    recursive: StrictBool = False


class WorkspaceDeleteResult(WorkspaceContract):
    path: str
    deleted: bool


class WorkspaceMoveArguments(WorkspaceContract):
    src_path: str = Field(min_length=1, max_length=1024)
    dst_path: str = Field(min_length=1, max_length=1024)
    overwrite: StrictBool = False
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class WorkspaceMoveResult(WorkspaceContract):
    src_path: str
    dst_path: str
    moved: bool


class WorkspaceFsArguments(WorkspaceContract):
    """The merged filesystem-family arguments: `operation` picks the field set.

    Review S1 collapsed mkdir, move, and delete into one ``workspace_fs``
    capability. Every field keeps its per-operation bound. The validator
    enforces each operation's required fields by value: ``mkdir`` and
    ``delete`` require a non-null ``path``, ``move`` requires non-null
    ``src_path`` and ``dst_path``.

    Merged-argument contract: ``operation`` selects the field set, and the
    fields of the other operations are accepted and ignored - permissive
    inertness, not a widened capability. An ``mkdir`` call carrying
    ``src_path``/``dst_path`` still just creates the directory; the stray
    move fields change nothing, because the dispatcher re-reads only the
    selected operation's fields. The door cannot reject cross-operation
    fields model-side: the provider normalizer (``providers/openai.py``
    ``_normalize_arguments``) restores every optional field to its default
    before validation, so ``model_fields_set`` is always full and cannot
    tell a model-sent field from a restored default.
    """

    operation: Literal["mkdir", "move", "delete"]
    # mkdir and delete fields
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    parents: StrictBool = True
    recursive: StrictBool = False
    # move fields
    src_path: str | None = Field(default=None, min_length=1, max_length=1024)
    dst_path: str | None = Field(default=None, min_length=1, max_length=1024)
    overwrite: StrictBool = False
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_operation_requirements(self) -> WorkspaceFsArguments:
        if self.operation in ("mkdir", "delete") and self.path is None:
            raise ValueError(f"{self.operation} requires path")
        if self.operation == "move" and (
            self.src_path is None or self.dst_path is None
        ):
            raise ValueError("move requires src_path and dst_path")
        return self


class WorkspaceFsResult(
    RootModel[WorkspaceMkdirResult | WorkspaceMoveResult | WorkspaceDeleteResult]
):
    """The merged filesystem-family result: one of the three per-operation results.

    Every member is strict with ``extra="forbid"`` and the members' field
    sets are pairwise incompatible, so the smart union resolves each result
    back to exactly its operation's model.
    """


class WorkspaceRegisterArtifactRequest(WorkspaceContract):
    path: str = Field(min_length=1, max_length=1024)
    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    media_type: str | None = Field(default=None, min_length=1, max_length=127)
    request_key: str | None = Field(default=None, min_length=1, max_length=255)


class WorkspaceRegisterArtifactArguments(WorkspaceContract):
    path: str = Field(min_length=1, max_length=1024)
    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    media_type: OutputMediaType | None = None


class WorkspaceRegisterArtifactResult(WorkspaceContract):
    path: str
    artifact_id: UUID
    name: str = Field(min_length=1, max_length=255)
    media_type: str = Field(min_length=1, max_length=127)
    size_bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Literal["search_result", "upload", "cloud_observation", "analysis_output"]
    source: str = Field(min_length=1, max_length=32)
    status: Literal["staging", "ready", "deleting", "deleted", "unavailable"]
