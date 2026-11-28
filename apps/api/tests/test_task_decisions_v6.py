"""Bound v6 continuation decision requests (Task 15B legs; grows through 15C-15D).

While one v6 request is open for a task, allocating another - any kind -
returns that same open request, never a second row. The request digest
covers the task's pinned ledger (session/epoch, origin, revision, evidence,
usage/reservations, limiting dimensions, the exact proposed grants, hard
caps, expiry), so a changed ledger moves it. Allocation consumes nothing:
no grant row and no allowance revision bump.

The Task 15C legs consume a bound request atomically: grants are minted
server-side from the task's pinned base (linear growth, no client numeric),
the allowance revision bumps while ``usage``/``consumed`` never move, the
repair grant unlocks its own cycle once through ``validate_attempt_cycle``
plus the durable grant ledger, replays return the one committed result, and
expired/capped/stale bindings and foreign scopes refuse with the ledger
untouched.

The Task 15D legs authorize the successor intent: a grant-bearing action
creates exactly one resuming run and one outbox command intent in the same
transaction (replays create neither), the uncertainty guard refuses an
unsettled lane before any grant, moved-ledger refusals dispatch nothing, and
the v6 route maps refusal codes onto HTTP while the legacy v5 route stays
schema-1 byte-for-byte.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime

import pytest

from src.openship.auth.models import User
from src.openship.capabilities.contracts import SHA256_PATTERN, canonical_digest
from src.openship.chat.models import Conversation
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Outbox, Run
from src.openship.runs.sessions.eligibility import STATE_VERSION
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.allowances import (
    DIMENSIONS,
    HARD_CAP_CARRIER_KEY,
    TaskAllowanceRecord,
    WorkCharge,
    allowance_snapshot,
    evaluate_allowance,
)
from src.openship.runs.tasks.contracts import TaskContext
from src.openship.runs.tasks.decisions import park_task_wait
from src.openship.runs.tasks.models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskPlanRecord,
    TaskRecord,
)
from src.openship.runs.tasks.state import save_plan
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
    TaskDecisionCommandV2,
    TaskDecisionRequestV2,
    TaskPlanV2,
    TaskStepV2,
    canonical_plan_bytes,
)
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    _request_view,
    apply_task_decision_v2,
    consume_repair_cycle_grant,
    prepare_continuation_request,
)
from src.openship.runs.tasks.v6_state import (
    TaskCycleError,
    create_initial_repair_cycle,
    validate_attempt_cycle,
)
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal
from tests.test_task_state import _identity, _plan

BASE_ALLOWANCE = {
    "steps": 32,
    "tool_calls": 64,
    "model_turns": 128,
    "generation_attempts": 256,
    "output_tokens": 48_000,
    "active_ms": 24 * 60 * 60 * 1000,
}


def _seed_v6_lane(
    db,
    *,
    base_allowance: dict[str, int] | None = None,
    consumed: dict[str, int] | None = None,
    max_output_tokens: int = 48_000,
    with_plan: bool = True,
) -> TaskRecord:
    """One seeded v6 identity chain plus its pinned allowance ledger row.

    ``with_plan`` lands a validated canonical plan row through the frozen
    contract (D10): the durable decision surface reads the task's plan as a
    ledger fact - a confirmation and every grant need one - and a lane that
    has none is the pre-plan shell the refusal legs below exercise.
    """
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"decision_{suffix}",
        email=f"decision_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"decision {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="decision"
    )
    db.add(conversation)
    db.flush()
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="completed",
        kind="chat",
        graph_version=6,
    )
    db.add(run)
    db.flush()
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=STATE_VERSION,
        owner_run_id=run.id,
        owner_fence=1,
        status="active",
    )
    db.add(session)
    db.flush()
    run.session_id = session.id
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    run.execution_configuration = ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=session.id,
        session_epoch=1,
        input_frontier=0,
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent="Keep the task moving between conversations.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=32,
            max_tool_calls=64,
            max_model_turns=128,
            max_generation_attempts=256,
            max_output_tokens=max_output_tokens,
        ),
    ).model_dump_json()
    task = TaskRecord(
        run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=6,
    )
    db.add(task)
    db.flush()
    db.add(
        TaskAllowanceRecord(
            task_id=task.id,
            base_json=json.dumps(
                {**BASE_ALLOWANCE, **(base_allowance or {})}, sort_keys=True
            ),
            consumed_json=json.dumps(consumed or {}, sort_keys=True),
        )
    )
    if with_plan:
        plan = TaskPlanV2(
            task_id=task.id,
            revision=int(task.current_revision),
            goal="Keep the task moving between conversations.",
            summary="One result-only step keeps the lane honest.",
            steps=(TaskStepV2(id="inspect", title="Inspect the supplied source"),),
        )
        # The v6 row identity is the maintained writer's: the canonical bytes
        # and the sha of exactly those bytes, so ``_load_plan`` and
        # ``read_canonical_plan`` read the row as a real canonical plan.
        stored = canonical_plan_bytes(plan).decode("utf-8")
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=run.id,
                revision=int(task.current_revision),
                digest=canonical_digest(json.loads(stored)),
                plan_json=stored,
                status="validated",
            )
        )
    db.commit()
    return task


def test_prepare_continuation_request_allocates_one_open_request_per_task():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        first = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        again = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        other = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="repair_cycle",
            now=now,
        )
        assert again.request_id == first.request_id
        assert other.request_id == first.request_id
        assert other.kind == first.kind
        open_rows = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(
                TaskDecisionRecord.state == "open",
                TaskDecisionRecord.schema_version == 2,
            )
            .all()
        )
        assert len(open_rows) == 1
        assert open_rows[0].request_id == first.request_id
        assert open_rows[0].kind == "execution_continuation"
        assert open_rows[0].schema_version == 2
        # Allocation consumes no generation: no grant row, no allowance bump.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 1 and allowance.count == 1


def test_request_digest_covers_grants_and_hard_caps():
    digests = []
    for consumed, base_change, max_output_tokens in (
        (None, None, 48_000),  # baseline
        ({"model_turns": 17}, None, 48_000),  # usage moved
        (None, {"model_turns": 96}, 48_000),  # pinned base -> grants moved
        (None, None, 24_000),  # pinned ceiling moved
    ):
        with TestSessionLocal() as db:
            task = _seed_v6_lane(
                db,
                base_allowance=base_change,
                consumed=consumed,
                max_output_tokens=max_output_tokens,
            )
            request = prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind="execution_continuation",
                now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
            )
            assert re.fullmatch(SHA256_PATTERN, request.expected_digest)
            carried = json.loads(
                db.query(TaskDecisionRecord.request_json)
                .filter_by(task_id=task.id, state="open")
                .one()[0]
            )
            assert carried["hard_caps"] == {"output_tokens": 4000}
            pinned = {**BASE_ALLOWANCE, **(base_change or {})}
            increments = {
                dimension: pinned[dimension] for dimension in DIMENSIONS
            }
            assert carried["proposed_grants"] == {"execution_continuation": increments}
            digests.append(request.expected_digest)
    assert len(set(digests)) == 4


def _command(
    db,
    task: TaskRecord,
    *,
    request_id: uuid.UUID,
    expected_digest: str,
    action: str,
    allowance_revision: int = 1,
    answer: str | None = None,
    client_request_id: uuid.UUID | None = None,
    epoch: int = 1,
    originating_run_id: uuid.UUID | None = None,
) -> TaskDecisionCommandV2:
    """One v6 command bound to the seeded lane's persisted identity."""
    origin = db.get(Run, task.run_id)
    return TaskDecisionCommandV2(
        schema_version=2,
        client_request_id=client_request_id or uuid.uuid4(),
        request_id=request_id,
        session_id=origin.session_id,
        epoch=epoch,
        task_id=task.id,
        originating_run_id=originating_run_id or task.run_id,
        plan_revision=int(task.current_revision),
        expected_digest=expected_digest,
        allowance_revision=allowance_revision,
        action=action,
        answer=answer,
    )


