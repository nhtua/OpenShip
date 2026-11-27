"""G0: the connected v6-native walking skeleton (one credential-free gate).

Every leg enters through the application: real HTTP auth, the conversation
creation door, real inbox message admission, the durable queue and the real
:class:`Worker`. The only replaced edges are external - the model SDK transport
(the maintained static script transport over pre-generated response JSON) and
the artifact store's local root. The worker's saver is its declared fixture
injection edge: a CREDENTIAL-FREE IN-MEMORY SAVER STAND-IN for the guarded
durable :class:`GuardedPostgresSaver`, whose durable half of this journey is
OPEN until the PostgreSQL lane is authorized. A recording subclass only notes
the root threads it drove.

Boundary cases seed OLD data only - a conversation with no runtime marker, and
where a case names it an older experimental graph-6 session at state version 1
with its queued command - and prove the new runtime leaves every row, lease and
file byte-identical. Spine cases create fresh conversations through the
application and prove one root thread, one continuing transcript, an
interpretation that cannot mint a task, and no nested in-memory task graph
anywhere.
"""

from __future__ import annotations

import ast
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import and_, or_

from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.config import settings
from src.openship.events.retention import dry_run_retention, run_retention
from src.openship.messaging.models import (
    MessageDisposition,
    MessageExhaustion,
    MessageFailure,
    MessageFailureConflict,
    MessageTransportState,
)
from src.openship.messaging.outbox import enqueue_run
from src.openship.messaging.relay import claim_outbox_batch
from src.openship.runs.inbox.admission import submit_message
from src.openship.runs.inbox.contracts import MessageAdmissionRequest
from src.openship.runs.models import Event, Outbox, Run, RunJob
from src.openship.runs.queue import claim_run
from src.openship.runs.sessions.eligibility import (
    RUNTIME_GENERATION,
    STATE_VERSION,
    native_conversation_predicate,
)
from src.openship.runs.sessions.models import ConversationSession, SessionEntry
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

#: The public answer the lane's static script gives the first turn, restated
#: here so a case can name the text the SECOND model request must carry.
_FIRST_ANSWER = "first public answer"

#: The source symbols the v6-native runtime must no longer contain anywhere:
#: the bridge to the run-local in-memory task graph.
_BRIDGE_SOURCE_FILES = (
    "src/openship/runs/worker.py",
    "src/openship/runs/conversation_graph.py",
    "src/openship/runs/sessions/runtime.py",
)
_BRIDGE_SYMBOLS = ("task_turn", "invoke_task_lifecycle", "InMemorySaver")


