"""Shared construction of the configured per-conversation workspace store.

Every runtime door that touches conversation workspace bytes (HTTP routes,
artifact registration, the workspace-sync consumer, the durable worker, sandbox
create, workspace purge) builds its store here, so the storage identity rule is
stated once.
"""

from __future__ import annotations

import uuid
from functools import lru_cache

from ..config import settings
from .store import ConversationWorkspaceStore

_STORE_LIMITS = (
    "workspace_max_bytes", "workspace_max_files", "workspace_max_file_bytes",
    "workspace_grep_max_files", "workspace_grep_max_bytes", "workspace_grep_timeout_seconds",
)


def configured_workspace_identity() -> uuid.UUID | None:
    """The `.storage-id` the configured workspace root must carry, if any.

    The unified root (`ARTIFACT_ROOT` unset) is the anchor shared with artifact
    storage, so the workspace tree is bound to the configured identity: a root
    repointed at another installation's tree then fails ``verify()``. Under the
    ``ARTIFACT_ROOT`` override the anchor moves with the artifact store, so the
    workspace tree carries no marker and stays unbound.
    """
    return settings.artifact_storage_id if settings.artifact_root is None else None


def _store_key() -> tuple:
    """Every setting the store reads. A changed setting is a different store."""
    return (
        settings.workspace_root,
        configured_workspace_identity(),
        tuple(getattr(settings, name) for name in _STORE_LIMITS),
    )


@lru_cache(maxsize=8)
def _cached_store(key: tuple) -> ConversationWorkspaceStore:
    del key  # the cached value is fully determined by the key
    return ConversationWorkspaceStore(
        settings.workspace_root,
        storage_id=configured_workspace_identity(),
        max_bytes=settings.workspace_max_bytes,
        max_files=settings.workspace_max_files,
        max_file_bytes=settings.workspace_max_file_bytes,
        grep_max_files=settings.workspace_grep_max_files,
        grep_max_bytes=settings.workspace_grep_max_bytes,
        grep_timeout_seconds=settings.workspace_grep_timeout_seconds,
    )


def build_workspace_store() -> ConversationWorkspaceStore:
    """One store per process per configuration.

    The per-conversation lock in `store.py` is the serialization point, and a
    store built per call keeps that lock to itself.
    """
    return _cached_store(_store_key())
