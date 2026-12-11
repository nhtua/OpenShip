"""Bounded pull consumer syncing uploaded artifacts into conversation workspaces."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import posixpath
import re
import uuid

from fastapi import HTTPException
from nats.errors import TimeoutError as NatsTimeoutError
from sqlalchemy.exc import SQLAlchemyError

from ..artifacts.filesystem import ArtifactStorageError
from ..artifacts.maintenance import configured_store
from ..artifacts.models import Artifact
from ..chat.models import Conversation
from ..database.session import SessionLocal
from ..events.service import append_event
from ..runs.models import Event
from ..workspace.factory import build_workspace_store
from ..workspace.models import Project
from ..workspace.posix import _TMP_PREFIX
from ..workspace.store import ConversationWorkspaceStore, WorkspaceStoreError
from .executor import ExecutionPool
from .models import MessageTransportState
from .topology import (
    WORKSPACE_SYNC_CONSUMER,
    TopologyCompatibilityError,
    ensure_topology,
)

logger = logging.getLogger(__name__)

# An immutable upload can never fit these caps, so redelivery cannot help:
# settling them with ack stops the durable burning its max_deliver budget.
# `already_exists` joins them for the same reason: it means the leaf is held by
# foreign bytes and the collision fallback hit the same state, which the sync
# consumer can no more resolve by retrying than it can shrink the caps. The
# upload stays visible in the file list; a later change to the workspace is
# picked up by the next `artifact.created` delivery.
_PERMANENT_WORKSPACE_CODES = frozenset(
    {"quota_exceeded", "file_too_large", "invalid_path", "already_exists"}
)


class _SlotResource:
    """Thread-owned cleanup hook for this session-per-operation consumer."""

    def close(self):
        return None


def default_workspace_store() -> ConversationWorkspaceStore:
    """Build the configured per-conversation POSIX workspace store."""
    return build_workspace_store()


def _read_gate(_resource, session_factory):
    try:
        with session_factory() as db:
            state = db.get(MessageTransportState, 1)
            return (
                state.installation_id if state else None,
                bool(state and state.active and state.execution_open),
            )
    except SQLAlchemyError:
        return None, False


def _sanitize_upload_filename(display_name: str | None, artifact_id: uuid.UUID) -> str:
    raw = (display_name or "").replace("\\", "/")
    base = raw.rsplit("/", 1)[-1].strip()
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if (
        not sanitized
        or not sanitized.strip(".")
        or sanitized in {".", ".."}
        or sanitized.startswith(_TMP_PREFIX)
    ):
        return f"upload-{artifact_id.hex[:8]}"
    stem, ext = posixpath.splitext(sanitized)
    if len(ext) > 32:
        ext = ext[:32]
    max_stem = 200 - len(ext)
    if len(stem) > max_stem:
        stem = stem[:max_stem]
    if not stem or not stem.strip(".") or stem in {".", ".."}:
        return f"upload-{artifact_id.hex[:8]}{ext}"
    return f"{stem}{ext}"


def _sync_event_exists(db, artifact: Artifact) -> bool:
    """True when this artifact's workspace.file_synced event is already durable."""
    rows = (
        db.query(Event)
        .filter(
            Event.conversation_id == artifact.conversation_id,
            Event.type == "workspace.file_synced",
            # Narrow in SQL first: a redelivered message must not parse this
            # conversation's whole event history to answer one idempotency check.
            Event.payload.like(f'%{artifact.id}%'),
        )
        .all()
    )
    for row in rows:
        try:
            payload = json.loads(row.payload) if row.payload else {}
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(payload, dict) and payload.get("artifact_id") == str(artifact.id):
            return True
    return False


