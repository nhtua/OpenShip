"""The v6-native runtime generation on a test-owned PostgreSQL schema.

The one leg this lane must prove before the runtime depends on it: applying
migration ``planning048`` to a schema that already carries an older lane leaves
every old row, lease, ledger entry and the CHECKPOINT BYTES of that lane
byte-identical, and leaves the marker of those conversations NULL - never
defaulted, never backfilled. The scope is the maintained test-owned schema in
``openship_test`` (:func:`tests.fixtures.planning_v2.pg_scope.open_pg_scope`),
so nothing here ever touches the development database.

LEG CONTRACT: this module is credential-marked. Without an authorized
``TEST_POSTGRES_URL`` the lane skips; with one, both nodes run on owned
``planning_v2_test_<32 hex>`` schemas and the halves below must be green.

Era-correctness rules this module follows (carried from the 19A/19B review):

* a durable row is written over the columns that exist AT THE SEED'S OWN
  REVISION: the seed runs at ``planning047``, where the marker column does not
  exist at all, so an insert that names it - even as ``NULL`` - addresses a
  column the schema cannot resolve.
* a durable read is schema-appropriate too: rows are read through SQLAlchemy's
  schema reflection on the live bind, never through the post-upgrade ORM model,
  so no read can name a column the era lacks.
* a fresh native session takes the NEXT epoch: the older era's seed owns epoch
  1 and ``uq_conversation_session_epoch`` makes a second epoch-1 session
  impossible rather than merely unwanted.
* checkpoint evidence is the bytes that reached the database - the LangGraph
  saver's ``checkpoint_blobs`` payloads for the session's own thread - not a
  receipt's identity fields.
"""

from __future__ import annotations

import os
import uuid as uuid_module

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from sqlalchemy import MetaData, Table, create_engine, insert, select, text
from sqlalchemy.orm import Session

from src.openship.auth.models import User
from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION, STATE_VERSION
from src.openship.runs.sessions.models import ConversationSession, SessionEntry
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    migrate_scope,
    open_pg_scope,
    require_lane,
)

pytestmark = [pytest.mark.postgres, pytest.mark.owned_planning_v2_scope]

#: The revision this lane upgrades from and to.
_FROM_REVISION = "planning047"
_TO_REVISION = "planning048"

#: The one column the migration adds: the read after the upgrade sees it and
#: nothing may have defaulted or backfilled it for an older row.
_MARKER_COLUMN = "agent_runtime"

#: The per-table key each read scopes on - the era's own durable link.
_SCOPE_KEYS = {
    "conversations": "id",
    "conversation_sessions": "conversation_id",
    "session_entries": "session_id",
}


def _era_column_names(bind, table_name: str) -> list[str]:
    """The column names the live schema actually has for one table."""
    from sqlalchemy import inspect as schema_inspect

    return [column["name"] for column in schema_inspect(bind).get_columns(table_name)]


def _seed_old_lane(db: Session) -> dict:
    """One older lane exactly as an earlier generation left it.

    The conversation row is written over the columns that exist at the seed's
    own revision (``planning047``), so the marker column is not named at all:
    an older generation's conversation really has no marker, and only the
    migration's own add step can bring the column into existence.
    """
    suffix = uuid_module.uuid4().hex[:12]
    user = User(
        username=f"old-lane-{suffix}",
        email=f"old-lane-{suffix}@example.test",
        password_hash="seeded",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"old lane {suffix}")
    db.add(project)
    db.flush()
    conversation_id = uuid_module.uuid4()
    era_values = {
        "id": conversation_id,
        "user_id": user.id,
        "project_id": project.id,
        "title": "Written before this runtime",
    }
    # The era introspection is ASSERTION input, not an insert column list:
    # at planning047 the seed schema really lacks the marker column, and
    # every written key names a column the era has. The insert itself only
    # references the value keys, so the marker column is never addressed.
    era_names = _era_column_names(db.get_bind(), "conversations")
    assert _MARKER_COLUMN not in era_names, "the seed schema must be pre-048"
    assert set(era_values) <= set(era_names), "the insert named an era-lacking column"
    # The INSERT goes through the live schema's own reflection: at planning047
    # the reflected table has no marker column and no ORM defaults, so the
    # older era's row really carries no marker.
    era_table = Table("conversations", MetaData(), autoload_with=db.get_bind())
    assert _MARKER_COLUMN not in era_table.c
    db.execute(insert(era_table).values(**era_values))
    db.flush()
    session_id = uuid_module.uuid4()
    session = ConversationSession(
        id=session_id,
        conversation_id=conversation_id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        accepted_checkpoint_id="checkpoint-of-an-older-generation",
        accepted_checkpoint_digest="b" * 64,
        input_frontier=2,
        status="active",
        owner_run_id=None,
        owner_fence=None,
    )
    db.add(session)
    db.flush()
    entry = SessionEntry(
        session_id=session_id,
        stable_id="input:seeded-old-input",
        sequence=0,
        provenance="message",
        reference_type="message",
        reference_id=None,
    )
    db.add(entry)
    db.commit()
    return {
        "conversation_id": conversation_id,
        "session_id": session_id,
        "project_id": project.id,
        "thread_id": str(session_id),
    }