def _displayed_command(db, task, request, action, **overrides) -> TaskDecisionCommandV2:
    """One command that restates an already-allocated request exactly."""
    return _command(
        db,
        task,
        request_id=request.request_id,
        expected_digest=request.expected_digest,
        action=action,
        **overrides,
    )


def test_continue_limits_grow_linearly():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        first = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        # The second continuation arrives with no request displayed: apply
        # allocates it through the maintained door, so the digest cannot drift.
        second = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_command(
                db,
                task,
                request_id=uuid.uuid4(),
                expected_digest="0" * 64,
                action="continue_execution",
                allowance_revision=2,
            ),
            now=now,
        )
        db.commit()
        grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert len(grants) == 2
        pinned = dict(BASE_ALLOWANCE)
        effective = dict(pinned)
        observed = {dimension: [pinned[dimension]] for dimension in DIMENSIONS}
        for grant in sorted(grants, key=lambda row: row.allowance_revision):
            increments = json.loads(grant.increments_json)
            assert increments == pinned
            for dimension, increment in increments.items():
                effective[dimension] += increment
                observed[dimension].append(effective[dimension])
        for dimension in DIMENSIONS:
            assert observed[dimension] == [
                pinned[dimension],
                pinned[dimension] * 2,
                pinned[dimension] * 3,
            ]
        assert first.grant_id != second.grant_id
        assert (first.allowance_revision, second.allowance_revision) == (2, 3)
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 3
        # Grants raise the pinned ceiling; they never move the accounting.
        assert allowance.count == 1
        assert json.loads(allowance.consumed_json) == {}
        assert json.loads(allowance.usage_json) == {}
        assert json.loads(allowance.reserved_json) == {}


def test_general_continue_does_not_grant_repairs():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        assert [
            row.kind for row in db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        ] == ["execution_continuation"]
        assert (
            db.query(TaskGrantRecord).filter_by(task_id=task.id, kind="repair_cycle").count()
            == 0
        )
        # An exhausted cycle stays exhausted: with no repair grant the cycle
        # authority still refuses a non-initial cycle that names no grant.
        with pytest.raises(TaskCycleError) as exhausted:
            validate_attempt_cycle(
                attempt_ordinal=4, cycle_ordinal=2, total_attempts=3, grant_id=None
            )
        assert exhausted.value.code == "cycle_grant_unavailable"
        with pytest.raises(TaskDecisionError) as ledger:
            consume_repair_cycle_grant(
                db, task_id=task.id, cycle_ordinal=2, grant_id=None, now=now
            )
        assert ledger.value.code == "cycle_grant_unavailable"


def test_combined_request_displays_and_grants_both():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        cycle = create_initial_repair_cycle(db, task=task)
        db.commit()
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="combined_continuation",
            now=now,
        )
        db.commit()
        result = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, request, "continue_and_repair", allowance_revision=1
            ),
            now=now,
        )
        db.commit()
        grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert len(grants) == 2
        by_kind = {row.kind: row for row in grants}
        assert set(by_kind) == {"execution_continuation", "repair_cycle"}
        assert by_kind["execution_continuation"].cycle_ordinal is None
        assert by_kind["repair_cycle"].cycle_ordinal == cycle.ordinal + 1
        # D10: the repair grant names the cycle it unlocks - it carries no
        # execution increment, so a combined decision grows the execution
        # ceiling exactly once, never twice.
        assert json.loads(by_kind["repair_cycle"].increments_json) == {}
        assert json.loads(by_kind["execution_continuation"].increments_json) == {
            dimension: BASE_ALLOWANCE[dimension] for dimension in DIMENSIONS
        }
        assert (
            db.query(TaskGrantRecord)
            .filter_by(task_id=task.id, kind="execution_continuation")
            .count()
            == 1
        )
        assert {row.decision_id for row in grants} == {by_kind["repair_cycle"].decision_id}
        assert all(row.state == "open" for row in grants)
        # P2 note: the result names the continuation grant; the repair grant is
        # read from the grant ledger through the task.
        assert result.grant_id == by_kind["execution_continuation"].id
        # 15D's authorized successor: the combined decision records the run
        # its grants authorize.
        assert result.resuming_run_id is not None
        assert result.allowance_revision == 3
        assert db.get(TaskGrantRecord, by_kind["repair_cycle"].id).cycle_ordinal == 2