def _process_message(
    _resource,
    session_factory,
    artifact_store_factory,
    workspace_store_factory,
    raw_data: bytes,
) -> tuple[str, str]:
    try:
        envelope = json.loads(raw_data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError, TypeError):
        logger.warning("workspace_sync_invalid_message_json")
        return ("ack", "malformed_payload")
    if not isinstance(envelope, dict) or not isinstance(envelope.get("event_id"), str):
        logger.warning("workspace_sync_missing_event_id")
        return ("ack", "malformed_payload")
    try:
        event_id = uuid.UUID(envelope["event_id"])
    except (ValueError, TypeError, AttributeError):
        logger.warning("workspace_sync_invalid_event_id")
        return ("ack", "malformed_payload")

    with session_factory() as db:
        try:
            event = db.get(Event, event_id)
            if event is None or event.type != "artifact.created":
                return ("ack", "ignored_event")

            try:
                payload = json.loads(event.payload) if event.payload else {}
            except (json.JSONDecodeError, TypeError):
                logger.warning("workspace_sync_invalid_event_payload event_id=%s", event_id)
                return ("ack", "malformed_event_payload")
            if not isinstance(payload, dict) or not isinstance(
                payload.get("artifact_id"), str
            ):
                logger.warning("workspace_sync_missing_artifact_id event_id=%s", event_id)
                return ("ack", "malformed_event_payload")
            try:
                artifact_id = uuid.UUID(payload["artifact_id"])
            except (ValueError, TypeError, AttributeError):
                logger.warning("workspace_sync_invalid_artifact_id event_id=%s", event_id)
                return ("ack", "malformed_event_payload")

            artifact = db.get(Artifact, artifact_id)
            if (
                artifact is None
                or artifact.kind != "upload"
                or artifact.status != "ready"
            ):
                return ("ack", "ignored_artifact")

            conversation = db.get(Conversation, artifact.conversation_id)
            project = db.get(Project, artifact.project_id)
            if (
                conversation is None
                or project is None
                or conversation.archived_at is not None
                or project.archived_at is not None
            ):
                return ("ack", "inactive_scope")

            artifact_store = artifact_store_factory()
            workspace_store = workspace_store_factory()
            safe_name = _sanitize_upload_filename(artifact.display_name, artifact.id)
            primary_path = f"uploads/{safe_name}"
            stem, ext = posixpath.splitext(safe_name)
            fallback_path = f"uploads/{stem}-{artifact.id.hex[:8]}{ext}"

            with artifact_store.open_verified(artifact) as stream:
                try:
                    result = workspace_store.copy_verified_file(
                        artifact.conversation_id,
                        primary_path,
                        stream,
                        expected_sha256=artifact.sha256,
                        overwrite=False,
                    )
                except WorkspaceStoreError as exc:
                    if exc.code != "already_exists":
                        raise
                    stream.seek(0)
                    result = workspace_store.copy_verified_file(
                        artifact.conversation_id,
                        fallback_path,
                        stream,
                        expected_sha256=artifact.sha256,
                        overwrite=False,
                    )

            if result.get("unchanged") and _sync_event_exists(db, artifact):
                return ("ack", "already_synced")

            append_event(
                db=db,
                conversation_id=artifact.conversation_id,
                run_id=None,
                event_type="workspace.file_synced",
                payload={
                    "schema_version": 1,
                    "artifact_id": str(artifact.id),
                    "workspace_path": result["path"],
                    "sha256": artifact.sha256,
                },
            )
            db.commit()
            return ("ack", "synced")
        except WorkspaceStoreError as error:
            db.rollback()
            if error.code in _PERMANENT_WORKSPACE_CODES:
                logger.warning("workspace_sync_permanent_rejection code=%s", error.code)
                return ("ack", "sync_rejected")
            logger.warning(
                "workspace_sync_retryable_failure type=%s code=%s",
                type(error).__name__,
                error.code,
            )
            return ("nak", type(error).__name__)
        except (SQLAlchemyError, ArtifactStorageError, OSError) as error:
            db.rollback()
            logger.warning(
                "workspace_sync_retryable_failure type=%s", type(error).__name__
            )
            return ("nak", type(error).__name__)
        except (ValueError, TypeError, HTTPException) as error:
            db.rollback()
            logger.warning(
                "workspace_sync_permanent_failure type=%s", type(error).__name__
            )
            return ("ack", type(error).__name__)