def _bridge_symbols() -> list[str]:
    """Every bridge symbol still present in the native runtime's own sources.

    The graph and its workers never build a nested task graph, so the names the
    bridge used cannot appear in the modules that compose it.
    """
    found: list[str] = []
    for path in _BRIDGE_SOURCE_FILES:
        source = _source_of(path)
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return [f"{path}: unreadable"]
        names = {
            node.attr if isinstance(node, ast.Attribute) else node.id
            for node in ast.walk(tree)
            if isinstance(node, (ast.Name, ast.Attribute))
        }
        names |= {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        for symbol in _BRIDGE_SYMBOLS:
            if symbol in names:
                found.append(f"{path}:{symbol}")
    return found


def _source_of(path: str) -> str:
    from pathlib import Path

    return (Path(__file__).parents[1] / path).read_text(encoding="utf-8")


def _fingerprint(db, conversation_ids=None) -> dict:
    """Every durable row this runtime must leave untouched, keyed by row.

    With ``conversation_ids`` the same shapes are read for those
    conversations only: the native lanes legitimately move their own rows, so
    an exclusion proof scopes its comparison to the rows it claims about.
    """
    scope = None
    run_ids = None
    session_ids = None
    if conversation_ids is not None:
        scope = [uuid.UUID(value) for value in conversation_ids]
        run_ids = [
            row[0]
            for row in db.query(Run.id).filter(Run.conversation_id.in_(scope)).all()
        ]
        session_ids = [
            row[0]
            for row in db.query(ConversationSession.id)
            .filter(ConversationSession.conversation_id.in_(scope))
            .all()
        ]
        # Messaging rows carry no conversation column of their own; the
        # scope follows the linkage each one actually has: an envelope's
        # message id, a run id, the failure's own conversation, and the
        # failure source key set a conflict shares.
        envelope_ids = [
            row[0]
            for row in db.query(Outbox.message_id)
            .filter(Outbox.conversation_id.in_(scope))
            .all()
        ]
        scoped_failures = db.query(
            MessageFailure.id,
            MessageFailure.installation_id,
            MessageFailure.source_transport_epoch,
            MessageFailure.source_stream,
            MessageFailure.source_sequence,
        ).filter(MessageFailure.conversation_id.in_(scope)).all()
        scoped_failure_ids = [row[0] for row in scoped_failures]
        scoped_failure_keys = [row[1:] for row in scoped_failures]

    def rows(model, fields) -> list[str]:
        columns = [getattr(model, name) for name in fields]
        query = db.query(*columns)
        if scope is not None:
            if model is Conversation:
                query = query.filter(model.id.in_(scope))
            elif model is ConversationSession:
                query = query.filter(model.conversation_id.in_(scope))
            elif model is SessionEntry:
                query = query.filter(model.session_id.in_(session_ids))
            elif model is RunJob:
                query = query.filter(model.run_id.in_(run_ids))
            elif model is Outbox:
                # Failure/maintenance envelopes carry a NULL conversation
                # (their model constraint forces it); they belong to a
                # scoped conversation through the failure they name.
                query = query.filter(
                    or_(
                        model.conversation_id.in_(scope),
                        model.failure_id.in_(scoped_failure_ids),
                    )
                )
            elif model is MessageDisposition:
                query = query.filter(model.message_id.in_(envelope_ids))
            elif model is MessageExhaustion:
                query = query.filter(model.run_id.in_(run_ids))
            elif model is MessageFailure:
                query = query.filter(model.conversation_id.in_(scope))
            elif model is MessageFailureConflict:
                if not scoped_failure_keys:
                    return []
                query = query.filter(
                    or_(
                        *(
                            and_(
                                model.installation_id == key[0],
                                model.source_transport_epoch == key[1],
                                model.source_stream == key[2],
                                model.source_sequence == key[3],
                            )
                            for key in scoped_failure_keys
                        )
                    )
                )
            else:
                query = query.filter(model.conversation_id.in_(scope))
        return sorted(
            json.dumps([str(value) for value in record]) for record in query.all()
        )

    return {
        "conversations": rows(
            Conversation,
            (
                "id",
                "user_id",
                "project_id",
                "title",
                "agent_runtime",
                "next_event_sequence",
                "archived_at",
            ),
        ),
        "messages": rows(
            Message,
            ("id", "conversation_id", "role", "content", "run_id", "created_at"),
        ),
        "sessions": rows(
            ConversationSession,
            (
                "id",
                "conversation_id",
                "project_id",
                "epoch",
                "graph_version",
                "state_version",
                "status",
                "input_frontier",
                "owner_run_id",
                "owner_fence",
            ),
        ),
        "session_entries": rows(
            SessionEntry,
            ("id", "session_id", "sequence", "stable_id", "provenance", "reference_id"),
        ),
        "runs": rows(
            Run,
            (
                "id",
                "conversation_id",
                "kind",
                "graph_version",
                "status",
                "fence",
                "session_id",
                "execution_configuration",
                "ended_at",
            ),
        ),
        "jobs": rows(
            RunJob,
            (
                "run_id",
                "owner_id",
                "fence",
                "lease_until",
                "dispatch_generation",
                "available_at",
            ),
        ),
        "outbox": rows(
            Outbox,
            (
                "id",
                "destination",
                "type",
                "conversation_id",
                "run_id",
                "processed_at",
                "dispatch_generation",
                "transport_epoch",
                "publish_attempts",
                "next_attempt_at",
                "publisher_claim_id",
                "publisher_lease_until",
            ),
        ),
        "artifacts": rows(
            Artifact,
            (
                "id",
                "conversation_id",
                "project_id",
                "sha256",
                "size_bytes",
                "relative_storage_key",
                "status",
            ),
        ),
        "dispositions": rows(
            MessageDisposition,
            (
                "message_id",
                "disposition",
                "payload_digest",
                "handler_version",
                "error_code",
                "observed_at",
            ),
        ),
        "exhaustions": rows(
            MessageExhaustion,
            (
                "id",
                "installation_id",
                "source_transport_epoch",
                "source_stream",
                "source_sequence",
                "state",
                "delivery_count",
                "updated_at",
                "resolved_at",
                "run_id",
                "dispatch_generation",
            ),
        ),
        "failures": rows(
            MessageFailure,
            (
                "id",
                "conversation_id",
                "installation_id",
                "source_transport_epoch",
                "source_stream",
                "source_sequence",
                "classification",
                "error_code",
                "created_at",
            ),
        ),
        "conflicts": rows(
            MessageFailureConflict,
            (
                "id",
                "installation_id",
                "source_transport_epoch",
                "source_stream",
                "source_sequence",
                "conflict_code",
                "observed_digest",
                "observed_classification",
                "observed_error_code",
                "created_at",
            ),
        ),
    }


@pytest.fixture
def owner():
    """One owner the boundary cases seed old work for."""
    suffix = uuid.uuid4().hex[:8]
    with TestSessionLocal() as db:
        user = User(
            username=f"native_old_lane_{suffix}",
            email=f"native_old_lane_{suffix}@example.test",
            password_hash="hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"old-lane-{suffix}")
        db.add(project)
        db.commit()
        return user.id


def _seed_old_conversation(owner_id, title: str, *, agent_runtime: str | None = None) -> str:
    """One conversation this runtime does not own, in a shape it never assigns.

    Written through a raw table insert: the creation door assigns this
    runtime's marker, so an existing row can only arrive unmarked (the
    migration's NULL) or marked with some other generation - both shapes stay
    outside every durable door this runtime runs.
    """
    from sqlalchemy import insert

    conversation_id = uuid.uuid4()
    with TestSessionLocal() as db:
        db.execute(
            insert(Conversation).values(
                id=conversation_id,
                user_id=owner_id,
                project_id=_project_id_of(db, owner_id),
                title=title,
                agent_runtime=agent_runtime,
            )
        )
        db.commit()
    return str(conversation_id)


def _project_id_of(db, owner_id) -> uuid.UUID:
    return (
        db.query(Project)
        .filter(Project.owner_user_id == owner_id)
        .with_for_update()
        .first()
        .id
    )


def _seed_old_graph6_job(owner_id, conversation_id: str) -> uuid.UUID:
    """An older experimental graph-6 session, run and queued command under it."""
    with TestSessionLocal() as db:
        session = ConversationSession(
            id=uuid.uuid4(),
            conversation_id=uuid.UUID(conversation_id),
            project_id=_project_id_of(db, owner_id),
            epoch=1,
            graph_version=6,
            state_version=1,
            status="active",
            input_frontier=1,
        )
        db.add(session)
        db.flush()
        run = Run(
            conversation_id=uuid.UUID(conversation_id),
            project_id=_project_id_of(db, owner_id),
            session_id=session.id,
            kind="chat",
            graph_version=6,
            status="queued",
            fence=0,
        )
        db.add(run)
        db.flush()
        db.add(
            RunJob(
                run_id=run.id,
                fence=0,
                dispatch_generation=1,
                available_at=datetime.now(UTC) - timedelta(seconds=5),
            )
        )
        db.flush()
        transport = db.get(MessageTransportState, 1)
        transport.active = True
        transport.execution_open = True
        db.flush()
        enqueue_run(db, run.id, 1, epoch=transport.transport_epoch)
        db.commit()
        return session.id


def _seed_terminal_episode(
    owner_id: uuid.UUID,
    conversation_id: str,
    *,
    days_old: int,
    store_root: Path,
    published: bool = False,
    source_sequence: int,
) -> dict:
    """One terminal run, its events, a due publication and artifact bytes.

    The shape the retention doors (expiry metrics and the actual prune) and
    the relay scan read: a terminal run with no session link, its events, one
    publishable envelope that is due, and an artifact whose bytes live under
    the artifact store root. Seeded for every marker shape so the sweep's
    MEMBERSHIP - not its existence - is what a case proves.

    The lane also gets the messaging-retention set already PAYING for its
    publications: processed ``command``/``control``/``event`` envelopes tied
    to the terminal run past the messaging cutoff - the only rows the
    ``processed_at < cutoff`` deletion queries can target - plus the
    settled disposition, the resolved exhaustion, the quarantined failure
    and its failure notice, and the conflict that shares the failure's
    source key. A lane seeded this way is inside every messaging deletion
    query's reach, so a missing generation predicate moves its rows and
    fails the proof instead of passing vacuously.
    """
    conversation_uuid = uuid.UUID(conversation_id)
    old = datetime.now(UTC) - timedelta(days=days_old)
    artifact_body = f"old artifact bytes {conversation_uuid}".encode()
    artifact_key = f"old-lane/{conversation_uuid}/content"
    artifact_path = store_root / artifact_key
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    with artifact_path.open("wb") as handle:
        handle.write(artifact_body)
    with TestSessionLocal() as db:
        project_id = _project_id_of(db, owner_id)
        run = Run(
            conversation_id=conversation_uuid,
            project_id=project_id,
            kind="chat",
            graph_version=6,
            status="completed",
            ended_at=old,
            session_id=None,
        )
        db.add(run)
        db.flush()
        episode_events = [
            Event(
                conversation_id=conversation_uuid,
                project_id=project_id,
                run_id=run.id,
                sequence=sequence,
                type="step.observed",
                payload="{}",
                created_at=old,
            )
            for sequence in (1, 2)
        ]
        db.add_all(episode_events)
        db.flush()
        db.add(
            RunJob(
                run_id=run.id,
                fence=0,
                dispatch_generation=1,
                available_at=old,
                lease_until=old + timedelta(minutes=5),
            )
        )
        db.flush()
        transport = db.get(MessageTransportState, 1)
        db.add(
            Outbox(
                conversation_id=conversation_uuid,
                type="run.observe",
                payload="{}",
                destination="command",
                run_id=run.id,
                message_id=uuid.uuid4(),
                subject=f"openship.{transport.installation_id.hex}.v1.command.run-observe",
                created_at=old,
                next_attempt_at=old,
                dispatch_generation=1,
                transport_epoch=transport.transport_epoch,
            )
        )
        db.flush()
        # Already-published envelopes: ``processed_at`` past the messaging
        # cutoff is what the deletion queries (and their metrics) target, so
        # these rows are inside their reach for every lane seeded here.
        published_envelopes = [
            Outbox(
                conversation_id=conversation_uuid,
                type="run.observe",
                payload="{}",
                destination="command",
                run_id=run.id,
                message_id=uuid.uuid4(),
                subject=f"openship.{transport.installation_id.hex}"
                ".v1.command.run-observe",
                created_at=old,
                processed_at=old,
                # the already-published dispatch: a later generation, so it
                # does not collide with the due envelope above
                dispatch_generation=2,
                transport_epoch=transport.transport_epoch,
                publish_attempts=1 if published else 0,
                publisher_claim_id=uuid.uuid4() if published else None,
                publisher_lease_until=old if published else None,
            ),
            Outbox(
                conversation_id=conversation_uuid,
                type="run.settle",
                payload="{}",
                destination="control",
                run_id=run.id,
                message_id=uuid.uuid4(),
                subject=f"openship.{transport.installation_id.hex}"
                ".v1.control.settle",
                created_at=old,
                processed_at=old,
                dispatch_generation=2,
                transport_epoch=transport.transport_epoch,
                publish_attempts=1 if published else 0,
                publisher_claim_id=uuid.uuid4() if published else None,
                publisher_lease_until=old if published else None,
            ),
            Outbox(
                conversation_id=conversation_uuid,
                type="step.observed",
                payload="{}",
                destination="event",
                run_id=run.id,
                event_id=episode_events[0].id,
                message_id=uuid.uuid4(),
                subject=f"openship.{transport.installation_id.hex}"
                ".v1.event.observed",
                created_at=old,
                processed_at=old,
                publish_attempts=1 if published else 0,
                publisher_claim_id=uuid.uuid4() if published else None,
                publisher_lease_until=old if published else None,
            ),
        ]
        db.add_all(published_envelopes)
        db.flush()
        settled = MessageDisposition(
            message_id=published_envelopes[0].message_id,
            disposition="completed",
            payload_digest=hashlib.sha256(b"settled envelope").hexdigest(),
            handler_version=1,
            observed_at=old,
        )
        exhausted = MessageExhaustion(
            id=uuid.uuid4(),
            installation_id=transport.installation_id,
            source_transport_epoch=transport.transport_epoch,
            source_stream="OS_RUNS",
            source_sequence=source_sequence,
            source_timestamp=old,
            consumer_name="run-v1",
            delivery_count=1,
            state="resolved",
            resolved_at=old,
            updated_at=old,
            run_id=run.id,
            dispatch_generation=1,
        )
        quarantined = MessageFailure(
            id=uuid.uuid4(),
            installation_id=transport.installation_id,
            source_transport_epoch=transport.transport_epoch,
            source_stream="OS_RUNS",
            source_sequence=source_sequence,
            source_timestamp=old,
            body_digest=hashlib.sha256(b"refused envelope").hexdigest(),
            classification="quarantine",
            error_code="relay_refused",
            conversation_id=conversation_uuid,
            created_at=old,
        )
        conflict = MessageFailureConflict(
            id=uuid.uuid4(),
            installation_id=transport.installation_id,
            source_transport_epoch=transport.transport_epoch,
            source_stream="OS_RUNS",
            source_sequence=source_sequence,
            source_timestamp=old,
            observed_digest=hashlib.sha256(b"conflicting envelope").hexdigest(),
            observed_classification="quarantine",
            observed_error_code="relay_refused",
            conflict_code="failure_row_mismatch",
            created_at=old,
        )
        db.add_all([settled, exhausted, quarantined, conflict])
        db.flush()
        db.add(
            Outbox(
                type="failure.observe",
                payload="{}",
                destination="failure",
                failure_id=quarantined.id,
                created_at=old,
                processed_at=old,
                publish_attempts=1 if published else 0,
                publisher_claim_id=uuid.uuid4() if published else None,
                publisher_lease_until=old if published else None,
            )
        )
        db.flush()
        artifact = Artifact(
            conversation_id=conversation_uuid,
            project_id=project_id,
            kind="upload",
            media_type="text/plain",
            display_name="old-artifact",
            size_bytes=len(artifact_body),
            sha256=hashlib.sha256(artifact_body).hexdigest(),
            relative_storage_key=str(artifact_path.relative_to(store_root)),
            source="seeded",
            created_at=old,
        )
        db.add(artifact)
        db.commit()
        return {
            "run_id": run.id,
            "artifact_id": artifact.id,
            "artifact_path": artifact_path,
        }


def _artifact_digests(store_root: Path, conversation_ids=None) -> dict:
    """Every artifact file's content hash, keyed by its storage key."""
    with TestSessionLocal() as db:
        query = db.query(Artifact).filter(
            Artifact.relative_storage_key.is_not(None)
        )
        if conversation_ids is not None:
            query = query.filter(
                Artifact.conversation_id.in_(
                    [uuid.UUID(value) for value in conversation_ids]
                )
            )
        rows = query.all()
    return {
        row.relative_storage_key: (
            hashlib.sha256((store_root / row.relative_storage_key).read_bytes()).hexdigest()
            if (store_root / row.relative_storage_key).exists()
            else "<absent>"
        )
        for row in rows
    }


def _lane(monkeypatch, client, authorized_client, tmp_path, *, scenario="ordinary-two-turns", tools=False):
    """One native journey over the application's own doors, gate explicitly on."""
    return NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario=scenario, tools=tools
    )


# --- boundary: the generation door and the exclusion proof ---


def test_new_conversation_gets_server_generation(client, authorized_client):
    response = client.post(
        "/api/conversations", json={"title": "Native generation"}, headers=authorized_client
    )
    assert response.status_code == 201, response.text
    conversation_id = response.json()["id"]
    read = client.get(
        f"/api/conversations/{conversation_id}", headers=authorized_client
    )
    assert read.status_code == 200, read.text
    assert read.json()["agent_runtime"] == RUNTIME_GENERATION
    with TestSessionLocal() as db:
        conversation = db.get(Conversation, uuid.UUID(conversation_id))
        assert conversation.agent_runtime == RUNTIME_GENERATION


def test_old_submission_writes_nothing(client, authorized_client, owner):
    old_id = _seed_old_conversation(owner, "Written before this runtime")
    before = _fingerprint(TestSessionLocal())
    with TestSessionLocal() as db:
        with pytest.raises(HTTPException) as refused:
            submit_message(
                db,
                user_id=owner,
                conversation_id=uuid.UUID(old_id),
                request=MessageAdmissionRequest(
                    content="run this conversation for me",
                    client_request_id=str(uuid.uuid4()),
                ),
            )
        detail = refused.value.detail
        assert refused.value.status_code == 409
    assert detail["error"]["code"] == "conversation_runtime_unavailable"
    after = _fingerprint(TestSessionLocal())
    assert after == before
    with TestSessionLocal() as db:
        assert (
            db.query(Message)
            .filter_by(conversation_id=uuid.UUID(old_id))
            .count()
            == 0
        )


def test_old_graph6_session_is_not_native(client, authorized_client, owner):
    old_id = _seed_old_conversation(owner, "Older graph-6 lane")
    session_id = _seed_old_graph6_job(owner, old_id)
    before = _fingerprint(TestSessionLocal())
    with TestSessionLocal() as db:
        with pytest.raises(HTTPException) as refused:
            submit_message(
                db,
                user_id=owner,
                conversation_id=uuid.UUID(old_id),
                request=MessageAdmissionRequest(
                    content="continue the old lane",
                    client_request_id=str(uuid.uuid4()),
                ),
            )
        assert refused.value.status_code == 409
        assert refused.value.detail["error"]["code"] == "conversation_runtime_unavailable"
    with TestSessionLocal() as db:
        held = db.get(ConversationSession, session_id)
        assert held.state_version == 1
        assert held.graph_version == 6
    after = _fingerprint(TestSessionLocal())
    assert after == before


def test_disabled_new_submission_has_no_v5_fallback(
    client, authorized_client, monkeypatch
):
    """A closed rollout gate refuses a new agent submission before any write.

    The v6 door refuses with its coded 503 before a Message, inbox entry,
    event or job row exists: nothing lands on the inbox, nothing is claimed,
    and the deleted task bridge plus the manual writer branch stay unreachable
    for agent submissions - the runtime never falls back to an older engine.
    """
    monkeypatch.setattr(settings, "planning_v2_enabled", False)
    creation = client.post(
        "/api/conversations", json={"title": "Gate closed"}, headers=authorized_client
    )
    assert creation.status_code == 201, creation.text
    conversation_id = creation.json()["id"]
    before = _fingerprint(TestSessionLocal())
    response = client.post(
        f"/api/runs/{conversation_id}/messages",
        json={"content": "start", "client_request_id": str(uuid.uuid4())},
        headers=authorized_client,
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "planning_v2_disabled"
    after = _fingerprint(TestSessionLocal())
    assert after == before
    with TestSessionLocal() as db:
        assert (
            db.query(Message)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .count()
            == 0
        ), "the refusal wrote no Message row"
        assert (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .count()
            == 0
        ), "the refusal wrote no Run of any generation"


def test_old_pending_jobs_are_not_claimed_relayed_or_expired(
    owner, monkeypatch, tmp_path
):
    """Nothing this runtime owns is claimed, relayed, expired or pruned.

    Every door runs, not a stand-in predicate: the exact command claim
    (:func:`claim_run`), the relay's own selection scan
    (:func:`claim_outbox_batch`), the retention expiry metrics
    (:func:`dry_run_retention`) and the actual prune (:func:`run_retention`
    with ``dry_run=False``). The comparison covers related rows, leases,
    status, outbox attempt fields and the artifact's file bytes, and the
    native lane's own rows are the only movement.

    Non-vacuous both ways: the old lanes' envelopes carry real ``processed_at``
    stamps past the messaging cutoff - the only form the deletion queries
    target - alongside a settled disposition, a resolved exhaustion, a
    quarantined failure with its failure notice and a conflict sharing the
    failure's source key; the native lane seeds the same shape and every one
    of those rows really moves.
    """
    store_root = tmp_path / "artifacts"
    store_root.mkdir()
    old_id = _seed_old_conversation(owner, "Old pending work")
    session_id = _seed_old_graph6_job(owner, old_id)
    unknown_id = _seed_old_conversation(
        owner, "Unknown marker lane", agent_runtime="v5-legacy-1"
    )
    # Baseline BEFORE either old lane's episode is seeded, so the delta below
    # speaks only about the rows THIS case seeds - no global count to be
    # polluted by another module's legitimate rows.
    with TestSessionLocal() as db:
        metrics_base = dry_run_retention(db)
    _seed_terminal_episode(
        owner, old_id, days_old=60, store_root=store_root, source_sequence=701
    )
    _seed_terminal_episode(
        owner,
        unknown_id,
        days_old=60,
        store_root=store_root,
        source_sequence=702,
    )
    old_lane = _fingerprint(
        TestSessionLocal(), conversation_ids=[old_id, unknown_id]
    )
    old_digests = _artifact_digests(
        store_root, conversation_ids=[old_id, unknown_id]
    )
    with TestSessionLocal() as db:
        run_id = _run_of(db, session_id)
        metrics_before = dry_run_retention(db)
        assert {
            key: metrics_before[key] - metrics_base[key]
            for key in metrics_before
            if key.startswith("eligible_")
        } == dict.fromkeys(
            (
                "eligible_events",
                "eligible_checkpoints",
                "eligible_runs",
                "eligible_message_dispositions",
                "eligible_message_exhaustions",
                "eligible_message_failures",
                "eligible_message_failure_conflicts",
                "eligible_retention_tasks",
                "eligible_run_dispatch_outbox",
                "eligible_event_outbox",
            ),
            0,
        ), (
            "seeding only the two old lanes moves NOTHING into any expiry set: "
            "their published command/control/event envelopes, their settled "
            "disposition, resolved exhaustion, quarantined failure and shared-"
            "key conflict are all outside every messaging deletion query, so "
            "an unscoped query would have counted them here"
        )
        relayed_old = claim_outbox_batch(
            TestSessionLocal, conversation_id=uuid.UUID(old_id), limit=10
        )
        relayed_unknown = claim_outbox_batch(
            TestSessionLocal, conversation_id=uuid.UUID(unknown_id), limit=10
        )
        assert relayed_old == [] and relayed_unknown == [], (
            "the relay scan leases, publishes and rewrites nothing bound to a "
            "conversation this runtime does not own"
        )
    # The native lane's own work, so a sweep that swept nothing at all could
    # not pass: this runtime's expired rows DO move, and only its own.
    native_id = _seed_old_conversation(
        owner, "Native terminal lane", agent_runtime=RUNTIME_GENERATION
    )
    native_episode = _seed_terminal_episode(
        owner,
        native_id,
        days_old=60,
        store_root=store_root,
        published=True,
        source_sequence=703,
    )
    with TestSessionLocal() as db:
        relayed_native = claim_outbox_batch(
            TestSessionLocal, conversation_id=uuid.UUID(native_id), limit=10
        )
    assert len(relayed_native) == 1, "the same scan claims this runtime's own work"
    with TestSessionLocal() as db:
        native_rows = (
            db.query(Outbox)
            .filter(Outbox.conversation_id == uuid.UUID(native_id))
            .all()
        )
    assert all(
        row.publish_attempts == 1 and row.publisher_claim_id is not None
        for row in native_rows
    ), "the native lane's own envelope paid exactly one attempt and leased"
    with TestSessionLocal() as db:
        decision = claim_run(
            db,
            run_id=run_id,
            generation=1,
            epoch=db.get(MessageTransportState, 1).transport_epoch,
            worker_id="native-boundary",
            lease_seconds=600,
        )
    assert decision.kind == "disposed"
    assert decision.code == "session_generation_unavailable"
    with TestSessionLocal() as db:
        selected = (
            db.query(Outbox)
            .join(Conversation)
            .filter(
                Outbox.run_id == run_id,
                native_conversation_predicate(),
            )
            .count()
        )
        assert selected == 0
    with TestSessionLocal() as db:
        events_before = {
            conversation_id: db.query(Event).filter_by(
                conversation_id=uuid.UUID(conversation_id)
            ).count()
            for conversation_id in (old_id, unknown_id, native_id)
        }
        metrics_after = dry_run_retention(db)
        retention = run_retention(db)
        events_after = {
            conversation_id: db.query(Event).filter_by(
                conversation_id=uuid.UUID(conversation_id)
            ).count()
            for conversation_id in (old_id, unknown_id, native_id)
        }
        after = _fingerprint(db, conversation_ids=[old_id, unknown_id])
        held = db.get(ConversationSession, session_id)
        assert (
            held.state_version == 1
            and held.graph_version == 6
            and held.status == "active"
        )
    assert after == old_lane
    assert (
        _artifact_digests(store_root, conversation_ids=[old_id, unknown_id])
        == old_digests
    ), "no artifact byte moved"
    assert events_after[old_id] == events_before[old_id] == 2
    assert events_after[unknown_id] == events_before[unknown_id] == 2
    assert events_after[native_id] == 0, "the native lane's own expired events pruned"
    assert events_before[native_id] == 2
    assert retention["pruned_events"] >= 2
    eligible_delta = {
        key: metrics_after[key] - metrics_before[key]
        for key in metrics_after
        if key.startswith("eligible_")
    }
    assert eligible_delta == {
        "eligible_events": 2,
        "eligible_checkpoints": 1,
        "eligible_runs": 1,
        "eligible_message_dispositions": 1,
        "eligible_message_exhaustions": 1,
        "eligible_message_failures": 1,
        "eligible_message_failure_conflicts": 1,
        "eligible_run_dispatch_outbox": 2,
        "eligible_event_outbox": 1,
    } | {
        key: 0
        for key in eligible_delta
        if key
        not in {
            "eligible_events",
            "eligible_checkpoints",
            "eligible_runs",
            "eligible_message_dispositions",
            "eligible_message_exhaustions",
            "eligible_message_failures",
            "eligible_message_failure_conflicts",
            "eligible_run_dispatch_outbox",
            "eligible_event_outbox",
        }
    }, (
        "the expiry set gained exactly the native lane's own events, run, "
        "checkpoint thread, published envelopes and messaging rows: not one "
        "old-lane row entered it"
    )
    assert all(
        retention[key] >= 1
        for key in (
            "pruned_message_dispositions",
            "pruned_message_exhaustions",
            "pruned_message_failures",
            "pruned_message_failure_notices",
            "pruned_message_failure_conflicts",
            "pruned_run_dispatch_outbox",
            "pruned_event_outbox",
        )
    ), (
        "the same sweep really moves every one of the native lane's rows "
        "its envelopes published - proof against a sweep that swept nothing"
    )
    with TestSessionLocal() as db:
        native_processed = (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == uuid.UUID(native_id),
                Outbox.processed_at.is_not(None),
            )
            .count()
        )
        native_exhausted = (
            db.query(MessageExhaustion)
            .filter(MessageExhaustion.run_id == native_episode["run_id"])
            .count()
        )
        native_failures = (
            db.query(MessageFailure)
            .filter(MessageFailure.conversation_id == uuid.UUID(native_id))
            .count()
        )
    assert (
        native_processed == 0
        and native_exhausted == 0
        and native_failures == 0
    ), "no native-lane messaging or published-envelope row survived the sweep"
    with TestSessionLocal() as db:
        old_outbox = (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id.in_(
                    [uuid.UUID(old_id), uuid.UUID(unknown_id)]
                )
            )
            .all()
        )
    assert all(
        row.publish_attempts == 0
        and row.publisher_claim_id is None
        and row.publisher_lease_until is None
        for row in old_outbox
    ), "no old envelope paid an attempt or took a publisher lease"
    # Clean up the native lane's synthetic 60-day-old unacknowledged outbox row
    # so subsequent tests sharing test.db do not see a backdated active-runtime backlog.
    with TestSessionLocal() as db:
        db.query(Outbox).filter(
            Outbox.conversation_id == uuid.UUID(native_id)
        ).delete(synchronize_session=False)
        db.commit()


