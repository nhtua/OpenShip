"""Disposable PostgreSQL migration and cross-run allowance proof."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.tasks.allowances import (
    TaskAllowanceRecord,
    TaskWorkReservation,
    WorkCharge,
    allowance_row,
    reserve_task_work,
)
from src.openship.runs.tasks.models import TaskRecord, TaskRunBinding
from src.openship.workspace.models import Project
from tests.integration.postgres import bounded_postgres_url

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def allowance_pg(tmp_path_factory):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL allowance evidence")
    bounded = bounded_postgres_url(service_url)
    parsed = make_url(bounded)
    database = "task_allowances_v6_lane"
    lane_url = parsed.set(database=database).render_as_string(hide_password=False)
    admin = create_engine(service_url).execution_options(isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{database}"'))
            connection.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        admin.dispose()
    api_root = Path(__file__).parents[2]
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
    engine = create_engine(lane_url)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()
        admin = create_engine(service_url).execution_options(
            isolation_level="AUTOCOMMIT"
        )
        try:
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{database}"'))
        finally:
            admin.dispose()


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
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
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
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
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
            reservation_key="run-b:remaining",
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