def _write_checkpoint_bytes(sql_url: str, lane: dict) -> None:
    """One older-generation checkpoint, written through the maintained saver.

    The plain (unguarded) saver is what an older writer had, and what must
    survive this additive migration unchanged is the payload that reached the
    database, not a digest of it.
    """
    conn = psycopg.connect(sql_url, autocommit=True, row_factory=dict_row)
    try:
        saver = PostgresSaver(conn)
        saver.setup()
        config = {
            "configurable": {"thread_id": lane["thread_id"], "checkpoint_ns": ""}
        }
        # The full documented put() shape - the saver reads checkpoint["id"]
        # - and a NON-primitive channel value: the saver keeps None/str/int/
        # float/bool inline in the checkpoint table and only sends other
        # values to checkpoint_blobs, so the proof needs a real blob row.
        checkpoint = {
            "id": str(uuid_module.uuid4()),
            "ts": "2026-10-01T00:00:00+00:00",
            "v": 1,
            "channel_versions": {"older-generation": 1},
            "versions_seen": {},
            "updated_channels": ["older-generation"],
            "channel_values": {
                "older-generation": {"continuation": "opaque continuation body"}
            },
        }
        saver.put(
            config,
            checkpoint,
            {"source": "seed", "step": 0, "parents": (), "writes": None},
            {"older-generation": 1},
        )
    finally:
        conn.close()


def _fingerprint(db: Session, lane: dict, sql_url: str) -> dict:
    """The old lane's rows (per column) and its checkpoint bytes, as era reads.

    Per-column values let the comparison say "the era-common columns are
    unchanged" while the post-upgrade read legitimately sees the new marker
    column as an extra key whose every value is NULL.
    """
    bind = db.get_bind()
    readings: dict = {}
    scope_values = {
        "conversations": lane["conversation_id"],
        "conversation_sessions": lane["conversation_id"],
        "session_entries": lane["session_id"],
    }
    for table_name, scope_key in _SCOPE_KEYS.items():
        table = Table(table_name, MetaData(), autoload_with=bind)
        names = _era_column_names(bind, table_name)
        columns = [table.c[name] for name in names]
        query = select(*columns).where(table.c[scope_key] == scope_values[table_name])
        rows = db.execute(query).all()
        readings[table_name] = {
            name: sorted(str(row[index]) for row in rows)
            for index, name in enumerate(names)
        }
    with psycopg.connect(sql_url, autocommit=True) as conn:
        # The installed saver's own column set: thread_id, checkpoint_ns,
        # channel, version, type, blob - no checkpoint_id, no encoding.
        blob_rows = conn.execute(
            "SELECT thread_id, checkpoint_ns, channel, version, type, blob "
            "FROM checkpoint_blobs WHERE thread_id = %s "
            "ORDER BY checkpoint_ns, channel, version",
            (lane["thread_id"],),
        ).fetchall()
    readings["checkpoint_blobs"] = [
        (
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            bytes(row[5]) if row[5] is not None else b"",
        )
        for row in blob_rows
    ]
    return readings


def _stamp(url: str) -> str:
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
    finally:
        engine.dispose()