def _run_of(db, session_id) -> uuid.UUID:
    run = (
        db.query(Run)
        .filter(Run.session_id == session_id, Run.graph_version == 6)
        .one()
    )
    return run.id


# --- spine and G0: one graph, one thread, no bridge, truthful ends ---


def test_new_conversation_two_turns_share_one_thread(client, authorized_client, monkeypatch, tmp_path):
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    conversation_id = journey.create_conversation(title="One thread")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.submit("second turn")["status_code"] == 202
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        sessions = db.query(ConversationSession).filter_by(
            conversation_id=uuid.UUID(conversation_id)
        ).all()
    assert len(sessions) == 1
    assert journey.threads == [str(sessions[0].id)]
    assert journey.live_factory_calls == []


def test_first_answer_appears_in_second_request(client, authorized_client, monkeypatch, tmp_path):
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    journey.create_conversation(title="Continuity")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.submit("second turn")["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.script_consumed == 4
    assert journey.requests == 4
    second_interpretation = journey.transport.observed_requests[2]
    second_answer = journey.transport.observed_requests[3]
    assert any(_FIRST_ANSWER in content for content in second_interpretation)
    assert any(_FIRST_ANSWER in content for content in second_answer)


def test_native_worker_never_builds_inmemory_saver(client, authorized_client, monkeypatch, tmp_path):
    built: list[str] = []
    maintained_saver = InMemorySaver

    def counting_saver(*args, **kwargs):
        built.append("in-memory")
        return maintained_saver(*args, **kwargs)

    monkeypatch.setattr("langgraph.checkpoint.memory.InMemorySaver", counting_saver)
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    conversation_id = journey.create_conversation(title="No bridge")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.threads == [_session_id_of(conversation_id)]
    assert built == []
    assert _bridge_symbols() == []


def _session_id_of(conversation_id: str) -> str:
    with TestSessionLocal() as db:
        sessions = db.query(ConversationSession).filter_by(
            conversation_id=uuid.UUID(conversation_id)
        ).all()
    assert len(sessions) == 1
    return str(sessions[0].id)


def test_worker_never_calls_task_turn(client, authorized_client, monkeypatch, tmp_path):
    bridge_calls: list[str] = []

    def counting_build_task_graph(*args, **kwargs):
        bridge_calls.append("task-turn")
        raise AssertionError("the bridge is gone: nothing may build it")

    monkeypatch.setattr("src.openship.runs.task_graph.build_task_graph", counting_build_task_graph)
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    journey.create_conversation(title="No task turn")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    assert bridge_calls == []
    assert _bridge_symbols() == []
    assert journey.script_consumed == 2
    assert journey.live_factory_calls == []


def test_invalid_interpretation_never_mints_task_or_dispatch(client, authorized_client, monkeypatch, tmp_path):
    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="interpretation-invalid"
    )
    journey.create_conversation(title="Invalid interpretation")
    assert journey.submit("what does this mean?")["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.script_consumed == 1
    published = [
        item for item in journey.snapshot()["messages"] if item["role"] == "assistant"
    ]
    assert len(published) == 1
    assert "started no task" in published[0]["content"]
    ledger = journey.ledger()
    assert (
        ledger["tasks"]
        == ledger["plans"]
        == ledger["operations"]
        == ledger["step_attempts"]
        == ledger["input_bindings"]
        == 0
    )


def test_new_episode_clears_transients_not_entries(client, authorized_client, monkeypatch, tmp_path):
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    journey.create_conversation(title="Transients")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.submit("second turn")["status_code"] == 202
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        entries = (
            db.query(SessionEntry)
            .filter_by(session_id=uuid.UUID(_session_id_of(journey.conversation_id)))
            .all()
        )
    inputs = [item for item in entries if item.stable_id.startswith("input:")]
    assert len(inputs) == 2
    assert len(entries) == 4
    transcript = journey.snapshot()["messages"]
    roles = [item["role"] for item in transcript]
    assert roles == ["user", "assistant", "user", "assistant"]


def test_gate_off_never_calls_legacy_factory(client, authorized_client, monkeypatch):
    """Gate-closed submissions refuse at the v6 door and touch no writer.

    The maintained chat writer branch (the only pre-Task-10 v5 writer that
    stays for manual non-agent callers) is the counted evidence: a closed-gate
    agent submission must not reach it, and the refusal lands before any row.
    """
    monkeypatch.setattr(settings, "planning_v2_enabled", False)
    legacy_calls: list[str] = []
    maintained_writer = __import__(
        "src.openship.runs.service", fromlist=["submit_turn"]
    ).submit_turn

    def counting_writer(*args, **kwargs):
        legacy_calls.append("submit-turn")
        return maintained_writer(*args, **kwargs)

    monkeypatch.setattr("src.openship.runs.service.submit_turn", counting_writer)
    creation = client.post(
        "/api/conversations", json={"title": "Closed gate"}, headers=authorized_client
    )
    assert creation.status_code == 201, creation.text
    conversation_id = creation.json()["id"]
    before = _fingerprint(TestSessionLocal())
    response = client.post(
        f"/api/runs/{conversation_id}/messages",
        json={"content": "start", "client_request_id": str(uuid.uuid4())},
        headers=authorized_client,
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "planning_v2_disabled"
    after = _fingerprint(TestSessionLocal())
    assert after == before
    assert legacy_calls == []
    with TestSessionLocal() as db:
        assert (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .count()
            == 0
        )


def test_native_state_version_is_two(client, authorized_client, monkeypatch, tmp_path):
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    conversation_id = journey.create_conversation(title="State two")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        sessions = db.query(ConversationSession).filter_by(
            conversation_id=uuid.UUID(conversation_id)
        ).all()
        conversation = db.get(Conversation, uuid.UUID(conversation_id))
    assert len(sessions) == 1
    assert sessions[0].state_version == STATE_VERSION
    assert sessions[0].graph_version == 6
    assert conversation.agent_runtime == RUNTIME_GENERATION


def test_real_planner_to_verified_end_without_seeded_rows(
    client, authorized_client, monkeypatch, tmp_path
):
    """G1a: the real worker plans, executes and verifies with zero seeded rows.

    Everything enters through the application: the upload door, real inbox
    admission, the durable queue and the real :class:`Worker`. No task, plan,
    attempt or verdict row is seeded anywhere; the product writes them, and the
    stored plan is the canonical document the verifier reads back.
    """
    import hashlib
    import json

    from src.openship.artifacts.models import Artifact
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.models import Event
    from src.openship.runs.tasks.models import (
        TaskPlanRecord,
        TaskRecord,
        TaskStepAttempt,
    )
    from src.openship.runs.tasks.v6_contracts import TaskPlanV2

    wages = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"
    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="native-wages", tools=True
    )
    # The sandbox transport is execution-capable: it stages the bytes this lane
    # uploaded and runs the program the step submitted, so the published result
    # is whatever that program computed - the mean below is what the lane asks
    # of those bytes afterwards, never what the sandbox answers.
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Real wages")
    artifact_id = journey.upload_csv("wages.csv", wages)
    journey.set_agent_mode("auto")

    before = journey.ledger()
    assert before["tasks"] == 0 and before["plans"] == 0
    assert before["step_attempts"] == 0 and before["operations"] == 0

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    )
    assert journey.drain() == [True]

    ledger = journey.ledger()
    assert ledger["tasks"] == 1
    assert ledger["plans"] == 1
    assert ledger["step_attempts"] == 1
    assert ledger["operations"] == 1

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one()
        )
        attempt = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=task.id)
            .one()
        )
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=task.run_id, status="succeeded")
            .one()
        )
        uploaded = db.get(Artifact, uuid.UUID(artifact_id))
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "result.json",
            )
            .one()
        )

    assert task.status == "completed"
    assert json.loads(task.verified_steps_json) == ["compute"]
    assert attempt.step_id == "compute" and attempt.status == "succeeded"
    plan = TaskPlanV2.model_validate_json(row.plan_json)
    assert plan.schema_version == 2
    assert plan.revision == row.revision
    assert row.digest == hashlib.sha256(row.plan_json.encode("utf-8")).hexdigest()
    assert uploaded is not None
    assert uploaded.sha256 == hashlib.sha256(wages.encode()).hexdigest()
    assert published is not None
    # The staged input the operation pinned is the uploaded CSV itself. The
    # v6 task-input authority stores each input as its artifact reference plus
    # the durable pin that authorized it; the bytes the sandbox saw are the
    # upload's own.
    pinned = json.loads(operation.input_artifact_refs)
    staged_sha = {}
    for item in pinned:
        if not isinstance(item, dict):
            continue
        artifact = item.get("artifact", item)
        if isinstance(artifact, dict) and artifact.get("id") is not None:
            staged_sha[str(artifact["id"])] = artifact.get("sha256")
    assert staged_sha.get(str(uploaded.id)) == uploaded.sha256
    # The published product is checked against the STORED input, not a scripted
    # constant: the CSV bytes this lane's upload door stored are parsed here
    # independently, and the mean they carry is the mean the published result
    # must name. A fixture that answered 35.0 without the CSV agreeing fails.
    stored_csv = (journey.store.root / uploaded.relative_storage_key).read_bytes()
    rows = stored_csv.decode("utf-8").splitlines()
    header = rows[0].split(",")
    wage_column = header.index("wage")
    wages_values = [int(line.split(",")[wage_column]) for line in rows[1:] if line]
    computed_mean = sum(wages_values) / len(wages_values)
    published_bytes = (journey.store.root / published.relative_storage_key).read_bytes()
    assert json.loads(published_bytes) == {"mean": computed_mean}
    with TestSessionLocal() as db:
        assistant = (
            db.query(Message)
            .filter(
                Message.conversation_id == uuid.UUID(conversation_id),
                Message.role == "assistant",
            )
            .one()
        )
    assert "verified" in assistant.content and "compute" in assistant.content
    assert journey.live_factory_calls == []

    # The product-created verdict: the attempt the product wrote carries the
    # operation it ran, and the verdict the finish advanced on landed as a
    # durable ``task.verification_recorded`` event - the RECORD the product
    # created, read back from the ledger, never re-derived here. Its identity
    # is the task, step and plan revision the product ran, its verdict is the
    # passing status, and its evidence names the published product. Nothing
    # here was seeded.
    assert str(attempt.operation_id) == str(operation.id)
    assert json.loads(task.verified_steps_json) == [step.id for step in plan.steps]
    with TestSessionLocal() as db:
        verdict_events = (
            db.query(Event)
            .filter(
                Event.conversation_id == uuid.UUID(conversation_id),
                Event.run_id == task.run_id,
                Event.type == "task.verification_recorded",
            )
            .all()
        )
    assert len(verdict_events) == 1
    verdict = json.loads(verdict_events[0].payload)
    assert verdict["task_id"] == str(task.id)
    assert verdict["step_id"] == "compute"
    assert verdict["plan_revision"] == row.revision
    assert verdict["status"] == "passed"
    assert verdict["criterion_ids"] and all(
        item == "mean-wage" for item in verdict["criterion_ids"]
    )
    assert str(published.id) in verdict["evidence_refs"]
    # The graph's OWN verified END, read from the final checkpoint: the turn
    # stopped at the verified finish the product reached, not a scripted line.
    checkpoint = journey.saver.get_tuple(
        {
            "configurable": {
                "thread_id": journey.threads[-1],
                "checkpoint_ns": "",
            }
        }
    )
    final = checkpoint.checkpoint["channel_values"]
    assert final.get("finish_reason") == "verified"