def test_guidance_alone_creates_no_run_or_grant():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        status_before = task.status
        result = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db,
                task,
                request,
                "provide_guidance",
                answer="warm the oven first",
            ),
            now=now,
        )
        db.commit()
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert result.grant_id is None
        assert result.resuming_run_id is None
        assert result.allowance_revision == 1
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count() == 1
        )
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 0
        )
        decision = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, request_id=request.request_id)
            .one()
        )
        # The durable CHECK has no ``consumed`` name, so consumption records the
        # legacy ``confirmed`` state and the contract projects it as consumed.
        assert decision.state == "confirmed"
        assert decision.actor_id == task.initiator_id
        commands = db.query(TaskDecisionCommandRecord).filter_by(task_id=task.id).all()
        assert len(commands) == 1
        assert commands[0].action == "provide_guidance"
        assert commands[0].answer == "warm the oven first"
        assert task.status == status_before


def test_replay_consumed_and_expired_request_refuses_new_command():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        opened = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=opened,
        )
        db.commit()
        command = _displayed_command(db, task, request, "continue_execution")
        first = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=command,
            now=opened,
        )
        db.commit()
        # Same client id: the one committed grant comes back, the request is
        # not consumed twice and nothing grants again.
        same_client = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=command,
            now=opened,
        )
        assert same_client.grant_id == first.grant_id
        assert same_client.allowance_revision == first.allowance_revision
        # A different client id replaying the same consumed request and command
        # payload is the same committed command, even after the ledger moved.
        replayed = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db,
                task,
                request,
                "continue_execution",
                client_request_id=uuid.uuid4(),
            ),
            now=opened,
        )
        assert replayed.grant_id == first.grant_id
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        assert db.get(TaskAllowanceRecord, task.id).revision == 2
        # Review Focus 2: consumed-and-expired, replayed by a NEW command, so
        # the 410 refusals come before the id-conflict refusal.
        later = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
        with pytest.raises(TaskDecisionError) as expired:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db,
                    task,
                    request,
                    "authorize_repair_cycle",
                    allowance_revision=2,
                ),
                now=later,
            )
        assert expired.value.code == "request_expired"
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        assert db.get(TaskAllowanceRecord, task.id).revision == 2
        # The committed command is still replayable after expiry and cannot
        # grant again.
        after_expiry = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db,
                task,
                request,
                "continue_execution",
                client_request_id=uuid.uuid4(),
            ),
            now=later,
        )
        assert after_expiry.grant_id == first.grant_id
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1


def test_hard_cap_measures_the_effective_allowance():
    """D10: the grant check reads the DURABLE operator cap, never the base.

    The caps are pinned inside the ledger's own base column (the versioned
    ``HARD_CAP_CARRIER_KEY``), so nothing about the request or the snapshot is
    monkeypatched: a lane whose operator pins a ceiling refuses once a grant
    would pass it, and the pinned base itself is never such a ceiling.
    """
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    def effective(lane, task_id):
        """The task's effective allowance: pinned base plus the execution grants."""
        totals = dict(BASE_ALLOWANCE)
        for row in (
            lane.query(TaskGrantRecord)
            .filter_by(task_id=task_id, kind="execution_continuation")
            .all()
        ):
            for dimension, amount in json.loads(row.increments_json).items():
                totals[dimension] += amount
        return totals

    with TestSessionLocal() as db:
        # LEG 1 - the operator pins a ceiling on a granted dimension: the
        # effective allowance is the pinned base and this grant's pinned
        # increment would pass it. Grants disable, they never reset: no grant
        # row, no revision bump, no accounting moves.
        task = _seed_v6_lane(
            db, base_allowance={HARD_CAP_CARRIER_KEY: {"model_turns": 192}}
        )
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as capped:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(db, task, request, "continue_execution"),
                now=now,
            )
        assert capped.value.code == "grant_hard_cap"
        assert "model_turns" in str(capped.value)
        assert (
            db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        )
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 1
        assert allowance.count == 1
        assert json.loads(allowance.consumed_json) == {}
        assert json.loads(allowance.usage_json) == {}
        assert json.loads(allowance.reserved_json) == {}
        # A refusal consumes nothing: the request stays open and displayable.
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 1
        )
    with TestSessionLocal() as db:
        # LEG 2 - the cap sits exactly ON one grant's effective allowance, so
        # the first grant lands and the SECOND refuses. Every dimension stays
        # uncapped except ``model_turns``, so growth assertions stay true where
        # no cap binds.
        task = _seed_v6_lane(
            db, base_allowance={HARD_CAP_CARRIER_KEY: {"model_turns": 256}}
        )
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        first = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        assert first.grant_id is not None
        grant_row = db.query(TaskGrantRecord).filter_by(task_id=task.id).one()
        assert json.loads(grant_row.increments_json) == {
            dimension: BASE_ALLOWANCE[dimension] for dimension in DIMENSIONS
        }
        assert grant_row.allowance_revision == 2
        assert grant_row.state == "open"
        assert first.allowance_revision == 2
        # One grant landed, so the effective allowance is base + one increment:
        # model_turns reached its cap exactly, generation_attempts 512 uncapped.
        assert effective(db, task.id) == {
            dimension: BASE_ALLOWANCE[dimension] * 2 for dimension in DIMENSIONS
        }
        again = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as capped:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db, task, again, "continue_execution", allowance_revision=2
                ),
                now=now,
            )
        assert capped.value.code == "grant_hard_cap"
        assert "model_turns" in str(capped.value)
        assert (
            db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        )
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 2
        assert allowance.count == 1
        assert json.loads(allowance.consumed_json) == {}
        assert json.loads(allowance.usage_json) == {}
        # The cap DISABLED the second grant; it did not reset or refund
        # anything, so the effective allowance still stands at base + one
        # increment on every dimension (spec P6 and §5 growth).
        assert effective(db, task.id) == {
            dimension: BASE_ALLOWANCE[dimension] * 2 for dimension in DIMENSIONS
        }