@pytest.fixture()
def populated_lane(tmp_path_factory):
    """One owned schema migrated to 047 and carrying one older lane's rows.

    Mirrors the sibling's owned-scope leg: an owned ``planning_v2_test_<32
    hex>`` schema inside ``openship_test``, created and dropped by
    :func:`open_pg_scope` (nothing here touches the development database),
    migrated to ``planning047`` - the era this lane upgrades from.
    """
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    work = tmp_path_factory.mktemp("v6-native-generation")
    with open_pg_scope(
        os.environ.get("TEST_POSTGRES_URL", ""), workdir=work, revision=_FROM_REVISION
    ) as scope:
        # sql_url feeds SQLAlchemy legs; database_url is the psycopg-compatible
        # rendering for raw byte reads/writes - both name the SAME owned schema.
        yield scope.sql_url, scope.database_url, work, scope.sessions


def test_migration_preserves_old_rows_and_checkpoint_bytes(populated_lane):
    """The additive migration keeps an older lane and its checkpoint bytes."""
    url, psycopg_url, work, sessions = populated_lane
    with sessions() as db:
        lane = _seed_old_lane(db)
    _write_checkpoint_bytes(psycopg_url, lane)
    with sessions() as db:
        before = _fingerprint(db, lane, psycopg_url)
    assert lane["conversation_id"] is not None
    assert sorted(before["conversation_sessions"]["state_version"]) == ["1"]

    upgraded = migrate_scope(url, workdir=work, revision=_TO_REVISION)
    assert upgraded.returncode == 0, upgraded.stderr
    assert _stamp(url) == _TO_REVISION

    with sessions() as db:
        after = _fingerprint(db, lane, psycopg_url)
    shared = [
        table
        for table in ("conversations", "conversation_sessions", "session_entries")
    ]
    for table in shared:
        era_columns = set(before[table]) & set(after[table])
        assert all(before[table][name] == after[table][name] for name in era_columns), (
            f"the {table} era columns moved"
        )
        new_columns = set(after[table]) - set(before[table])
        assert all(all(value == "None" for value in after[table][name]) for name in new_columns), (
            f"the {table} new column was defaulted or backfilled, not NULL"
        )
    assert after["checkpoint_blobs"] == before["checkpoint_blobs"], (
        "the checkpoint bytes that reached the database stayed byte-identical"
    )
    assert len(after["checkpoint_blobs"]) >= 1, (
        "the byte proof reads real payload rows, not an empty set"
    )


def test_the_marker_is_never_backfilled_and_state_two_is_admitted(populated_lane):
    """No existing row gains the marker; the widened CHECK admits state 2."""
    url, _psycopg_url, work, sessions = populated_lane
    with sessions() as db:
        lane = _seed_old_lane(db)
    upgraded = migrate_scope(url, workdir=work, revision=_TO_REVISION)
    assert upgraded.returncode == 0, upgraded.stderr

    with sessions() as db:
        upgraded_conversations = Table(
            "conversations", MetaData(), autoload_with=db.get_bind()
        )
        assert _MARKER_COLUMN in upgraded_conversations.c
        marked = db.execute(
            select(upgraded_conversations.c[_MARKER_COLUMN]).where(
                upgraded_conversations.c.id == lane["conversation_id"]
            )
        ).all()
        assert all(row[0] is None for row in marked), (
            "no UPDATE/backfill: an existing conversation never gains this "
            "runtime's marker"
        )
        # The fresh native session takes the NEXT epoch: the older era's seed
        # already owns epoch 1 for this conversation, and
        # uq_conversation_session_epoch makes a second epoch-1 row impossible.
        fresh_session_id = uuid_module.uuid4()
        db.add(
            ConversationSession(
                id=fresh_session_id,
                conversation_id=lane["conversation_id"],
                project_id=lane["project_id"],
                epoch=2,
                graph_version=6,
                state_version=STATE_VERSION,
                input_frontier=0,
                status="active",
            )
        )
        db.commit()

    with sessions() as db:
        fresh = db.get(ConversationSession, fresh_session_id)
        assert fresh is not None and fresh.state_version == 2
        held = db.get(ConversationSession, lane["session_id"])
        assert held.state_version == 1 and held.graph_version == 6
        assert (
            db.query(ConversationSession)
            .filter_by(conversation_id=lane["conversation_id"])
            .count()
            == 2
        )
        assert (
            db.query(ConversationSession)
            .filter(
                ConversationSession.conversation_id == lane["conversation_id"],
                ConversationSession.epoch == 1,
            )
            .count()
            == 1
        ), "the older era's session stayed at its own epoch"
    assert RUNTIME_GENERATION == "v6-native-1"