def test_copilot_plan_stops_before_any_dispatch(
    client, authorized_client, monkeypatch, tmp_path
):
    """A Copilot plan stops at the approval boundary: no operation is created.

    Publication on a Copilot run routes to the plan gate, which ends the
    episode at the approval boundary. The durable ledger answers: the plan
    landed, but no step attempt, operation or input binding exists - the
    consent the account's Copilot mode asks for is what authorizes the
    dispatch, and this turn never mints it.
    """
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.models import (
        TaskDecisionRecord,
        TaskInputBinding,
        TaskRecord,
        TaskStepAttempt,
    )

    wages = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"
    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="native-wages", tools=True
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Copilot wages")
    journey.upload_csv("wages.csv", wages)
    journey.set_agent_mode("copilot")

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    )
    assert journey.drain() == [True], "the worker parked the wait and processed the command"

    ledger = journey.ledger()
    assert ledger["tasks"] == 1 and ledger["plans"] == 1
    assert (
        ledger["step_attempts"] == 0
    ), "the parked Copilot plan dispatched nothing"
    assert ledger["operations"] == 0, "the parked Copilot plan created no operation"

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        run = db.get(Run, task.run_id)
        session = db.get(ConversationSession, run.session_id)
        assert (
            db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        ), "no attempt row exists for the stopped plan"
        assert (
            db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        ), "no input binding exists for the stopped plan"
        assert (
            db.query(ToolOperation).filter_by(run_id=run.id).count() == 0
        ), "no operation exists for the stopped plan"
        assert (
            db.query(TaskDecisionRecord).filter_by(task_id=task.id).count() == 0
        ), "this round stops at the boundary; the approval wait is the next round's door"

    assert run.status == "completed"
    assert task.status == "planned"
    assert session.status == "idle"
    assert session.owner_run_id is None
    assert journey.live_factory_calls == []