def test_charge_ceiling_grows_linearly_with_execution_grants():
    """D10: the CHARGE path grows with the grants, not with a client counter.

    Two approved continuations buy two base units on every renewable
    dimension, so a task that keeps its allowance alive can charge a third
    base unit's work: the pinned base is not a hard cap and the approved
    ``count`` never moves off one, so the anti-tamper guard stays honest.
    """
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_command(
                db,
                task,
                request_id=uuid.uuid4(),
                expected_digest="0" * 64,
                action="continue_execution",
                allowance_revision=2,
            ),
            now=now,
        )
        db.commit()
        snapshot = allowance_snapshot(
            db, task_id=task.id, run=db.get(Run, task.run_id)
        )
        assert snapshot.count == 1, "grants never move the approved count"
        assert snapshot.granted == {
            dimension: BASE_ALLOWANCE[dimension] * 2 for dimension in DIMENSIONS
        }
        # The effective ceiling is three base units, so the third unit's work
        # is admitted and one unit beyond it is refused by the task ledger.
        assert evaluate_allowance(
            snapshot,
            WorkCharge(active_ms=BASE_ALLOWANCE["active_ms"] * 3 - 1),
        ).allowed
        assert evaluate_allowance(
            snapshot,
            WorkCharge(active_ms=BASE_ALLOWANCE["active_ms"] * 3 + 1),
        ).blocker == "task"
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.count == 1
        assert json.loads(allowance.consumed_json) == {}
        assert json.loads(allowance.usage_json) == {}


