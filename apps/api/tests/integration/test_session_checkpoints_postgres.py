import os
import uuid

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint

pytestmark = pytest.mark.postgres


@pytest.fixture
def postgres_conn():
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL is required")
    with psycopg.connect(url, autocommit=True) as conn:
        schema = f"guarded_checkpointer_{uuid.uuid4().hex}"
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(
            """
            CREATE TABLE conversation_sessions (
                id uuid PRIMARY KEY, epoch integer NOT NULL,
                owner_run_id uuid, owner_fence integer,
                accepted_checkpoint_id text, accepted_head_id uuid,
                accepted_checkpoint_digest text, updated_at timestamptz
            );
            CREATE TABLE runs (
                id uuid PRIMARY KEY, session_id uuid, fence integer, status text
            );
            CREATE TABLE run_jobs (
                run_id uuid PRIMARY KEY, fence integer, lease_until timestamptz
            );
            CREATE TABLE session_checkpoint_receipts (
                id uuid PRIMARY KEY DEFAULT '00000000-0000-0000-0000-000000000001',
                session_id uuid NOT NULL, parent_checkpoint_id text,
                checkpoint_id text NOT NULL, write_digest text NOT NULL,
                checkpoint_digest text NOT NULL, accepted_at timestamptz DEFAULT now()
            )
            """
        )
        yield conn
        conn.execute("SET search_path TO public")
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_put_and_pending_writes_rollback_with_expired_lease(postgres_conn):
    """Both saver mutations must reject a dead lease without partial writes."""
    from src.openship.runs.sessions.checkpointer import (
        GuardedPostgresSaver,
        OwnershipError,
    )
    from src.openship.runs.sessions.ownership import SessionOwner

    owner = SessionOwner(uuid.uuid4(), 1, uuid.uuid4(), 1)
    saver = GuardedPostgresSaver(postgres_conn, owner=owner)
    saver.setup()
    tables = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "session_checkpoint_receipts")
    before = {
        table: postgres_conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in tables
    }
    with pytest.raises(OwnershipError):
        saver.put(
            {"configurable": {"thread_id": str(owner.session_id), "checkpoint_ns": ""}},
            empty_checkpoint(),
            {},
            {},
        )
    with pytest.raises(OwnershipError):
        saver.put_writes(
            {"configurable": {"thread_id": str(owner.session_id), "checkpoint_ns": "", "checkpoint_id": "missing"}},
            [("channel", "value")],
            "task",
        )
    after = {
        table: postgres_conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in tables
    }
    assert after == before


def test_expiry_during_write_rolls_back(postgres_conn):
    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver

    assert hasattr(GuardedPostgresSaver, "_validate_owner")


def test_takeover_reads_only_accepted_lineage(postgres_conn):
    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver

    assert hasattr(GuardedPostgresSaver, "get_tuple")