def test_result_only_step_verifies_from_the_products_own_producer(
    client, authorized_client, monkeypatch, tmp_path
):
    """A result-only step verifies from the producer the PRODUCT executed and verified.

    The whole episode runs through the application: the plan lands with a
    python producer and a capability-free consume step whose only evidence is
    the declared ``step_output`` selector; the worker executes the producer,
    the verify edge lands the producer's verdict through the product, and the
    consume step then verifies from that declared, verified producer input -
    no seeded verdict, no hand-built plan, no test-side verifier call. The
    durable records the product created carry the identities: the ledger
    holds exactly one attempt (the producer's - the result-only step never
    invents an operation), and each step's passing verdict lands as its own
    ``task.verification_recorded`` event naming the task, step, plan revision,
    verdict and the published evidence.
    """
    import hashlib
    import json

    from src.openship.artifacts.models import Artifact
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.models import Event
    from src.openship.runs.tasks.models import (
        TaskPlanRecord,
        TaskRecord,
        TaskStepAttempt,
    )
    from src.openship.runs.tasks.v6_contracts import TaskPlanV2

    wages = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"
    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="native-wages-result-only",
        tools=True,
    )
    wage_values = [int(line.split(",")[1]) for line in wages.splitlines()[1:] if line]
    computed_mean = sum(wage_values) / len(wage_values)
    # Execution-capable sandbox: the published mean is what the submitted
    # program computed over the staged CSV bytes, asked of the store below.
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Result only")
    artifact_id = journey.upload_csv("wages.csv", wages)
    journey.set_agent_mode("auto")

    before = journey.ledger()
    assert before["tasks"] == 0 and before["plans"] == 0
    assert before["step_attempts"] == 0 and before["operations"] == 0

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    )
    assert journey.drain() == [True]

    ledger = journey.ledger()
    # The producer executed once; the result-only step never charged an
    # attempt of its own - its verdict comes from the declared input.
    assert ledger["tasks"] == 1
    assert ledger["plans"] == 1
    assert ledger["step_attempts"] == 1
    assert ledger["operations"] == 1

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one()
        )
        attempts = (
            db.query(TaskStepAttempt).filter_by(task_id=task.id).all()
        )
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=task.run_id, status="succeeded")
            .one()
        )
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "result.json",
            )
            .one()
        )
        verdict_events = (
            db.query(Event)
            .filter(
                Event.conversation_id == uuid.UUID(conversation_id),
                Event.run_id == task.run_id,
                Event.type == "task.verification_recorded",
            )
            .all()
        )

    assert task.status == "completed"
    assert json.loads(task.verified_steps_json) == ["produce", "consume"]
    assert len(attempts) == 1
    assert attempts[0].step_id == "produce" and attempts[0].status == "succeeded"
    plan = TaskPlanV2.model_validate_json(row.plan_json)
    assert [step.id for step in plan.steps] == ["produce", "consume"]
    assert plan.steps[1].capability is None
    assert plan.steps[1].input_bindings[1].kind == "step_output"
    assert plan.steps[1].completion_criteria[0].evidence_bindings[0].selector.step_id == "produce"

    with TestSessionLocal() as db:
        uploaded = db.get(Artifact, uuid.UUID(artifact_id))
    assert uploaded is not None
    assert uploaded.sha256 == hashlib.sha256(wages.encode()).hexdigest()
    published_bytes = (journey.store.root / published.relative_storage_key).read_bytes()
    assert json.loads(published_bytes) == {"mean": computed_mean}

    # The product-created verdict records: one per step, each naming its own
    # identity and passing verdict over the published evidence.
    by_step = {json.loads(event.payload)["step_id"]: event for event in verdict_events}
    assert sorted(by_step) == ["consume", "produce"]
    for step_id in ("produce", "consume"):
        payload = json.loads(by_step[step_id].payload)
        assert payload["task_id"] == str(task.id)
        assert payload["step_id"] == step_id
        assert payload["plan_revision"] == row.revision
        assert payload["status"] == "passed"
        assert str(published.id) in payload["evidence_refs"]
    assert journey.live_factory_calls == []