def test_repair_grant_grants_no_execution_allowance():
    """D10: a repair grant names a cycle, it never buys execution allowance."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        cycle = create_initial_repair_cycle(db, task=task)
        db.commit()
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="combined_continuation",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, request, "continue_and_repair", allowance_revision=1
            ),
            now=now,
        )
        db.commit()
        by_kind = {
            row.kind: row
            for row in db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        }
        assert set(by_kind) == {"execution_continuation", "repair_cycle"}
        assert json.loads(by_kind["repair_cycle"].increments_json) == {}
        assert by_kind["repair_cycle"].cycle_ordinal == cycle.ordinal + 1
        snapshot = allowance_snapshot(
            db, task_id=task.id, run=db.get(Run, task.run_id)
        )
        assert snapshot.granted == {
            dimension: BASE_ALLOWANCE[dimension] for dimension in DIMENSIONS
        }
        assert evaluate_allowance(
            snapshot,
            WorkCharge(active_ms=BASE_ALLOWANCE["active_ms"] * 2 - 1),
        ).allowed
        assert evaluate_allowance(
            snapshot,
            WorkCharge(active_ms=BASE_ALLOWANCE["active_ms"] * 2 + 1),
        ).blocker == "task"


def test_request_contract_names_every_wait_kind():
    """D10: one request contract carries all seven waits, plus safe summaries."""
    from pydantic import ValidationError

    for kind in (
        "plan_confirmation",
        "clarification",
        "configuration",
        "recovery",
        "execution_continuation",
        "repair_cycle",
        "combined_continuation",
    ):
        request = TaskDecisionRequestV2(
            schema_version=2,
            request_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            origin_run_id=uuid.uuid4(),
            kind=kind,
            state="open",
            plan_revision=1,
            expected_digest="0" * 64,
            expires_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
            prompt="Which chart should the analysis produce?",
            diagnosis="The published report carries no averages section.",
        )
        assert request.kind == kind
        assert request.prompt == "Which chart should the analysis produce?"
        assert request.diagnosis == (
            "The published report carries no averages section."
        )
    with pytest.raises(ValidationError, match="kind"):
        TaskDecisionRequestV2(
            schema_version=2,
            request_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            origin_run_id=uuid.uuid4(),
            kind="not_a_wait",
            state="open",
            plan_revision=1,
            expected_digest="0" * 64,
            expires_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        )


def test_command_binding_epoch_and_origin_must_match():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        foreign = Run(
            conversation_id=task.conversation_id,
            project_id=task.project_id,
            status="completed",
            kind="chat",
            graph_version=6,
        )
        db.add(foreign)
        db.flush()
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as stale_epoch:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db, task, request, "continue_execution", epoch=2
                ),
                now=now,
            )
        assert stale_epoch.value.code == "command_binding_mismatch"
        with pytest.raises(TaskDecisionError) as foreign_origin:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db,
                    task,
                    request,
                    "continue_execution",
                    originating_run_id=foreign.id,
                ),
                now=now,
            )
        assert foreign_origin.value.code == "scope_mismatch"
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.get(TaskAllowanceRecord, task.id).revision == 1
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 1
        )


def test_grant_uniques_pin_one_grant_per_decision_and_cycle():
    table = TaskGrantRecord.__table__
    triples = {
        constraint.name: tuple(column.key for column in constraint.columns)
        for constraint in table.constraints
        if constraint.name == "uq_task_grants_task_decision_kind"
    }
    assert triples == {"uq_task_grants_task_decision_kind": ("task_id", "decision_id", "kind")}
    guarded = next(index for index in table.indexes if index.name == "uq_task_grants_repair_cycle")
    assert guarded.unique is True
    assert [column.key for column in guarded.columns] == ["task_id", "cycle_ordinal"]
    for dialect in ("sqlite", "postgresql"):
        assert str(guarded.dialect_options[dialect]["where"]) == (
            "kind = 'repair_cycle' AND cycle_ordinal IS NOT NULL"
        )
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        first = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        # The triple is load-bearing here: a second continue grant under the
        # SAME decision would collide, so the replay with a fresh client id
        # must return the committed grant instead of minting one.
        replay = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db,
                task,
                request,
                "continue_execution",
                client_request_id=uuid.uuid4(),
            ),
            now=now,
        )
        assert replay.grant_id == first.grant_id
        assert (
            db.query(TaskGrantRecord)
            .filter_by(task_id=task.id, kind="execution_continuation")
            .count()
            == 1
        )


def test_initial_cycle_grant_fabrication_and_pinned_refusal_stay_refused():
    # Blocker 5's pinned leg and the initial-cycle fabrication stay refused:
    # grants only add an admitted path for cycles at or above two.
    with pytest.raises(TaskCycleError) as pinned:
        validate_attempt_cycle(
            attempt_ordinal=1, cycle_ordinal=2, total_attempts=3, grant_id=None
        )
    assert pinned.value.code == "cycle_grant_unavailable"
    assert "grant authority is not implemented" in str(pinned.value)
    with pytest.raises(TaskCycleError, match="fabricated grant reference"):
        validate_attempt_cycle(
            attempt_ordinal=1,
            cycle_ordinal=1,
            total_attempts=3,
            grant_id=uuid.uuid4(),
        )
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        create_initial_repair_cycle(db, task=task)
        db.commit()
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="combined_continuation",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, request, "continue_and_repair", allowance_revision=1
            ),
            now=now,
        )
        db.commit()
        grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert [row.kind for row in grants] == [
            "execution_continuation",
            "repair_cycle",
        ]
        # The ledger door keeps the same order: an initial-cycle grant
        # reference refuses before any grant match, and it consumes nothing.
        with pytest.raises(TaskDecisionError, match="fabricated grant reference") as fabricated:
            consume_repair_cycle_grant(
                db, task_id=task.id, cycle_ordinal=1, grant_id=uuid.uuid4(), now=now
            )
        assert fabricated.value.code == "cycle_grant_invalid"
        assert all(row.state == "open" for row in grants)


def test_repair_grant_unlocks_only_its_own_cycle_once():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        cycle = create_initial_repair_cycle(db, task=task)
        db.commit()
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="repair_cycle",
            now=now,
        )
        db.commit()
        result = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, request, "authorize_repair_cycle", allowance_revision=1
            ),
            now=now,
        )
        db.commit()
        grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert [row.kind for row in grants] == ["repair_cycle"]
        grant = grants[0]
        assert grant.cycle_ordinal == cycle.ordinal + 1
        assert result.grant_id == grant.id
        claimed = consume_repair_cycle_grant(
            db,
            task_id=task.id,
            cycle_ordinal=grant.cycle_ordinal,
            grant_id=grant.id,
            now=now,
        )
        db.commit()
        assert claimed.id == grant.id
        assert claimed.state == "consumed"
        assert claimed.consumed_at is not None
        # A second attempt of that cycle finds the grant consumed: the grant
        # unlocks exactly one first attempt.
        with pytest.raises(TaskDecisionError) as claimed_once:
            consume_repair_cycle_grant(
                db,
                task_id=task.id,
                cycle_ordinal=grant.cycle_ordinal,
                grant_id=grant.id,
                attempt_ordinal=(grant.cycle_ordinal - 1) * int(cycle.total_attempts) + 2,
                now=now,
            )
        assert claimed_once.value.code == "cycle_grant_unavailable"
        # A later cycle's attempt is not unlocked by THIS cycle's grant.
        later_attempt = int(cycle.total_attempts) * 2 + 1
        with pytest.raises(TaskDecisionError) as other_cycle:
            consume_repair_cycle_grant(
                db,
                task_id=task.id,
                cycle_ordinal=grant.cycle_ordinal + 1,
                grant_id=grant.id,
                attempt_ordinal=later_attempt,
                now=now,
            )
        assert other_cycle.value.code == "cycle_grant_unavailable"


def test_stale_evidence_and_moved_revision_refuse_without_granting():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        command = _displayed_command(db, task, request, "continue_execution")
        # Evidence published after the request opened moves the ledger the
        # request was allocated against, so the request is stale (409).
        task.accepted_evidence_json = json.dumps([str(uuid.uuid4())])
        db.commit()
        with pytest.raises(TaskDecisionError) as moved:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=command,
                now=now,
            )
        assert moved.value.code == "stale_evidence"
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.get(TaskAllowanceRecord, task.id).revision == 1
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        # A NEW command naming the consumed request conflicts: grants come once
        # per request, and the committed command keeps its own replay identity.
        with pytest.raises(TaskDecisionError) as consumed_again:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db, task, request, "authorize_repair_cycle", allowance_revision=2
                ),
                now=now,
            )
        assert consumed_again.value.code == "command_conflict"
        # The next continuation is a NEW request; a command pinned to an
        # allowance revision the ledger no longer carries refuses stale.
        second = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as stale_pin:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db, task, second, "continue_execution", allowance_revision=1
                ),
                now=now,
            )
        assert stale_pin.value.code == "revision_stale"
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        assert db.get(TaskAllowanceRecord, task.id).revision == 2


def test_grant_action_creates_exactly_one_successor_run():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        runs_before = (
            db.query(Run)
            .filter(Run.conversation_id == task.conversation_id)
            .count()
        )
        result = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        assert result.resuming_run_id is not None
        successor = db.get(Run, result.resuming_run_id)
        assert successor is not None
        assert successor.status == "queued"
        assert successor.graph_version == 6
        origin = db.get(Run, task.run_id)
        assert successor.session_id == origin.session_id
        assert successor.fence == origin.fence + 1
        # One new run and one command intent, both bound to this lane.
        assert (
            db.query(Run)
            .filter(Run.conversation_id == task.conversation_id)
            .count()
            == runs_before + 1
        )
        assert (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == task.conversation_id,
                Outbox.destination == "command",
            )
            .count()
            == 1
        )
        decision = (
            db.query(TaskDecisionRecord).filter_by(task_id=task.id).one()
        )
        assert decision.resuming_run_id == successor.id
        # Replay of the same consumed request and payload returns the committed
        # result: no second run, no second intent, no second grant.
        replayed = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        assert replayed.resuming_run_id == successor.id
        assert (
            db.query(Run)
            .filter(Run.conversation_id == task.conversation_id)
            .count()
            == runs_before + 1
        )
        assert (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == task.conversation_id,
                Outbox.destination == "command",
            )
            .count()
            == 1
        )
        assert (
            db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        )


def test_stale_evidence_changed_plan_archive_cancel_dispatch_nothing():
    """Every moved-ledger refusal dispatches nothing: no run, no outbox, no grant."""
    legs = [
        (
            "project_archived",
            lambda db, task: setattr(
                db.get(Project, task.project_id),
                "archived_at",
                datetime(2026, 11, 20, 13, 0, tzinfo=UTC),
            ),
        ),
        (
            "conversation_archived",
            lambda db, task: setattr(
                db.get(Conversation, task.conversation_id),
                "archived_at",
                datetime(2026, 11, 20, 13, 0, tzinfo=UTC),
            ),
        ),
        ("task_cancelled", lambda db, task: setattr(task, "status", "cancelled")),
        ("revision_stale", lambda db, task: setattr(task, "current_revision", 2)),
        (
            "stale_evidence",
            lambda db, task: setattr(
                task,
                "accepted_evidence_json",
                json.dumps([str(uuid.uuid4())]),
            ),
        ),
    ]
    for expected_code, move_the_ledger in legs:
        with TestSessionLocal() as db:
            task = _seed_v6_lane(db)
            now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
            request = prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind="execution_continuation",
                now=now,
            )
            db.commit()
            command = _displayed_command(db, task, request, "continue_execution")
            move_the_ledger(db, task)
            db.commit()
            with pytest.raises(TaskDecisionError) as refused:
                apply_task_decision_v2(
                    db,
                    principal_id=task.initiator_id,
                    task_id=task.id,
                    command=command,
                    now=now,
                )
            assert refused.value.code == expected_code
            # The refusal granted and dispatched nothing, and the ledger stays.
            assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
            assert (
                db.query(Run)
                .filter(Run.conversation_id == task.conversation_id)
                .count()
                == 1
            )
            assert (
                db.query(Outbox)
                .filter(Outbox.conversation_id == task.conversation_id)
                .count()
                == 0
            )
            assert db.get(TaskAllowanceRecord, task.id).revision == 1
            assert (
                db.query(TaskDecisionRecord)
                .filter_by(task_id=task.id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
                .state
                == "open"
            )


def test_uncertain_lane_blocks_grants():
    """An unsettled 5A dispatch refuses with the uncertainty code before any grant."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        # The lane carries a dispatch the ledger has not settled: it was never
        # committed as an attempt, so 5A's reconciliation names it uncertain.
        db.add(
            ToolOperation(
                run_id=task.run_id,
                project_id=task.project_id,
                conversation_id=task.conversation_id,
                principal_id=task.initiator_id,
                logical_call_id="model:0:call:unsettled",
                capability_id="python_execute",
                capability_version="1.0.0",
                manifest_digest="a" * 64,
                arguments_json="{}",
                arguments_digest="d" * 64,
                request_digest="e" * 64,
                input_artifact_refs="[]",
                configuration_revision="1",
                execution_bundle_digest="f" * 64,
                status="dispatching",
                result_json=None,
                result_digest=None,
                output_artifact_ids="[]",
            )
        )
        db.flush()
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(db, task, request, "continue_execution"),
                now=now,
            )
        assert refused.value.code == "decision_uncertainty"
        # The guard runs before consumption: the request is still open, and the
        # ledger never moved.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert (
            db.query(Run)
            .filter(Run.conversation_id == task.conversation_id)
            .count()
            == 1
        )
        assert (
            db.query(Outbox)
            .filter(Outbox.conversation_id == task.conversation_id)
            .count()
            == 0
        )
        assert db.get(TaskAllowanceRecord, task.id).revision == 1
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
            .state
            == "open"
        )


