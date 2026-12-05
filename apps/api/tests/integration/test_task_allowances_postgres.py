"""Disposable PostgreSQL migration and cross-run allowance proof."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION
from src.openship.runs.tasks.allowances import (
    TaskAllowanceRecord,
    TaskWorkReservation,
    WorkCharge,
    allowance_row,
    charge_dispatch_reservation,
    reserve_task_work,
    settle_dispatch_reservations,
)
from src.openship.runs.tasks.contracts import TaskContext
from src.openship.runs.tasks.models import TaskRecord, TaskRunBinding
from src.openship.runs.tasks.v6_clock import (
    close_active_interval,
    open_active_interval,
)
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
from src.openship.workspace.models import Project
from tests.integration.postgres import bounded_postgres_url

pytestmark = pytest.mark.postgres


def _pinned_v6_configuration(
    run_id,
    project_id,
    conversation_id,
    user_id,
    *,
    episode_tool_calls=64,
    active_deadline_at=None,
):
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    context = TaskContext(
        root_run_id=run_id,
        project_id=project_id,
        conversation_id=conversation_id,
        initiator_id=user_id,
        scope="conversation",
        mode="copilot",
        graph_version=6,
        original_intent="Run allowance integration check.",
    )
    return ExecutionConfigV6(
        session_id=uuid.uuid4(),
        session_epoch=1,
        input_frontier=0,
        runtime_generation=RUNTIME_GENERATION,
        aws_read_catalog_digest="a" * 64,
        task_context=context,
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=32,
            max_tool_calls=episode_tool_calls,
            max_model_turns=128,
            max_generation_attempts=256,
            max_output_tokens=48_000,
            active_deadline_at=active_deadline_at,
        ),
    ).model_dump_json()


_SCHEMA_PREFIX = "openship_task_allowances_"


def _new_schema_name() -> str:
    return f"{_SCHEMA_PREFIX}{uuid.uuid4().hex}"


def _drop_owned_schema(engine, schema: str, *, created: bool) -> None:
    if not created:
        return
    if re.fullmatch(r"openship_task_allowances_[0-9a-f]{32}", schema) is None:
        raise ValueError("refusing to drop a schema outside this test's namespace")
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def test_disposable_schema_names_are_unique_and_cleanup_is_ownership_gated():
    first, second = _new_schema_name(), _new_schema_name()
    assert first != second
    assert first.startswith(_SCHEMA_PREFIX)
    assert second.startswith(_SCHEMA_PREFIX)

    class FakeEngine:
        def __init__(self):
            self.statements: list[str] = []

        def begin(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, statement):
            self.statements.append(str(statement))

    engine = FakeEngine()
    _drop_owned_schema(engine, first, created=False)
    assert not engine.statements
    _drop_owned_schema(engine, first, created=True)
    assert engine.statements == [f'DROP SCHEMA "{first}" CASCADE']


def test_missing_local_relation_never_falls_through_to_public(allowance_pg):
    service_url = bounded_postgres_url(
        os.environ["TEST_POSTGRES_URL"]
    )
    parsed = make_url(service_url)
    schema = _new_schema_name()
    admin = create_engine(service_url)
    created = False
    lane_engine = None
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        options = parsed.query.get("options", "")
        isolated = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()},
            append=False,
        )
        lane_engine = create_engine(isolated)
        with lane_engine.connect() as connection:
            assert connection.execute(
                text("SELECT to_regclass('public.runs')::oid")
            ).scalar_one_or_none() is not None
            assert connection.execute(text("SELECT current_schema()")).scalar_one() == schema
            assert connection.execute(
                text("SELECT to_regclass('runs')::oid")
            ).scalar_one_or_none() is None
    finally:
        if lane_engine is not None:
            lane_engine.dispose()
        _drop_owned_schema(admin, schema, created=created)
        admin.dispose()


def test_planning044_upgrades_populated_postgres_043_schema(tmp_path):
    bounded = bounded_postgres_url(os.environ["TEST_POSTGRES_URL"])
    parsed = make_url(bounded)
    schema = _new_schema_name()
    admin = create_engine(bounded)
    created = False
    lane_engine = None
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        options = parsed.query.get("options", "")
        lane_url = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()},
            append=False,
        ).render_as_string(hide_password=False)
        lane_engine = create_engine(lane_url)
        with lane_engine.begin() as connection:
            assert connection.execute(text("SELECT current_schema()")).scalar_one() == schema
            connection.execute(
                text("CREATE TABLE alembic_version "
                     "(version_num VARCHAR(32) PRIMARY KEY)")
            )
            connection.execute(
                text("INSERT INTO alembic_version VALUES ('planning043')")
            )
            # The seed mirrors the committed ``planning043`` surface exactly —
            # ``git show 8930c5e:apps/api/alembic/versions/043_task_allowances.py``
            # is the variant ``044_task_allowance_clock_ownership`` exists to
            # upgrade: no ``active_run_id``/``active_fence`` columns, no
            # reservation ``run_id``, the legacy ``uq_task_work_reservation_key``
            # UNIQUE pair and the weaker ``ck_task_allowances_counts`` CHECK.
            # Both FK constraints stay live, so a populated seed needs its real
            # ``task_records`` row (``044`` refuses legacy rows whose run/fence
            # provenance it cannot establish — see its refusal messages below).
            connection.execute(text("CREATE TABLE runs (id UUID PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE task_records (id UUID PRIMARY KEY)"))
            task_id = "50000000-0000-0000-0000-000000000001"
            connection.execute(
                text("INSERT INTO task_records VALUES (:task_id)"),
                {"task_id": task_id},
            )
            connection.execute(
                text(
                    "CREATE TABLE task_allowances ("
                    "task_id UUID NOT NULL PRIMARY KEY "
                    "REFERENCES task_records (id) ON DELETE CASCADE, "
                    "base_json TEXT NOT NULL, "
                    "consumed_json TEXT NOT NULL DEFAULT '{}', "
                    "reserved_json TEXT NOT NULL DEFAULT '{}', "
                    "usage_json TEXT NOT NULL DEFAULT '{}', "
                    "revision INTEGER NOT NULL DEFAULT 1, "
                    "count INTEGER NOT NULL DEFAULT 1, "
                    "active_started_at TIMESTAMPTZ, "
                    "active_deadline_at TIMESTAMPTZ, "
                    "active_ms BIGINT NOT NULL DEFAULT 0, "
                    "CONSTRAINT ck_task_allowances_counts "
                    "CHECK (revision >= 1 AND count >= 1 AND active_ms >= 0))"
                )
            )
            connection.execute(
                text(
                    "CREATE TABLE task_work_reservations ("
                    "id UUID PRIMARY KEY, "
                    "task_id UUID NOT NULL "
                    "REFERENCES task_allowances (task_id) ON DELETE CASCADE, "
                    "reservation_key VARCHAR(192) NOT NULL, charge_json TEXT NOT NULL, "
                    "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                    "CONSTRAINT uq_task_work_reservation_key "
                    "UNIQUE(task_id, reservation_key))"
                )
            )
            # A real populated row carries the pinned base allowance exactly as
            # ``allowances.TaskBaseAllowance`` persists it — never a placeholder
            # ``{}`` that ``_base_from_json`` would call incomplete.
            base_json = json.dumps(
                {
                    "steps": 32,
                    "tool_calls": 64,
                    "model_turns": 128,
                    "generation_attempts": 256,
                    "output_tokens": 48_000,
                    "active_ms": 24 * 60 * 60 * 1000,
                },
                sort_keys=True,
            )
            connection.execute(
                text(
                    "INSERT INTO task_allowances "
                    "(task_id, base_json, consumed_json, reserved_json, usage_json, "
                    "revision, count, active_started_at, active_deadline_at, active_ms) "
                    "VALUES (:task_id, :base_json, :consumed, '{}', '{}', 1, 1, NULL, "
                    "NULL, 37)"
                ),
                {
                    "task_id": task_id,
                    "base_json": base_json,
                    "consumed": '{"tool_calls":2}',
                },
            )
        lane_engine.dispose()
        lane_engine = None

        api_root = Path(__file__).parents[2]
        ini = tmp_path / "legacy-planning043.ini"
        ini.write_text(
            f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
            f"sqlalchemy.url = {lane_url.replace('%', '%%')}\n"
            "[loggers]\nkeys = root,sqlalchemy,alembic\n"
            "[handlers]\nkeys = console\n"
            "[formatters]\nkeys = generic\n"
            "[logger_root]\nlevel = WARN\nhandlers = console\n"
            "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
            "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
            "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
            "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
        )
        # Qualify exactly ``043 -> 044``: ``044`` is 043's compatibility successor
        # (alembic down_revision chain), while the alembic head is
        # ``045_task_input_authority``, whose real surface reflects
        # ``task_input_bindings`` — a table this 043-schema lane seed deliberately
        # does not build. ``upgrade head`` overshoots the transition under test.
        upgraded = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "planning044"],
            cwd=api_root,
            env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert upgraded.returncode == 0, upgraded.stderr
        lane_engine = create_engine(lane_url)
        with lane_engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT active_ms, consumed_json, active_run_id, active_fence "
                    "FROM task_allowances"
                )
            ).one()
            assert row.active_ms == 37
            assert row.consumed_json == '{"tool_calls":2}'
            assert row.active_run_id is None and row.active_fence is None
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == "planning044"

        task_id = "50000000-0000-0000-0000-000000000001"
        owner_run_id = "60000000-0000-0000-0000-000000000001"
        with lane_engine.begin() as connection:
            connection.execute(
                text("INSERT INTO runs VALUES (:run_id)"), {"run_id": owner_run_id}
            )
            connection.execute(
                text(
                    "INSERT INTO task_work_reservations "
                    "(id, task_id, reservation_key, charge_json, run_id) "
                    "VALUES (:id, :task_id, 'pg-owned-key', '{}', :run_id)"
                ),
                {
                    "id": "70000000-0000-0000-0000-000000000001",
                    "task_id": task_id,
                    "run_id": owner_run_id,
                },
            )
            connection.execute(
                text(
                    "UPDATE task_allowances SET active_started_at=clock_timestamp(), "
                    "active_deadline_at=clock_timestamp() + interval '1 minute', "
                    "active_run_id=:run_id, active_fence=1 WHERE task_id=:task_id"
                ),
                {"run_id": owner_run_id, "task_id": task_id},
            )

        def downgrade_to_043():
            return subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(ini),
                    "downgrade",
                    "planning043",
                ],
                cwd=api_root,
                env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )

        refused_reservation = downgrade_to_043()
        assert refused_reservation.returncode != 0
        assert "run-scoped reservations exist" in refused_reservation.stderr
        with lane_engine.begin() as connection:
            assert connection.execute(
                text("SELECT COUNT(*) FROM task_work_reservations")
            ).scalar_one() == 1
            active_owner = connection.execute(
                text(
                    "SELECT active_run_id, active_fence FROM task_allowances "
                    "WHERE task_id=:task_id"
                ),
                {"task_id": task_id},
            ).one()
            assert (str(active_owner.active_run_id), active_owner.active_fence) == (
                owner_run_id,
                1,
            )
            connection.execute(text("DELETE FROM task_work_reservations"))
        refused_interval = downgrade_to_043()
        assert refused_interval.returncode != 0
        assert "fenced active intervals exist" in refused_interval.stderr
        with lane_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE task_allowances SET active_started_at=NULL, "
                    "active_deadline_at=NULL, active_run_id=NULL, active_fence=NULL "
                    "WHERE task_id=:task_id"
                ),
                {"task_id": task_id},
            )
        reversed_migration = downgrade_to_043()
        assert reversed_migration.returncode == 0, reversed_migration.stderr
        with lane_engine.connect() as connection:
            assert connection.execute(
                text("SELECT active_ms FROM task_allowances WHERE task_id=:task_id"),
                {"task_id": task_id},
            ).scalar_one() == 37
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == "planning043"
    finally:
        if lane_engine is not None:
            lane_engine.dispose()
        _drop_owned_schema(admin, schema, created=created)
        admin.dispose()


@pytest.fixture(scope="module")
def allowance_pg(tmp_path_factory):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL allowance evidence")
    bounded = bounded_postgres_url(service_url)
    parsed = make_url(bounded)
    schema = _new_schema_name()
    original_options = parsed.query.get("options", "")
    schema_url = parsed.update_query_dict(
        {"options": f"{original_options} -c search_path={schema}".strip()},
        append=False,
    )
    lane_url = schema_url.render_as_string(hide_password=False)
    engine = create_engine(bounded)
    schema_created = False
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        schema_created = True
        yield from _migrate_and_test_session(
            tmp_path_factory, lane_url, engine, schema
        )
    finally:
        _drop_owned_schema(engine, schema, created=schema_created)
        if schema_created:
            with engine.connect() as connection:
                remaining = connection.execute(
                    text("SELECT to_regnamespace(:schema)"),
                    {"schema": schema},
                ).scalar_one()
                if remaining is not None:
                    raise AssertionError("owned test schema cleanup did not complete")
        engine.dispose()


def _migrate_and_test_session(tmp_path_factory, lane_url, base_engine, schema):
    with base_engine.connect() as connection:
        public_version_before = connection.execute(
            text("SELECT version_num FROM public.alembic_version")
        ).scalar_one()
        public_allowance_oid_before = connection.execute(
            text("SELECT to_regclass('public.task_allowances')::oid")
        ).scalar_one_or_none()
        public_reservation_oid_before = connection.execute(
            text("SELECT to_regclass('public.task_work_reservations')::oid")
        ).scalar_one_or_none()
    api_root = Path(__file__).parents[2]
    migration_engine = create_engine(lane_url)
    try:
        with migration_engine.begin() as connection:
            current_schema = connection.execute(text("SELECT current_schema()")).scalar_one()
            if not current_schema.startswith(_SCHEMA_PREFIX):
                raise RuntimeError("migration connection escaped its owned schema")
            connection.execute(
                text(
                    f'CREATE TABLE "{current_schema}".alembic_version '
                    "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                )
            )
    finally:
        migration_engine.dispose()
    ini = tmp_path_factory.mktemp("task-allowances") / "alembic.ini"
    ini.write_text(
        f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
        f"sqlalchemy.url = {lane_url.replace('%', '%%')}\n"
        "[loggers]\nkeys = root,sqlalchemy,alembic\n"
        "[handlers]\nkeys = console\n"
        "[formatters]\nkeys = generic\n"
        "[logger_root]\nlevel = WARN\nhandlers = console\n"
        "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
        "[logger_alembic]\nlevel = INFO\nhandlers =\nqualname = alembic\n"
        "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
        "level = NOTSET\nformatter = generic\n"
        "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
    )
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"],
        cwd=api_root,
        env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert migrated.returncode == 0, migrated.stderr
    with base_engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM public.alembic_version")
        ).scalar_one() == public_version_before
        assert connection.execute(
            text("SELECT to_regclass('public.task_allowances')::oid")
        ).scalar_one_or_none() == public_allowance_oid_before
        assert connection.execute(
            text("SELECT to_regclass('public.task_work_reservations')::oid")
        ).scalar_one_or_none() == public_reservation_oid_before
        assert connection.execute(
            text("SELECT to_regclass(:qualified)::oid"),
            {"qualified": f"{schema}.task_allowances"},
        ).scalar_one_or_none() is not None
    test_engine = create_engine(lane_url)
    try:
        yield sessionmaker(bind=test_engine, expire_on_commit=False)
    finally:
        test_engine.dispose()


def test_two_runs_share_atomic_task_allowance_and_replay(allowance_pg):
    with allowance_pg() as db:
        suffix = uuid.uuid4().hex
        user = User(
            username=f"allowance_{suffix}",
            email=f"allowance_{suffix}@example.test",
            password_hash="hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"allowance {suffix}")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="allowance"
        )
        db.add(conversation)
        db.flush()
        run = Run(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        run.execution_configuration = _pinned_v6_configuration(
            run.id, project.id, conversation.id, user.id
        )
        db.add(run)
        db.flush()
        lease_until = datetime.now(UTC) + timedelta(minutes=5)
        db.add(
            RunJob(
                run_id=run.id,
                fence=1,
                owner_id="allowance-worker-a",
                lease_until=lease_until,
            )
        )
        first_claim = Claim(run.id, 1, lease_until, "allowance-worker-a", user.id)
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=6,
        )
        db.add(task)
        db.flush()
        db.commit()
        init_barrier = threading.Barrier(2)

        def initialize_allowance(_):
            init_barrier.wait(timeout=5)
            with allowance_pg() as worker_db:
                allowance_row(worker_db, task.id)
                worker_db.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(initialize_allowance, range(2)))
        assert db.query(TaskAllowanceRecord).filter_by(task_id=task.id).count() == 1

        barrier = threading.Barrier(2)

        def reserve(key: str, amount: int):
            barrier.wait(timeout=5)
            with allowance_pg() as worker_db:
                try:
                    result = reserve_task_work(
                        worker_db,
                        claim=first_claim,
                        task_id=task.id,
                        reservation_key=key,
                        charge=WorkCharge(tool_calls=amount),
                    )
                    worker_db.commit()
                    return result
                except ValueError:
                    worker_db.rollback()
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(
                pool.map(
                    lambda item: reserve(*item),
                    (("run-a:step:forty", 40), ("run-a:step:thirty", 30)),
                )
            )
        accepted = [result for result in outcomes if result is not None]
        assert len(accepted) == 1
        winner = accepted[0]
        replay = reserve_task_work(
            db,
            claim=first_claim,
            task_id=task.id,
            reservation_key=winner.reservation_key,
            charge=WorkCharge(**winner.charges),
        )
        db.commit()
        assert replay.replayed
        assert db.query(TaskWorkReservation).filter_by(task_id=task.id).count() == 1
        allowance = db.get(TaskAllowanceRecord, task.id)
        used_tool_calls = json.loads(allowance.reserved_json)["tool_calls"]
        assert used_tool_calls in (30, 40)
        run.status = "completed"
        db.flush()
        next_run = Run(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        next_run.execution_configuration = _pinned_v6_configuration(
            next_run.id, project.id, conversation.id, user.id
        )
        db.add(next_run)
        db.flush()
        next_lease = datetime.now(UTC) + timedelta(minutes=5)
        db.add(
            RunJob(
                run_id=next_run.id,
                fence=1,
                owner_id="allowance-worker-b",
                lease_until=next_lease,
            )
        )
        db.add(TaskRunBinding(task_id=task.id, run_id=next_run.id))
        db.commit()
        second_claim = Claim(
            next_run.id, 1, next_lease, "allowance-worker-b", user.id
        )
        remaining = 64 - used_tool_calls
        reserve_task_work(
            db,
            claim=second_claim,
            task_id=task.id,
            reservation_key=winner.reservation_key,
            charge=WorkCharge(tool_calls=remaining),
        )
        with pytest.raises(ValueError, match="task_allowance_exhausted:tool_calls"):
            reserve_task_work(
                db,
                claim=second_claim,
                task_id=task.id,
                reservation_key="run-b:step:another-tool",
                charge=WorkCharge(tool_calls=1),
            )


def _create_task_claim(db, *, worker="allowance-worker"):
    suffix = uuid.uuid4().hex
    user = User(
        username=f"allowance_{suffix}",
        email=f"allowance_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"allowance {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="allowance lock test"
    )
    db.add(conversation)
    db.flush()
    run = Run(
        id=uuid.uuid4(),
        conversation_id=conversation.id,
        project_id=project.id,
        status="running",
        kind="chat",
        graph_version=6,
        fence=1,
    )
    run.execution_configuration = _pinned_v6_configuration(
        run.id, project.id, conversation.id, user.id
    )
    db.add(run)
    db.flush()
    lease_until = datetime.now(UTC) + timedelta(seconds=2)
    db.add(
        RunJob(
            run_id=run.id,
            fence=1,
            owner_id=worker,
            lease_until=lease_until,
        )
    )
    task = TaskRecord(
        run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=6,
    )
    db.add(task)
    db.flush()
    claim = Claim(run.id, 1, lease_until, worker, user.id)
    db.commit()
    return task, run, claim


def test_expired_lease_after_allowance_lock_wait_is_rejected(allowance_pg):
    sessions = allowance_pg
    engine = sessions.kw["bind"]
    with sessions() as setup_db:
        task, _, claim = _create_task_claim(setup_db)
        allowance_row(setup_db, task.id)
        setup_db.commit()

    blocker = sessions()
    blocker.query(TaskAllowanceRecord).filter_by(task_id=task.id).with_for_update().one()
    reached_allowance_lock = threading.Event()

    def observe_lock(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM task_allowances" in statement and "FOR UPDATE" in statement:
            reached_allowance_lock.set()

    event.listen(engine, "before_cursor_execute", observe_lock)

    def attempt():
        with sessions() as worker_db:
            try:
                reserve_task_work(
                    worker_db,
                    claim=claim,
                    task_id=task.id,
                    reservation_key="expiry-after-lock-wait",
                    charge=WorkCharge(tool_calls=1),
                )
                worker_db.commit()
                return "admitted"
            except HTTPException as error:
                worker_db.rollback()
                return error.detail["error"]["code"]
            except ValueError:
                worker_db.rollback()
                return None

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(attempt)
        try:
            assert reached_allowance_lock.wait(timeout=5)
            time.sleep(2.2)
        finally:
            blocker.rollback()
            blocker.close()
            event.remove(engine, "before_cursor_execute", observe_lock)
        outcome = pending.result(timeout=5)
    assert outcome == "lease_lost"


def test_active_clock_revalidates_lease_after_allowance_lock_wait(allowance_pg):
    sessions = allowance_pg
    engine = sessions.kw["bind"]
    with sessions() as setup_db:
        task, _, claim = _create_task_claim(setup_db)
        allowance_row(setup_db, task.id)
        setup_db.commit()

    blocker = sessions()
    blocker.query(TaskAllowanceRecord).filter_by(task_id=task.id).with_for_update().one()
    reached_allowance_lock = threading.Event()

    def observe_lock(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM task_allowances" in statement and "FOR UPDATE" in statement:
            reached_allowance_lock.set()

    event.listen(engine, "before_cursor_execute", observe_lock)

    def attempt():
        with sessions() as worker_db:
            try:
                open_active_interval(
                    worker_db,
                    claim=claim,
                    task_id=task.id,
                    now=datetime.now(UTC),
                )
                worker_db.commit()
                return "opened"
            except HTTPException as error:
                worker_db.rollback()
                return error.detail["error"]["code"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(attempt)
        try:
            assert reached_allowance_lock.wait(timeout=5)
            time.sleep(2.2)
        finally:
            blocker.rollback()
            blocker.close()
            event.remove(engine, "before_cursor_execute", observe_lock)
        assert pending.result(timeout=5) == "lease_lost"
    with sessions() as verify_db:
        row = verify_db.get(TaskAllowanceRecord, task.id)
        assert row.active_started_at is None
        assert row.active_deadline_at is None


def test_settlement_refused_by_lease_expiry_after_allowance_lock_wait_keeps_counters_intact(allowance_pg):
    # The sibling lease-expiry tests pinned the refusal itself; this one pins
    # the settlement half: a settle transaction that waits behind a held
    # allowance lock whose lease expires refuses honestly and leaves every
    # ledger counter exactly as it was, with the reservation still reserved
    # exactly once, so the repair attempt can settle later.
    sessions = allowance_pg
    engine = sessions.kw["bind"]
    with sessions() as setup_db:
        task, _, claim = _create_task_claim(
            setup_db, worker="settlement-lease-worker"
        )
        allowance_row(setup_db, task.id)
        charge_dispatch_reservation(
            setup_db,
            claim=claim,
            task_id=task.id,
            step_id="locked-step",
            attempt_ordinal=1,
            phase="model_turn",
            charge=WorkCharge(model_turns=1),
        )
        setup_db.commit()
        initial = setup_db.get(TaskAllowanceRecord, task.id)
        before = (
            initial.consumed_json,
            initial.reserved_json,
            initial.usage_json,
            initial.revision,
            initial.count,
        )

    blocker = sessions()
    blocker.query(TaskAllowanceRecord).filter_by(task_id=task.id).with_for_update().one()
    reached_allowance_lock = threading.Event()

    def observe_lock(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM task_allowances" in statement and "FOR UPDATE" in statement:
            reached_allowance_lock.set()

    event.listen(engine, "before_cursor_execute", observe_lock)

    def attempt():
        with sessions() as worker_db:
            try:
                settle_dispatch_reservations(
                    worker_db,
                    claim=claim,
                    task_id=task.id,
                    step_id="locked-step",
                    attempt_ordinal=1,
                )
                worker_db.commit()
                return "settled"
            except HTTPException as error:
                worker_db.rollback()
                return error.detail["error"]["code"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(attempt)
        try:
            assert reached_allowance_lock.wait(timeout=5)
            time.sleep(2.2)
        finally:
            blocker.rollback()
            blocker.close()
            event.remove(engine, "before_cursor_execute", observe_lock)
        outcome = pending.result(timeout=5)
    assert outcome == "lease_lost"

    with sessions() as verify_db:
        row = verify_db.get(TaskAllowanceRecord, task.id)
        assert (
            row.consumed_json,
            row.reserved_json,
            row.usage_json,
            row.revision,
            row.count,
        ) == before
        remaining = (
            verify_db.query(TaskWorkReservation)
            .filter_by(task_id=task.id)
            .all()
        )
        assert len(remaining) == 1, (
            "the refused settlement released nothing: the charge is still "
            "reserved exactly once for the repair attempt"
        )
        assert {
            dimension: amount
            for dimension, amount in json.loads(remaining[0].charge_json).items()
            if amount
        } == {"model_turns": 1}
    with sessions() as retry_db:
        try:
            settle_dispatch_reservations(
                retry_db,
                claim=claim,
                task_id=task.id,
                step_id="locked-step",
                attempt_ordinal=1,
            )
            retry_db.commit()
            second = "settled"
        except HTTPException as error:
            retry_db.rollback()
            second = error.detail["error"]["code"]
    assert second == "lease_lost", (
        "the expired lease refuses again, never half-settling: settlement "
        "authority is the live claim, not the ledger's mere existence"
    )
    with sessions() as after_retry:
        row = after_retry.get(TaskAllowanceRecord, task.id)
        assert (
            row.consumed_json,
            row.reserved_json,
            row.usage_json,
            row.revision,
            row.count,
        ) == before, (
            "repeated refusal keeps every counter exactly where it was, so "
            "the reserved charge stays settleable once the lease recovers"
        )


def test_preloaded_allowance_row_is_refreshed_after_other_session_commits(allowance_pg):
    with allowance_pg() as setup_db:
        task, _, claim = _create_task_claim(setup_db, worker="stale-row-worker")
        allowance_row(setup_db, task.id)
        setup_db.commit()

    stale_session = allowance_pg()
    stale_row = stale_session.get(TaskAllowanceRecord, task.id)
    assert json.loads(stale_row.reserved_json or "{}").get("tool_calls", 0) == 0
    with allowance_pg() as winning_session:
        reserve_task_work(
            winning_session,
            claim=claim,
            task_id=task.id,
            reservation_key="winning-reservation",
            charge=WorkCharge(tool_calls=64),
        )
        winning_session.commit()
    try:
        with pytest.raises(ValueError, match="task_allowance_exhausted:tool_calls"):
            reserve_task_work(
                stale_session,
                claim=claim,
                task_id=task.id,
                reservation_key="stale-second-reservation",
                charge=WorkCharge(tool_calls=1),
            )
    finally:
        stale_session.rollback()
        stale_session.close()


def test_persisted_allowance_count_cannot_grant_continuations(allowance_pg):
    with allowance_pg() as db:
        task, _, claim = _create_task_claim(db, worker="no-grant-worker")
        row = allowance_row(db, task.id)
        row.count = 2
        db.commit()
        with pytest.raises(ValueError, match="continuation grant authority"):
            reserve_task_work(
                db,
                claim=claim,
                task_id=task.id,
                reservation_key="unapproved-continuation",
                charge=WorkCharge(tool_calls=65),
            )


def test_episode_limit_is_enforced_separately_from_task_limit(allowance_pg):
    with allowance_pg() as db:
        task, run, claim = _create_task_claim(db, worker="episode-limit-worker")
        run.execution_configuration = _pinned_v6_configuration(
            run.id,
            run.project_id,
            run.conversation_id,
            claim.user_id,
            episode_tool_calls=2,
        )
        allowance_row(db, task.id)
        db.commit()
        reserve_task_work(
            db,
            claim=claim,
            task_id=task.id,
            reservation_key="episode-first",
            charge=WorkCharge(tool_calls=2),
        )
        db.commit()
        with pytest.raises(ValueError, match="episode_allowance_exhausted:tool_calls"):
            reserve_task_work(
                db,
                claim=claim,
                task_id=task.id,
                reservation_key="episode-over",
                charge=WorkCharge(tool_calls=1),
            )


@pytest.mark.parametrize("transition", ["cancel", "takeover"])
def test_waiting_stale_claim_cannot_reserve_after_cancel_or_takeover(
    allowance_pg, transition
):
    sessions = allowance_pg
    engine = sessions.kw["bind"]
    with sessions() as setup_db:
        task, run, claim = _create_task_claim(setup_db)
        allowance_row(setup_db, task.id)
        setup_db.commit()

    blocker = sessions()
    locked_run = blocker.query(Run).filter_by(id=run.id).with_for_update().one()
    reached_run_lock = threading.Event()

    def observe_run_lock(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM runs" in statement and "FOR UPDATE" in statement:
            reached_run_lock.set()

    event.listen(engine, "before_cursor_execute", observe_run_lock)

    def attempt():
        with sessions() as worker_db:
            # Preload both ORM identities to expose stale identity-map admission.
            worker_db.get(Run, run.id)
            worker_db.query(RunJob).filter_by(run_id=run.id).one()
            try:
                reserve_task_work(
                    worker_db,
                    claim=claim,
                    task_id=task.id,
                    reservation_key=f"stale-{transition}",
                    charge=WorkCharge(tool_calls=1),
                )
                worker_db.commit()
                return "admitted"
            except HTTPException as error:
                worker_db.rollback()
                return error.detail["error"]["code"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(attempt)
        try:
            assert reached_run_lock.wait(timeout=5)
            if transition == "cancel":
                locked_run.status = "cancelled"
            else:
                locked_run.fence = 2
                job = blocker.query(RunJob).filter_by(run_id=run.id).one()
                job.fence = 2
                job.owner_id = "replacement-worker"
                job.lease_until = datetime.now(UTC) + timedelta(minutes=2)
            blocker.commit()
        finally:
            blocker.rollback()
            blocker.close()
            event.remove(engine, "before_cursor_execute", observe_run_lock)
        assert pending.result(timeout=5) == "lease_lost"


def test_active_interval_persisted_wait_and_close_are_monotonic(allowance_pg):
    with allowance_pg() as db:
        task, _, claim = _create_task_claim(db, worker="active-clock-worker")
        deadline = open_active_interval(
            db, claim=claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        first = db.get(TaskAllowanceRecord, task.id)
        first_deadline = first.active_deadline_at
        assert deadline == first_deadline

        time.sleep(0.025)
        close_active_interval(
            db, claim=claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        closed = db.get(TaskAllowanceRecord, task.id)
        charged = closed.active_ms
        assert charged > 0
        assert json.loads(closed.consumed_json)["active_ms"] >= charged
        assert closed.active_started_at is None

        time.sleep(0.025)
        resumed_deadline = open_active_interval(
            db,
            claim=claim,
            task_id=task.id,
            now=datetime.now(UTC) + timedelta(hours=23),
        )
        db.commit()
        resumed = db.get(TaskAllowanceRecord, task.id)
        assert resumed.active_ms == charged
        assert resumed_deadline > datetime.now(UTC) + timedelta(hours=23)


def test_active_clock_preserves_higher_consumed_highwater(allowance_pg):
    with allowance_pg() as db:
        task, _, claim = _create_task_claim(db, worker="active-highwater-worker")
        row = allowance_row(db, task.id)
        row.active_ms = 5
        row.consumed_json = json.dumps({"active_ms": 123})
        db.commit()
        open_active_interval(
            db, claim=claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        assert db.get(TaskAllowanceRecord, task.id).active_ms == 123
        time.sleep(0.005)
        close_active_interval(
            db, claim=claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        row = db.get(TaskAllowanceRecord, task.id)
        assert row.active_ms >= 123
        assert json.loads(row.consumed_json)["active_ms"] >= 123


def _pinned_v6_lane_with_episode_deadline(db, run, claim, *, active_deadline_at):
    """Pin the run's v6 configuration with an explicit episode active deadline.

    ``v6_clock._open_active_interval`` caps a fresh interval deadline at the
    pinned ``ExecutionConfigV6.episode_limits.active_deadline_at``. Without a
    cap, a fresh interval already carries the whole task-level active budget
    (base ``active_ms`` = 24h), so recovery of such an abandoned interval would
    legitimately refuse with ``task_allowance_exhausted:active_ms``. The near
    deadline here is what makes the abandoned interval bounded — the real
    takeover shape — leaving task-level budget for the replacement fence.
    """
    run.execution_configuration = _pinned_v6_configuration(
        run.id,
        run.project_id,
        run.conversation_id,
        claim.user_id,
        active_deadline_at=active_deadline_at,
    )
    db.commit()


def test_new_fence_recovers_abandoned_interval_once(allowance_pg):
    with allowance_pg() as db:
        task, run, old_claim = _create_task_claim(
            db, worker="abandoned-clock-worker"
        )
        episode_deadline = db.execute(
            text("SELECT clock_timestamp() + interval '1500 milliseconds'")
        ).scalar_one()
        _pinned_v6_lane_with_episode_deadline(
            db, run, old_claim, active_deadline_at=episode_deadline
        )
        open_active_interval(
            db, claim=old_claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        old_row = db.get(TaskAllowanceRecord, task.id)
        old_started = old_row.active_started_at
        old_deadline = old_row.active_deadline_at
        # The pinned episode deadline caps the fresh interval: that cap is the
        # only durable bound recovery can settle the abandoned interval against.
        assert old_deadline == episode_deadline
        run.fence = 2
        job = db.query(RunJob).filter_by(run_id=run.id).one()
        job.fence = 2
        job.owner_id = "replacement-clock-worker"
        job.lease_until = datetime.now(UTC) + timedelta(minutes=2)
        db.commit()
        new_claim = Claim(
            run.id,
            2,
            job.lease_until,
            "replacement-clock-worker",
            old_claim.user_id,
        )
        new_deadline = open_active_interval(
            db, claim=new_claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        recovered = db.get(TaskAllowanceRecord, task.id)
        # Recovery settles the abandoned interval conservatively ONCE up to its
        # stored (capped) deadline — ``v6_clock._settle_interval`` with
        # ``conservative=True`` charges exactly ``elapsed_active_ms(started,
        # stored_deadline)`` and clears the interval, so no later takeover can
        # charge this interval a second time.
        abandoned = old_deadline - old_started
        settled_ms = (
            abandoned.days * 86_400_000
            + abandoned.seconds * 1000
            + (abandoned.microseconds + 999) // 1000
        )
        assert recovered.active_ms >= int(
            (old_deadline - old_started).total_seconds() * 1000
        )
        assert recovered.active_ms == settled_ms
        assert recovered.active_run_id == run.id
        assert recovered.active_fence == 2
        assert new_deadline == episode_deadline
        recovered_total = recovered.active_ms
        # The same run/fence owns the open interval now, so a second open is
        # the idempotent replay branch — no new settle, no re-charge.
        replay_deadline = open_active_interval(
            db, claim=new_claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        assert db.get(TaskAllowanceRecord, task.id).active_ms == recovered_total
        assert replay_deadline == new_deadline == episode_deadline
        assert new_deadline <= datetime.now(UTC) + timedelta(seconds=2)


def test_second_live_run_cannot_steal_task_active_interval(allowance_pg):
    sessions = allowance_pg
    with allowance_pg() as db:
        task, _, first_claim = _create_task_claim(
            db, worker="first-live-clock-worker"
        )
        original_run = db.get(Run, first_claim.run_id)
        original_conversation = db.get(Conversation, original_run.conversation_id)
        project = db.get(Project, original_run.project_id)
        second_conversation = Conversation(
            user_id=original_conversation.user_id,
            project_id=project.id,
            title="parallel task allowance episode",
        )
        db.add(second_conversation)
        db.flush()
        second_run = Run(
            id=uuid.uuid4(),
            conversation_id=second_conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        second_run.execution_configuration = _pinned_v6_configuration(
            second_run.id,
            project.id,
            second_conversation.id,
            original_conversation.user_id,
        )
        db.add(second_run)
        db.flush()
        second_lease = datetime.now(UTC) + timedelta(minutes=2)
        db.add(
            RunJob(
                run_id=second_run.id,
                fence=1,
                owner_id="second-live-clock-worker",
                lease_until=second_lease,
            )
        )
        db.add(TaskRunBinding(task_id=task.id, run_id=second_run.id))
        db.commit()
        second_claim = Claim(
            second_run.id,
            1,
            second_lease,
            "second-live-clock-worker",
            original_conversation.user_id,
        )

    barrier = threading.Barrier(2)

    def open_for(claim):
        barrier.wait(timeout=5)
        with sessions() as worker_db:
            try:
                open_active_interval(
                    worker_db,
                    claim=claim,
                    task_id=task.id,
                    now=datetime.now(UTC),
                )
                worker_db.commit()
                return ("opened", claim.run_id)
            except ValueError as error:
                worker_db.rollback()
                return (str(error), claim.run_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(open_for, (first_claim, second_claim)))
    opened = [run_id for result, run_id in outcomes if result == "opened"]
    rejected = [result for result, _ in outcomes if result != "opened"]
    assert len(opened) == 1
    assert rejected == ["another live run owns the active interval"]
    with sessions() as verify_db:
        row = verify_db.get(TaskAllowanceRecord, task.id)
        assert row.active_run_id == opened[0]
        assert row.active_fence == 1
        assert row.active_started_at is not None
        assert row.active_deadline_at is not None


def test_backward_database_clock_does_not_clear_persisted_interval(
    allowance_pg, monkeypatch
):
    import src.openship.runs.tasks.v6_clock as clock

    with allowance_pg() as db:
        task, _, claim = _create_task_claim(db, worker="backward-clock-worker")
        open_active_interval(
            db, claim=claim, task_id=task.id, now=datetime.now(UTC)
        )
        db.commit()
        row = db.get(TaskAllowanceRecord, task.id)
        started = row.active_started_at
        monkeypatch.setattr(
            clock,
            "_database_now",
            lambda _db, _fallback: started - timedelta(microseconds=1),
        )
        with pytest.raises(ValueError, match="before interval start"):
            close_active_interval(
                db, claim=claim, task_id=task.id, now=datetime.now(UTC)
            )
        db.rollback()
        row = db.get(TaskAllowanceRecord, task.id)
        assert row.active_started_at == started
        assert row.active_ms == 0


@pytest.mark.parametrize("allowance_exists", [False, True])
def test_expired_episode_deadline_catch_and_commit_does_not_mutate_allowance(
    allowance_pg, allowance_exists
):
    with allowance_pg() as db:
        task, run, claim = _create_task_claim(
            db, worker="expired-episode-clock-worker"
        )
        if allowance_exists:
            allowance_row(db, task.id)
            db.commit()
            before = db.get(TaskAllowanceRecord, task.id)
            before_state = (
                before.base_json,
                before.consumed_json,
                before.reserved_json,
                before.usage_json,
                before.active_ms,
                before.active_started_at,
                before.active_deadline_at,
                before.active_run_id,
                before.active_fence,
            )
        else:
            before_state = None
        expired_at = db.execute(
            text("SELECT clock_timestamp() - interval '1 second'")
        ).scalar_one()
        run.execution_configuration = _pinned_v6_configuration(
            run.id,
            run.project_id,
            run.conversation_id,
            claim.user_id,
            active_deadline_at=expired_at,
        )
        db.commit()
        try:
            open_active_interval(
                db,
                claim=claim,
                task_id=task.id,
                now=datetime.now(UTC),
            )
        except ValueError as error:
            assert str(error) == "episode active deadline has expired"
        else:
            pytest.fail("expired episode deadline was accepted")
        # A caller may catch the refusal and commit unrelated outer work.
        db.commit()
        row = db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one_or_none()
        if not allowance_exists:
            assert row is None
        else:
            assert row is not None
            assert (
                row.base_json,
                row.consumed_json,
                row.reserved_json,
                row.usage_json,
                row.active_ms,
                row.active_started_at,
                row.active_deadline_at,
                row.active_run_id,
                row.active_fence,
            ) == before_state
