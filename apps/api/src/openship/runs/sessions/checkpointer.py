"""Transactionally guarded LangGraph PostgreSQL checkpoint saver."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
)
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection, Cursor
from psycopg.rows import DictRow, dict_row

from .ownership import SessionOwner


class OwnershipError(RuntimeError):
    """The writer no longer owns a live, eligible session."""


class GuardedPostgresSaver(PostgresSaver):
    """Maintained PostgreSQL codecs/SQL with strict owner-checked transactions."""

    def __init__(self, conn: Connection, *, owner: SessionOwner) -> None:
        super().__init__(conn)
        self.owner = owner
        self._guard_lock = threading.RLock()
        self._active_cursor: Cursor[DictRow] | None = None

    @contextmanager
    def _cursor(self, *, pipeline: bool = False) -> Iterator[Cursor[DictRow]]:
        # Superclass put()/put_writes() acquire their own cursor. Reuse this
        # cursor while our explicit outer transaction is active.
        if self._active_cursor is not None:
            yield self._active_cursor
            return
        with self.lock, self.conn.cursor(binary=True, row_factory=dict_row) as cur:
            yield cur

    def _validate_owner(self, cur: Cursor[DictRow]) -> None:
        cur.execute(
            """
            SELECT 1
              FROM conversation_sessions s
              JOIN runs r ON r.id = s.owner_run_id
              JOIN run_jobs j ON j.run_id = r.id
             WHERE s.id = %s AND s.epoch = %s
               AND s.owner_run_id = %s AND s.owner_fence = %s
               AND r.session_id = s.id AND r.fence = %s
               AND r.status = 'running' AND j.fence = %s
               AND j.lease_until > clock_timestamp()
             FOR UPDATE OF s, r, j
            """,
            (
                self.owner.session_id,
                self.owner.epoch,
                self.owner.run_id,
                self.owner.fence,
                self.owner.fence,
                self.owner.fence,
            ),
        )
        if cur.fetchone() is None:
            raise OwnershipError("session owner or live run lease is unavailable")

    def _write_transaction(self, operation):
        with (
            self._guard_lock,
            self.conn.transaction(),
            self.conn.cursor(binary=True, row_factory=dict_row) as cur,
        ):
            self._active_cursor = cur
            try:
                self._validate_owner(cur)
                result = operation()
                self._validate_owner(cur)
                return result
            finally:
                self._active_cursor = None

    @staticmethod
    def _digest(value: Any) -> str:
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        configurable = config["configurable"]
        session_id = str(self.owner.session_id)
        if configurable.get("thread_id") != session_id:
            raise OwnershipError("checkpoint thread does not match session")

        def write() -> RunnableConfig:
            cur = self._active_cursor
            assert cur is not None
            cur.execute(
                "SELECT accepted_checkpoint_id, accepted_head_id FROM conversation_sessions WHERE id = %s",
                (self.owner.session_id,),
            )
            head = cur.fetchone()
            if head is None or configurable.get("checkpoint_id") != head["accepted_checkpoint_id"]:
                raise OwnershipError("checkpoint parent is not the accepted head")

            # Invoke the upstream implementation while its cursor is routed to
            # this same transaction.
            PostgresSaver.put(self, config, checkpoint, metadata, new_versions)
            payload_digest = self._digest((checkpoint, metadata, new_versions))
            parent_id = configurable.get("checkpoint_id")
            cur.execute(
                """
                INSERT INTO session_checkpoint_receipts
                    (session_id, parent_checkpoint_id, checkpoint_id, write_digest, checkpoint_digest)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (self.owner.session_id, parent_id, checkpoint["id"], "", payload_digest),
            )
            receipt = cur.fetchone()
            cur.execute(
                """
                UPDATE conversation_sessions
                   SET accepted_head_id = %s, accepted_checkpoint_id = %s,
                       accepted_checkpoint_digest = %s, updated_at = clock_timestamp()
                 WHERE id = %s AND epoch = %s
                """,
                (receipt["id"], checkpoint["id"], payload_digest,
                 self.owner.session_id, self.owner.epoch),
            )
            if cur.rowcount != 1:
                raise OwnershipError("accepted head update failed")
            return {
                "configurable": {
                    "thread_id": configurable["thread_id"],
                    "checkpoint_ns": configurable.get("checkpoint_ns", ""),
                    "checkpoint_id": checkpoint["id"],
                }
            }

        return self._write_transaction(write)

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        def write() -> None:
            cur = self._active_cursor
            assert cur is not None
            cur.execute(
                "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id = %s AND epoch = %s",
                (self.owner.session_id, self.owner.epoch),
            )
            head = cur.fetchone()
            target = config["configurable"].get("checkpoint_id")
            if head is None or head["accepted_checkpoint_id"] != target:
                raise OwnershipError("pending writes target is not the accepted checkpoint")
            PostgresSaver.put_writes(self, config, writes, task_id, task_path)
            digest = self._digest((config, writes, task_id, task_path))
            cur.execute(
                """
                INSERT INTO session_checkpoint_receipts
                    (session_id, parent_checkpoint_id, checkpoint_id, write_digest, checkpoint_digest)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (self.owner.session_id, target, target, digest, digest),
            )

        self._write_transaction(write)

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        configurable = config["configurable"]
        if configurable.get("thread_id") != str(self.owner.session_id):
            raise OwnershipError("checkpoint thread does not match session")
        with (
            self._guard_lock,
            self.conn.transaction(),
            self.conn.cursor(binary=True, row_factory=dict_row) as cur,
        ):
            self._validate_owner(cur)
            cur.execute(
                "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id = %s AND epoch = %s",
                (self.owner.session_id, self.owner.epoch),
            )
            row = cur.fetchone()
            if row is None or row["accepted_checkpoint_id"] is None:
                return None
            accepted = row["accepted_checkpoint_id"]
            if get_checkpoint_id(config) not in (None, accepted):
                return None
            config = {
                **config,
                "configurable": {**configurable, "checkpoint_id": accepted},
            }
            self._active_cursor = cur
            try:
                return PostgresSaver.get_tuple(self, config)
            finally:
                self._active_cursor = None

    def list(self, *args, **kwargs):
        raise NotImplementedError("listing is not available through the execution saver")

    def delete_thread(self, thread_id: str) -> None:
        raise NotImplementedError("thread deletion requires the maintenance lifecycle")