def test_v6_decision_route_matches_schema_two_and_legacy_stays(client, monkeypatch):
    """The v6 route maps refusal codes onto HTTP; the legacy v5 route stays schema-1."""
    from types import SimpleNamespace

    from src.openship.auth.routes import require_jwt

    # The route compares the seeded request against the clock it reads, so the
    # lane pins that clock to the instant the seed names (15B's hygiene class:
    # a seeded freshness claim has to be true against the code's clock).
    lane_now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    from tests.conftest import pin_lane_clock

    pin_lane_clock(monkeypatch, lane_now)

    def _lane_payload(db, task, request) -> dict:
        origin = db.get(Run, task.run_id)
        return {
            "schema_version": 2,
            "client_request_id": str(uuid.uuid4()),
            "request_id": str(request.request_id),
            "session_id": str(origin.session_id),
            "epoch": 1,
            "task_id": str(task.id),
            "originating_run_id": str(task.run_id),
            "plan_revision": int(task.current_revision),
            "expected_digest": request.expected_digest,
            "allowance_revision": 1,
            "action": "continue_execution",
            "answer": None,
        }

    def _seed_open_v6_request(db, *, expired: bool = False) -> tuple:
        task = _seed_v6_lane(db)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=lane_now,
        )
        if expired:
            (
                db.query(TaskDecisionRecord)
                .filter_by(task_id=task.id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
            ).expires_at = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
        payload = _lane_payload(db, task, request)
        return task.id, task.initiator_id, payload

    try:
        with TestSessionLocal() as db:
            task_id, initiator, payload = _seed_open_v6_request(db)
            db.commit()
        route = f"/api/tasks/{task_id}/decisions"
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=initiator
        )
        malformed = dict(payload, action="raise_alarm")
        assert client.post(route, json=malformed).status_code == 422
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=uuid.uuid4()
        )
        assert client.post(route, json=payload).status_code == 404
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=initiator
        )
        conflict = dict(payload, allowance_revision=3)
        assert client.post(route, json=conflict).status_code == 409
        with TestSessionLocal() as db:
            stale_id, stale_initiator, stale_payload = _seed_open_v6_request(
                db, expired=True
            )
            db.commit()
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=stale_initiator
        )
        assert (
            client.post(
                f"/api/tasks/{stale_id}/decisions", json=stale_payload
            ).status_code
            == 410
        )
        with TestSessionLocal() as db:
            # Hygiene (same class as 15B's future-expiry seed fix): lazy
            # expiry is a projection, so the refusal above leaves the seeded
            # row OPEN and past-clock in the shared lane DB - a co-located
            # v5 expiry sweep would count it. Retire the fixture seed far
            # ahead; the leg above already observed the past expiry it was
            # seeded against the route's clock-derived now.
            (
                db.query(TaskDecisionRecord)
                .filter_by(task_id=stale_id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
            ).expires_at = datetime(2027, 12, 31, 0, 0, tzinfo=UTC)
            db.commit()
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=initiator
        )
        first = client.post(route, json=payload)
        assert first.status_code == 200
        committed = first.json()
        assert committed["schema_version"] == 2
        assert committed["resuming_run_id"] is not None
        with TestSessionLocal() as fresh:
            successor = fresh.get(Run, uuid.UUID(committed["resuming_run_id"]))
            assert successor is not None
            assert successor.status == "queued"
            assert (
                fresh.query(Outbox)
                .filter(
                    Outbox.run_id == successor.id,
                    Outbox.destination == "command",
                )
                .count()
                == 1
            )
            assert fresh.get(TaskAllowanceRecord, task_id).revision == 2
        with TestSessionLocal() as db:
            user, _, _, run, claim = _identity(db)
            save_plan(db, claim, _plan(), expected_revision=0)
            parked = park_task_wait(
                db,
                claim,
                kind="plan_confirmation",
                prompt="Approve?",
                now=datetime.now(UTC),
            ).pending_decision
            legacy_payload = {
                "client_request_id": str(uuid.uuid4()),
                "request_id": str(parked.request_id),
                "plan_revision": parked.plan_revision,
                "expected_digest": parked.expected_digest,
                "action": "reject",
            }
            run_id, user_id = run.id, user.id
            db.commit()
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=user_id
        )
        legacy_route = f"/api/runs/{run_id}/task-decisions"
        legacy = client.post(legacy_route, json=legacy_payload)
        assert legacy.status_code == 200
        assert legacy.json()["schema_version"] == 1
        replayed = client.post(legacy_route, json=legacy_payload)
        assert replayed.text == legacy.text
    finally:
        client.app.dependency_overrides.pop(require_jwt, None)


