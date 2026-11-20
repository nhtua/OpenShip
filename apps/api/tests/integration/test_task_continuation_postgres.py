"""PostgreSQL qualification of the planning046 successor-handoff disposition.

Three legs on real PG rows, on 15A's bounded-endpoint pattern with the
credential-free lane's own seeding helpers: a fresh schema upgrades through
the whole chain to ``planning046`` and a RESOLVED stop lane - the request
consumed and the task cancelled through the maintained apply door - settles
its wait through the wait-to-END disposition, landing exactly one
``task-wait-to-end:{task}`` receipt under the live session authority; a
parked-wait lane whose recorded request is past wall-clock expiry gets the
durable ``expired`` word, settles its run forward once through ``timed_out``
and converges on replay while its ledger and job stay uncharged; and a
grant-bearing decision with its recorded successor COMPOSES - the
disposition defers to 16C's reconciler, the cursor swap lands once on PG
rows and the crash re-admission replays the recorded receipt. Credentials
are never written: the endpoint comes from the process environment only.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from src.openship.runs.models import Run, RunJob
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
)
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.continuation import reconcile_wait_to_end
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskRecord,
    TaskRunBinding,
)
from tests.integration.postgres import bounded_postgres_url
from tests.test_task_continuation_handoff import (
    _live_authority,
    _seed_open_request_lane,
    _seed_reconciled_handoff,
    _seed_resolved_stop_lane,
)

pytestmark = pytest.mark.postgres


def _run_alembic(api_root: Path, tmp_path: Path, url: str, *args: str):
    config_path = tmp_path / f"alembic-{uuid.uuid4().hex}.ini"
    config_path.write_text(
        f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
        f"sqlalchemy.url = {url.replace('%', '%%')}\n"
        "[loggers]\nkeys = root,sqlalchemy,alembic\n"
        "[handlers]\nkeys = console\n"
        "[formatters]\nkeys = generic\n"
        "[logger_root]\nlevel = WARN\nhandlers =\n"
        "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
        "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
        "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
        "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
    )
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(config_path), *args],
        cwd=api_root,
        env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )


@pytest.fixture
def owned_schema(tmp_path):
    endpoint = os.environ.get("TEST_POSTGRES_URL")
    if not endpoint:
        pytest.skip(
            "TEST_POSTGRES_URL is required for PostgreSQL handoff qualification"
        )
    base_url = bounded_postgres_url(endpoint)
    parsed = make_url(base_url)
    schema = f"openship_handoff_{uuid.uuid4().hex}"
    created = False
    admin = create_engine(base_url)
    engine = None
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        options = parsed.query.get("options", "")
        url = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()}, append=False
        ).render_as_string(hide_password=False)
        engine = create_engine(url)
        yield schema, url, engine
    finally:
        if engine is not None:
            engine.dispose()
        if created and re.fullmatch(r"openship_handoff_[0-9a-f]{32}", schema):
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_fresh_chain_to_046_settles_a_resolved_stop_on_pg(owned_schema, tmp_path):
    """The chain lands head with zero new revisions, and the maintained doors
    plus the disposition run on PG: a stop consumed through the apply door
    settles the wait as ONE deterministic receipt - and only one - under the
    live session authority, with no grant and no successor minted."""
    _, url, _ = owned_schema
    api_root = Path(__file__).parents[2]
    assert len(list((api_root / "alembic" / "versions").glob("[0-9]*.py"))) == 46
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    with create_engine(url).connect() as connection:
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "planning046"
        )
    engine = create_engine(url)
    with Session(engine) as db:
        task, decision_id = _seed_resolved_stop_lane(db)
        cursor = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert cursor.model_dump() == {
            "run_id": task.run_id,
            "task_id": task.id,
            "stage": "finished",
            "stage_key": None,
            "decision_id": decision_id,
        }
        session = db.get(ConversationSession, db.get(Run, task.run_id).session_id)
        assert session.accepted_checkpoint_id == f"task-wait-to-end:{task.id}"
        assert session.accepted_head_id is not None
        assert session.accepted_checkpoint_digest == (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .one()
            .checkpoint_digest
        )
        # One receipt only: the ledger keeps the disposition's word once.
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 1
        )
        # No old-task authority: the stop granted nothing and the disposition
        # mints nothing - no grant, no successor, no second lineage row.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.query(TaskRunBinding).filter_by(task_id=task.id).count() == 0
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
            .resuming_run_id
            is None
        )
        # The long wait charged nothing on the ledger: counters, active time
        # and the stop's consumed word stay where the apply door left them.
        task_row = db.get(TaskRecord, task.id)
        assert task_row.status == "cancelled"
        assert task_row.active_ms == 0
        assert (
            db.query(TaskAllowanceRecord)
            .filter_by(task_id=task.id)
            .one()
            .consumed_json
            != ""
        )
        # Replay converges: the recorded receipt governs, the head stays put.
        replay = reconcile_wait_to_end(
            db, owner=_live_authority(db, task), task_id=task.id
        )
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        assert session.accepted_head_id == (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .one()
            .id
        )
    engine.dispose()


def test_parked_wait_past_expiry_settles_once_on_pg(owned_schema, tmp_path):
    """A parked v6 wait whose recorded request is past its expiry settles
    ONCE on PG: the durable ``expired`` word, the run's one forward step to
    ``timed_out``, the claim released - capacity free, charges untouched -
    and a crash replay lands no second receipt."""
    _, url, _ = owned_schema
    api_root = Path(__file__).parents[2]
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    engine = create_engine(url)
    with Session(engine) as db:
        task = _seed_open_request_lane(db, past_expiry=True)
        origin = db.get(Run, task.run_id)
        # The parking door's committed shape, restated on PG: waiting status,
        # one fence step, the claim released - capacity already free.
        origin.status = "waiting_input"
        origin.fence += 1
        job = RunJob(run_id=origin.id, fence=origin.fence)
        db.add(job)
        db.flush()
        job_id = job.id
        db.commit()
        allowance_before = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        counters_before = (task.counters_json, task.active_ms, task.updated_at)
        cursor = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert cursor.stage == "finished"
        assert cursor.run_id == task.run_id
        row = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
        )
        # P6's durable word under authority: the past-expiry OPEN row now
        # reads expired - truthful, and the wait is settled at END.
        assert row.state == "expired"
        # The parked wait's run settles forward ONCE through its terminal
        # word and charges nothing: the wait released capacity already.
        origin = db.get(Run, task.run_id)
        assert origin.status == "timed_out"
        assert origin.ended_at is not None
        assert origin.attempt == 0
        assert origin.usage is None
        assert db.get(RunJob, job_id).owner_id is None
        assert db.get(RunJob, job_id).lease_until is None
        task_row = db.get(TaskRecord, task.id)
        assert (task_row.counters_json, task_row.active_ms, task_row.updated_at) == counters_before
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )
        session = db.get(ConversationSession, origin.session_id)
        assert session.accepted_checkpoint_id == f"task-wait-to-end:{task.id}"
        # Crash replay converges: one receipt, one terminal word.
        replay = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        assert db.get(Run, task.run_id).status == "timed_out"
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 1
        )
    engine.dispose()


def test_grant_bearing_decision_composes_over_pg(owned_schema, tmp_path):
    """A grant-bearing decision WITH its recorded successor COMPOSES on PG:
    16A admits once, 16C's cursor swap lands, and the wait-to-END door
    defers to the reconciler - one successor, one task block, one receipt,
    and the crash re-admission replays the recorded swap."""
    _, url, _ = owned_schema
    api_root = Path(__file__).parents[2]
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    engine = create_engine(url)
    with Session(engine) as db:
        task, decision_id, successor = _seed_reconciled_handoff(db)
        allowance_before = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        cursor = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        # The composition names the SUCCESSOR's cursor - the swap 16C owns,
        # restated nowhere here - and it stays on the SAME task: no second
        # task block, no extra grant, no extra lineage row.
        assert cursor.run_id == successor.id
        assert cursor.task_id == task.id
        session = db.get(ConversationSession, successor.session_id)
        assert session.accepted_checkpoint_id == f"task-resume:{decision_id}"
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 1
        )
        assert (
            db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        )
        assert (
            [row.run_id for row in db.query(TaskRunBinding).filter_by(task_id=task.id).all()]
            == [successor.id]
        )
        assert (
            db.query(TaskRecord).filter(TaskRecord.conversation_id == task.conversation_id).count()
            == 1
        )
        # Grants RAISE the pinned ceiling; they never charge it.
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )
        # The crash re-admission replays the recorded swap, never a second
        # receipt: the head stays put and the successor stays queued.
        replay = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        assert db.get(Run, successor.id).status == "queued"
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 1
        )
    engine.dispose()
