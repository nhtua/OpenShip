"""Fenced PostgreSQL saver for one live conversation session.

Receipt encoding uses the existing schema: checkpoint receipts have an empty
``write_digest`` and their payload digest in ``checkpoint_digest``. Pending
write receipts put the writes-content digest in ``write_digest`` and the
identity digest (task ID, task path, target checkpoint, sorted channels) in
``checkpoint_digest``. ``accepted_head_id`` references the accepting receipt.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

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

from .eligibility import RUNTIME_GENERATION
from .ownership import SessionOwner


class OwnershipError(RuntimeError):
    """The writer no longer owns a live, eligible session."""


class GuardedPostgresSaver(PostgresSaver):
    """Maintained saver SQL/codecs inside ownership-checked transactions.

    The caller owns the connection lifecycle. The connection must be open and
    use autocommit; each saver mutation establishes its own explicit transaction.
    """

    def __init__(self, conn: Connection, *, owner: SessionOwner) -> None:
        if conn.autocommit is not True:
            raise ValueError("GuardedPostgresSaver requires a connection with autocommit=True")
        super().__init__(conn)
        self.owner = owner
        self._guard_lock = threading.RLock()
        self._active_cursor: Cursor[DictRow] | None = None
        self._write_intent = False
        #: A ``put`` this saver entered but has not finished accepting:
        #: ``(checkpoint_id, parent_id)``. Langgraph submits the superstep's
        #: ``put`` on its own thread and lets the next step's task writes land
        #: while that put is still in flight, so a pending write may name the
        #: child that is about to be accepted. Only THIS saver's own in-flight
        #: put can satisfy the rule below - a foreign or stale target never
        #: matches it and stays refused.
        self._inflight_put: tuple[str, str] | None = None

    @contextmanager
    def _cursor(self, *, pipeline: bool = False) -> Iterator[Cursor[DictRow]]:
        if pipeline and not self._write_intent:
            raise OwnershipError("pipeline cursor requires a guarded write intent")
        if self._active_cursor is not None:
            yield self._active_cursor
            return
        if pipeline:
            raise OwnershipError("pipeline cursor requires an active guarded transaction")
        with self.lock, self.conn.cursor(binary=True, row_factory=dict_row) as cur:
            yield cur

    def _validate_owner(self, cur: Cursor[DictRow]) -> None:
        # Lock each row sequentially to honor conversation -> project -> session
        # -> run -> run_job, matching the application's admission/archive paths.
        cur.execute(
            "SELECT conversation_id, project_id FROM conversation_sessions WHERE id = %s",
            (self.owner.session_id,),
        )
        session_ref = cur.fetchone()
        if session_ref is None:
            raise OwnershipError("session is unavailable")
        conversation_id, project_id = session_ref["conversation_id"], session_ref["project_id"]

        cur.execute(
            "SELECT id FROM conversations WHERE id=%s AND project_id=%s "
            "AND archived_at IS NULL AND agent_runtime=%s FOR UPDATE",
            (conversation_id, project_id, RUNTIME_GENERATION),
        )
        if cur.fetchone() is None:
            raise OwnershipError("conversation is archived or outside session scope")
        cur.execute(
            "SELECT id FROM projects WHERE id=%s AND archived_at IS NULL FOR UPDATE",
            (project_id,),
        )
        if cur.fetchone() is None:
            raise OwnershipError("project is archived")
        cur.execute(
            """
            SELECT id, conversation_id, project_id, owner_run_id, owner_fence,
                   graph_version, status
              FROM conversation_sessions
             WHERE id=%s AND epoch=%s AND owner_run_id=%s AND owner_fence=%s
               AND status='active' AND graph_version=6 AND state_version=2
             FOR UPDATE
            """,
            (
                self.owner.session_id,
                self.owner.epoch,
                self.owner.run_id,
                self.owner.fence,
            ),
        )
        session = cur.fetchone()
        if session is None:
            raise OwnershipError("session ownership or eligibility changed")
        cur.execute(
            """
            SELECT id FROM runs
             WHERE id=%s AND session_id=%s AND conversation_id=%s AND project_id=%s
               AND fence=%s AND status='running' AND graph_version=6
               AND graph_version=%s
             FOR UPDATE
            """,
            (
                self.owner.run_id,
                self.owner.session_id,
                conversation_id,
                project_id,
                self.owner.fence,
                session["graph_version"],
            ),
        )
        if cur.fetchone() is None:
            raise OwnershipError("run is not the live session owner")
        cur.execute(
            """
            SELECT run_id FROM run_jobs
             WHERE run_id=%s AND fence=%s AND lease_until > clock_timestamp()
             FOR UPDATE
            """,
            (self.owner.run_id, self.owner.fence),
        )
        if cur.fetchone() is None:
            raise OwnershipError("run lease is expired or ownership changed")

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
                self._write_intent = False
                self._active_cursor = None

    def _strict_digest(self, value: Any) -> str:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _typed(self, value: Any) -> tuple[str, str]:
        type_name, payload = self.serde.dumps_typed(value)
        return type_name, payload.hex()

    def _checkpoint_digest(
        self,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> str:
        channels = {
            channel: self._typed(value)
            for channel, value in sorted(checkpoint["channel_values"].items())
        }
        payload = {
            "id": checkpoint["id"],
            "ts": checkpoint["ts"],
            "v": checkpoint["v"],
            "channel_versions": checkpoint.get("channel_versions", {}),
            "versions_seen": checkpoint.get("versions_seen", {}),
            "updated_channels": checkpoint.get("updated_channels", []),
            "channel_values": channels,
            "metadata": metadata,
            "new_versions": new_versions,
        }
        return self._strict_digest(payload)

    def _next_config(self, config: RunnableConfig, checkpoint_id: str) -> RunnableConfig:
        configurable = config["configurable"]
        return {
            "configurable": {
                "thread_id": configurable["thread_id"],
                "checkpoint_ns": configurable.get("checkpoint_ns", ""),
                "checkpoint_id": checkpoint_id,
            }
        }

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        configurable = config["configurable"]
        if configurable.get("thread_id") != str(self.owner.session_id):
            raise OwnershipError("checkpoint thread does not match session")
        payload_digest = self._checkpoint_digest(checkpoint, metadata, new_versions)
        #: Recorded BEFORE the transaction opens: the pending-write tolerance
        #: must already name this child when langgraph asks for the next
        #: step's writes while this put is still running on its own thread.
        self._inflight_put = (checkpoint["id"], configurable.get("checkpoint_id"))

        def write() -> RunnableConfig:
            cur = self._active_cursor
            assert cur is not None
            checkpoint_id = checkpoint["id"]
            parent_id = configurable.get("checkpoint_id")
            cur.execute(
                """
                SELECT parent_checkpoint_id, checkpoint_digest
                  FROM session_checkpoint_receipts
                 WHERE session_id=%s AND checkpoint_id=%s AND write_digest=''
                 FOR UPDATE
                """,
                (self.owner.session_id, checkpoint_id),
            )
            prior = cur.fetchone()
            if prior is not None:
                if (
                    prior["parent_checkpoint_id"] == parent_id
                    and prior["checkpoint_digest"] == payload_digest
                ):
                    #: Already accepted: nothing is in flight any more.
                    self._inflight_put = None
                    return self._next_config(config, checkpoint_id)
                raise OwnershipError("checkpoint ID replay conflicts with its receipt")
            cur.execute(
                "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id=%s",
                (self.owner.session_id,),
            )
            head = cur.fetchone()
            if head is None or head["accepted_checkpoint_id"] != parent_id:
                raise OwnershipError("checkpoint parent is not the accepted head")
            self._write_intent = True
            try:
                PostgresSaver.put(self, config, checkpoint, metadata, new_versions)
            finally:
                self._write_intent = False
            receipt_id = uuid4()
            cur.execute(
                """
                INSERT INTO session_checkpoint_receipts
                    (id, session_id, parent_checkpoint_id, checkpoint_id,
                     write_digest, checkpoint_digest)
                VALUES (%s, %s, %s, %s, '', %s)
                """,
                (
                    receipt_id,
                    self.owner.session_id,
                    parent_id,
                    checkpoint_id,
                    payload_digest,
                ),
            )
            cur.execute(
                """
                UPDATE conversation_sessions
                   SET accepted_head_id=%s, accepted_checkpoint_id=%s,
                       accepted_checkpoint_digest=%s, updated_at=clock_timestamp()
                 WHERE id=%s AND epoch=%s
                """,
                (
                    receipt_id,
                    checkpoint_id,
                    payload_digest,
                    self.owner.session_id,
                    self.owner.epoch,
                ),
            )
            if cur.rowcount != 1:
                raise OwnershipError("accepted-head update did not affect exactly one session")
            #: The put accepted its child: the pending-write tolerance no
            #: longer needs the in-flight name, the durable head does.
            self._inflight_put = None
            return self._next_config(config, checkpoint_id)

        return self._write_transaction(write)

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        configurable = config["configurable"]
        if configurable.get("thread_id") != str(self.owner.session_id):
            raise OwnershipError("pending-write thread does not match session")
        target = configurable.get("checkpoint_id")
        sorted_writes = sorted(
            ((channel, index, value) for index, (channel, value) in enumerate(writes)),
            key=lambda item: (item[0], item[1]),
        )
        content_digest = self._strict_digest(
            [(channel, index, self._typed(value)) for channel, index, value in sorted_writes]
        )
        identity_digest = self._strict_digest(
            (task_id, task_path, target, sorted({channel for channel, _ in writes}))
        )

        def write() -> None:
            cur = self._active_cursor
            assert cur is not None
            cur.execute(
                "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id=%s AND epoch=%s",
                (self.owner.session_id, self.owner.epoch),
            )
            head = cur.fetchone()
            accepted = head["accepted_checkpoint_id"] if head is not None else None
            if accepted != target:
                # One-step lag, pinned by the durable receipt: the accepted
                # head's OWN receipt row (``write_digest=''``, re-read FOR
                # UPDATE under the guard) names ``target`` as its parent, so
                # the pending write sits exactly one accepted superstep behind
                # the head - the shape langgraph leaves when a superstep's
                # ``put`` lands between task-result ``put_writes`` calls.
                # The mirror shape that ordering leaves: langgraph submits the
                # superstep's ``put`` on its own thread and lets the NEXT step's
                # task writes land while that put has not accepted its child
                # yet. That child is tolerated only while THIS guarded saver
                # holds it as the in-flight put it itself entered, with that
                # put's own parent equal to the accepted head; no durable row
                # names it yet, so no other writer can claim it. EVERY other
                # target stays refused: two steps behind, an absent head
                # receipt, ahead by more than the one in-flight put, or a
                # foreign target. NOTE (residual, Task 19F follow-up): receipts
                # carry no task column, so a SECOND, DIFFERENT task identity
                # against the SAME lagging parent is accepted - the legitimate
                # parallel fan-in of one superstep - and the guard cannot pin a
                # per-parent pending-write budget without new durable data.
                # Identical replays still return via the digest below,
                # conflicting ones raise.
                in_flight_child = self._inflight_put == (target, accepted)
                head_receipt = None
                if accepted is not None and not in_flight_child:
                    cur.execute(
                        """
                        SELECT parent_checkpoint_id FROM session_checkpoint_receipts
                         WHERE session_id=%s AND checkpoint_id=%s AND write_digest=''
                         FOR UPDATE
                        """,
                        (self.owner.session_id, accepted),
                    )
                    head_receipt = cur.fetchone()
                if not in_flight_child and (
                    head_receipt is None
                    or head_receipt["parent_checkpoint_id"] != target
                ):
                    raise OwnershipError(
                        "pending writes target is not the accepted checkpoint: "
                        f"target={target!r}, accepted={accepted!r}"
                    )
            cur.execute(
                """
                SELECT write_digest FROM session_checkpoint_receipts
                 WHERE session_id=%s AND checkpoint_id=%s AND checkpoint_digest=%s
                 FOR UPDATE
                """,
                (self.owner.session_id, target, identity_digest),
            )
            prior = cur.fetchone()
            if prior is not None:
                if prior["write_digest"] == content_digest:
                    return
                raise OwnershipError("pending-write replay conflicts with its receipt")
            self._write_intent = True
            try:
                PostgresSaver.put_writes(self, config, writes, task_id, task_path)
            finally:
                self._write_intent = False
            cur.execute(
                """
                INSERT INTO session_checkpoint_receipts
                    (id, session_id, parent_checkpoint_id, checkpoint_id,
                     write_digest, checkpoint_digest)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    uuid4(),
                    self.owner.session_id,
                    target,
                    target,
                    content_digest,
                    identity_digest,
                ),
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
                "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id=%s AND epoch=%s",
                (self.owner.session_id, self.owner.epoch),
            )
            row = cur.fetchone()
            if row is None:
                raise OwnershipError("accepted checkpoint state is unavailable")
            if row["accepted_checkpoint_id"] is None:
                return None
            accepted_id = row["accepted_checkpoint_id"]
            if get_checkpoint_id(config) not in (None, accepted_id):
                return None
            local_config = {
                **config,
                "configurable": {**configurable, "checkpoint_id": accepted_id},
            }
            self._active_cursor = cur
            try:
                result = PostgresSaver.get_tuple(self, local_config)
            finally:
                self._active_cursor = None
            if result is None:
                raise OwnershipError("accepted checkpoint row is unavailable")
            return result

    def list(self, *args, **kwargs):
        raise NotImplementedError("listing is not available through the execution saver")

    def delete_thread(self, thread_id: str) -> None:
        raise NotImplementedError("thread deletion requires the maintenance lifecycle")