def _seed_plan_less_shell(db) -> TaskRecord:
    """A task shell that owns only a pre-plan wait: no plan, no allowance row.

    D10's honest shape for a clarification the task creates before its first
    canonical plan: the lane pins no episode configuration and nothing pinned
    an allowance, so the allocation reads the ledger it can actually see and
    the confirm/grant refusals read the durable no-plan marker.
    """
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"preplan_{suffix}",
        email=f"preplan_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"preplan {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="preplan"
    )
    db.add(conversation)
    db.flush()
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="waiting_input",
        kind="chat",
        graph_version=6,
    )
    db.add(run)
    db.flush()
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=STATE_VERSION,
        owner_run_id=run.id,
        owner_fence=1,
        status="active",
    )
    db.add(session)
    db.flush()
    run.session_id = session.id
    task = TaskRecord(
        run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=6,
        status="waiting",
    )
    db.add(task)
    db.commit()
    return task


def _open_request_rows(db, task) -> int:
    return (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.state == "open")
        .filter(TaskDecisionRecord.schema_version == 2)
        .count()
    )


def test_every_wait_kind_shares_one_open_request_and_binds_its_text():
    """D10: ONE request contract names all seven waits, and the bounded text a
    wait shows is part of its digest, so a re-allocation returns the displayed
    request (with its text) and never a second row."""
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        first = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="plan_confirmation",
            now=now,
            prompt="Approve the plan?",
        )
        db.commit()
        for kind in (
            "clarification",
            "configuration",
            "recovery",
            "execution_continuation",
            "repair_cycle",
            "combined_continuation",
            "plan_confirmation",
        ):
            again = prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind=kind,
                now=now,
            )
            assert again.request_id == first.request_id
            assert again.kind == "plan_confirmation"
            assert again.prompt == "Approve the plan?"
            assert _open_request_rows(db, task) == 1
        carried = json.loads(
            db.query(TaskDecisionRecord.request_json)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()[0]
        )
        assert carried["prompt"] == "Approve the plan?"
        assert carried["diagnosis"] is None
        assert carried["plan"] == {"state": "canonical"} or "digest" in carried["plan"]
        db.commit()
    digests = []
    for prompt in ("Approve the plan?", "Approve a different plan?"):
        with TestSessionLocal() as db:
            task = _seed_v6_lane(db)
            request = prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind="plan_confirmation",
                now=now,
                prompt=prompt,
            )
            digests.append(request.expected_digest)
    assert len(set(digests)) == 2
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        bare = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="recovery",
            now=now,
        )
        diagnosed = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="recovery",
            now=now,
            diagnosis="The published report carries no averages section.",
        )
        db.commit()
        assert diagnosed.request_id == bare.request_id
        assert diagnosed.diagnosis is None
    for kind in (
        "plan_confirmation",
        "clarification",
        "configuration",
        "recovery",
        "execution_continuation",
        "repair_cycle",
        "combined_continuation",
    ):
        with TestSessionLocal() as db:
            task = _seed_v6_lane(db)
            prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind=kind,
                now=now,
                diagnosis="The published report carries no averages section.",
            )
            db.commit()
            displayed = _request_view(
                db.query(TaskDecisionRecord)
                .filter_by(task_id=task.id, state="open")
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
            )
            assert displayed.kind == kind
            assert displayed.diagnosis == "The published report carries no averages section."