class WorkspaceSyncConsumer:
    """Sync uploaded artifacts from OS_EVENTS into conversation workspaces."""

    def __init__(
        self,
        client,
        *,
        session_factory=SessionLocal,
        artifact_store_factory=configured_store,
        workspace_store_factory=default_workspace_store,
        fetch_timeout: float = 1.0,
        retry_interval: float = 0.25,
        ack_timeout: float = 2.0,
    ):
        for duration in (fetch_timeout, retry_interval, ack_timeout):
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError(
                    "workspace sync consumer timing must be positive and finite"
                )
        self._client = client
        self._js = client.jetstream(timeout=ack_timeout)
        self._session_factory = session_factory
        self._artifact_store_factory = artifact_store_factory
        self._workspace_store_factory = workspace_store_factory
        self._fetch_timeout = fetch_timeout
        self._retry_interval = retry_interval
        self._ack_timeout = ack_timeout
        self._installation_id: uuid.UUID | None = None
        self._checked_reconnect: int | None = None
        self._pool = ExecutionPool(1, _SlotResource)
        self._metadata = ExecutionPool(1, _SlotResource)
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready

    async def _pause(self, stop: asyncio.Event):
        try:
            await asyncio.wait_for(stop.wait(), self._retry_interval)
        except TimeoutError:
            pass

    async def _fetch_allowed(self) -> bool:
        if not getattr(self._client, "is_connected", True):
            self._checked_reconnect = None
            return False
        stats = getattr(self._client, "stats", {"reconnects": 0})
        reconnect = stats["reconnects"]
        async with self._metadata.reserve() as slot:
            installation_id, execution_open = await slot.run(
                _read_gate, self._session_factory
            )
        if installation_id is None:
            return False
        if self._installation_id not in (None, installation_id):
            raise TopologyCompatibilityError("installation identity changed")
        self._installation_id = installation_id
        if self._checked_reconnect != reconnect:
            report = await ensure_topology(
                apply=False, js=self._js, installation_id=installation_id
            )
            if not report.ready:
                raise TopologyCompatibilityError("workspace sync topology is not ready")
            self._checked_reconnect = reconnect
        return (
            execution_open
            and getattr(self._client, "is_connected", True)
            and getattr(self._client, "stats", {"reconnects": 0})["reconnects"]
            == self._checked_reconnect
        )

    async def _ack(self, message) -> None:
        try:
            if hasattr(message, "ack_sync"):
                await message.ack_sync(timeout=self._ack_timeout)
            else:
                await message.ack()
        except Exception as error:  # noqa: BLE001 - settlement retry is broker-managed
            logger.warning(
                "workspace_sync_ack_unconfirmed type=%s", type(error).__name__
            )

    async def _nak(self, message, *, delay: float = 1.0) -> None:
        try:
            await message.nak(delay=delay)
        except Exception as error:  # noqa: BLE001 - settlement retry is broker-managed
            logger.warning(
                "workspace_sync_nak_unconfirmed type=%s", type(error).__name__
            )

    async def _handle(self, slot, message) -> None:
        try:
            action, _reason = await slot.run(
                _process_message,
                self._session_factory,
                self._artifact_store_factory,
                self._workspace_store_factory,
                message.data,
            )
        except Exception as error:  # noqa: BLE001 - retain delivery on unexpected error
            logger.warning(
                "workspace_sync_delivery_unconfirmed type=%s", type(error).__name__
            )
            await self._nak(message, delay=1.0)
            return

        if action == "ack":
            await self._ack(message)
        else:
            await self._nak(message, delay=1.0)

    async def _subscribe(self):
        stream, consumer = WORKSPACE_SYNC_CONSUMER
        if hasattr(self._js, "pull_subscribe_bind"):
            return await self._js.pull_subscribe_bind(
                stream=stream,
                consumer=consumer,
                pending_msgs_limit=1,
                pending_bytes_limit=16 * 1024,
            )
        return await self._js.pull_subscribe(
            "openship.*.v1.event.>",
            durable=consumer,
            stream=stream,
        )

    async def run(self, stop: asyncio.Event):
        """Bind to the workspace sync durable after topology and gate checks pass."""
        subscription = None
        try:
            while not stop.is_set():
                try:
                    if await self._fetch_allowed():
                        break
                except Exception as error:  # noqa: BLE001 - retry readiness safely
                    self._checked_reconnect = None
                    logger.warning(
                        "workspace_sync_consumer_not_ready type=%s",
                        type(error).__name__,
                    )
                await self._pause(stop)
            if stop.is_set():
                return
            subscription = await self._subscribe()
            self._ready = True
            while not stop.is_set():
                async with self._pool.reserve() as slot:
                    try:
                        fetch_allowed = await self._fetch_allowed()
                    except Exception as error:  # noqa: BLE001 - retry on reconnect/gate error
                        self._checked_reconnect = None
                        logger.warning(
                            "workspace_sync_gate_unavailable type=%s",
                            type(error).__name__,
                        )
                        await self._pause(stop)
                        continue
                    if not fetch_allowed:
                        await self._pause(stop)
                        continue
                    try:
                        messages = await subscription.fetch(
                            batch=1, timeout=self._fetch_timeout
                        )
                    except NatsTimeoutError:
                        continue
                    except Exception as error:  # noqa: BLE001 - reconnect rechecks topology
                        self._checked_reconnect = None
                        logger.warning(
                            "workspace_sync_fetch_unavailable type=%s",
                            type(error).__name__,
                        )
                        await self._pause(stop)
                        continue
                    if messages:
                        await self._handle(slot, messages[0])
        finally:
            self._ready = False
            results = await asyncio.gather(
                *((subscription.unsubscribe(),) if subscription is not None else ()),
                self._pool.close(),
                self._metadata.close(),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    logger.warning(
                        "workspace_sync_consumer_cleanup_failed type=%s",
                        type(result).__name__,
                    )