def test_all_twelve_actions_settle_their_own_wait():
    """Every action of the frozen contract consumes one bound request: the
    resuming ones record the authorized successor (grants only for the three
    grant-bearing ones), the stopping ones settle a cancelled task and record
    none, and guidance leaves the task where it waits with no run and no grant.
    A wait offers only its own actions, so a mismatched one refuses."""
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    offers = {
        "confirm": "plan_confirmation",
        "reject": "plan_confirmation",
        "answer": "clarification",
        "resume_configuration": "configuration",
        "abort": "recovery",
        "repeat_step": "recovery",
        "continue_next": "recovery",
        "continue_execution": "execution_continuation",
        "authorize_repair_cycle": "repair_cycle",
        "continue_and_repair": "combined_continuation",
        "stop_task": "plan_confirmation",
        "provide_guidance": "configuration",
    }
    resuming = ("confirm", "answer", "resume_configuration", "repeat_step", "continue_next")
    stopping = ("reject", "abort", "stop_task")
    grant_bearing = ("continue_execution", "authorize_repair_cycle", "continue_and_repair")
    #: Another action the SAME wait offers, so the refusal below is the
    # command-conflict against the committed one, not a kind mismatch.
    conflicting = {
        "confirm": "reject",
        "reject": "confirm",
        "answer": "stop_task",
        "resume_configuration": "provide_guidance",
        "abort": "repeat_step",
        "repeat_step": "abort",
        "continue_next": "abort",
        "continue_execution": "stop_task",
        "authorize_repair_cycle": "stop_task",
        "continue_and_repair": "stop_task",
        "stop_task": "confirm",
        "provide_guidance": "resume_configuration",
    }
    for action, kind in offers.items():
        with TestSessionLocal() as db:
            task = _seed_v6_lane(db)
            request = prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind=kind,
                now=now,
            )
            db.commit()
            status_before = task.status
            answer = "warm the oven first" if action in ("answer", "provide_guidance") else None
            result = apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(db, task, request, action, answer=answer),
                now=now,
            )
            db.commit()
            assert result.request_id == request.request_id
            assert result.task_id == task.id
            commands = db.query(TaskDecisionCommandRecord).filter_by(task_id=task.id).all()
            assert len(commands) == 1
            assert commands[0].action == action
            assert commands[0].answer == answer
            decision = (
                db.query(TaskDecisionRecord)
                .filter_by(task_id=task.id, request_id=request.request_id)
                .one()
            )
            assert decision.state == "confirmed"
            assert decision.actor_id == task.initiator_id
            assert _open_request_rows(db, task) == 0
            allowance = db.get(TaskAllowanceRecord, task.id)
            grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).count()
            runs = (
                db.query(Run)
                .filter(Run.conversation_id == task.conversation_id)
                .count()
            )
            if action in grant_bearing:
                assert result.grant_id is not None
                assert grants == (2 if action == "continue_and_repair" else 1)
                assert allowance.revision == grants + 1
            else:
                assert result.grant_id is None
                assert grants == 0
                assert allowance.revision == 1
            if action in resuming or action in grant_bearing:
                assert result.resuming_run_id is not None
                assert runs == 2
                assert task.status == "running"
                successor = db.get(Run, result.resuming_run_id)
                assert successor.status == "queued"
                assert (
                    db.query(Outbox)
                    .filter(
                        Outbox.run_id == successor.id,
                        Outbox.destination == "command",
                    )
                    .count()
                    == 1
                )
            else:
                assert result.resuming_run_id is None
                assert runs == 1
                if action in stopping:
                    assert task.status == "cancelled"
                else:
                    assert task.status == status_before
            # Spec §7: the exact same command replays the ONE committed result
            # and grants nothing new; a different action the same wait offers
            # conflicts against it and settles nothing.
            replayed = apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(db, task, request, action, answer=answer),
                now=now,
            )
            assert replayed.model_dump() == result.model_dump()
            with pytest.raises(TaskDecisionError) as spent:
                apply_task_decision_v2(
                    db,
                    principal_id=task.initiator_id,
                    task_id=task.id,
                    command=_displayed_command(
                        db,
                        task,
                        request,
                        conflicting[action],
                        answer=(
                            "conflicting guidance"
                            if conflicting[action] in ("answer", "provide_guidance")
                            else None
                        ),
                    ),
                    now=now,
                )
            assert spent.value.code == "command_conflict"
            assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == grants
            assert db.get(TaskAllowanceRecord, task.id).revision == allowance.revision
    # A wait offers only its own actions: a confirmation asked of a
    # clarification, or a repair grant of an execution wait, dispatch nothing.
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        clarification = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="clarification",
            now=now,
            prompt="Which chart should the analysis produce?",
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as mismatched:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(db, task, clarification, "confirm"),
                now=now,
            )
        assert mismatched.value.code == "decision_action_unavailable"
        db.commit()
        assert _open_request_rows(db, task) == 1
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        execution = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as wrong_grant:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db, task, execution, "authorize_repair_cycle"
                ),
                now=now,
            )
        assert wrong_grant.value.code == "decision_action_unavailable"
        db.commit()
        assert db.get(TaskAllowanceRecord, task.id).revision == 1
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0


def test_pre_plan_clarification_binds_no_plan_and_settles_by_answer_or_stop():
    """A task shell parked before its first canonical plan: the request binds
    an explicit no-plan marker and survives a missing allowance row, an
    ``answer`` and a stop settle it with no run and no grant, and a
    confirmation or any grant action is refused until a real plan exists."""
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with TestSessionLocal() as db:
        task = _seed_plan_less_shell(db)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="clarification",
            now=now,
            prompt="Which chart should the analysis produce?",
        )
        db.commit()
        assert request.prompt == "Which chart should the analysis produce?"
        assert request.diagnosis is None
        carried = json.loads(
            db.query(TaskDecisionRecord.request_json)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()[0]
        )
        assert carried["plan"] == {"state": "no_validated_plan"}
        assert carried["proposed_grants"] == {}
        # The ledger holds no allowance row for a task shell: the allocation
        # reads what exists instead of crashing over what does not.
        assert db.get(TaskAllowanceRecord, task.id) is None
        for action in ("confirm", "continue_execution", "authorize_repair_cycle", "continue_and_repair"):
            with pytest.raises(TaskDecisionError) as refused:
                apply_task_decision_v2(
                    db,
                    principal_id=task.initiator_id,
                    task_id=task.id,
                    command=_displayed_command(db, task, request, action),
                    now=now,
                )
            assert refused.value.code == "decision_action_unavailable"
        db.commit()
        assert db.get(TaskAllowanceRecord, task.id) is None
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert _open_request_rows(db, task) == 1
        result = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, request, "answer", answer="the bar chart"
            ),
            now=now,
        )
        db.commit()
        assert result.grant_id is None
        assert result.resuming_run_id is None
        assert task.status == "running"
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count()
            == 1
        )
        assert db.get(TaskAllowanceRecord, task.id) is None
        assert (
            db.query(TaskDecisionCommandRecord)
            .filter_by(task_id=task.id)
            .one()
            .answer
            == "the bar chart"
        )
        # A stop settles the plan-less wait too, through a fresh request.
        stop_request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="plan_confirmation",
            now=now,
        )
        db.commit()
        stopped = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, stop_request, "stop_task"),
            now=now,
        )
        db.commit()
        assert stopped.grant_id is None
        assert stopped.resuming_run_id is None
        assert task.status == "cancelled"
        assert db.get(TaskAllowanceRecord, task.id) is None
