"""Cause-preserving exhaustion-event emission and its zero-mint boundaries (19B).

Spec 7.1 (18F-N1) and 7.3 (18F-N3), acceptance property P16. Three facts are
pinned separately, each reached through the maintained routing doors only:

* A genuine v6 ledger fault is never swallowed as a foreign plan. The corrupt
  hard-cap carrier keeps its own ledger ``ValueError``, and a plan row that is
  neither a valid ``TaskPlanV2`` nor an explicitly foreign schema-1 ``TaskPlan``
  refuses through the maintained ``plan_invalid`` vocabulary. Either way the
  emitter mints NO event and no guessed payload, so the lane never reports a
  successful exhaustion emission.
* An explicitly foreign/unprojectable plan row still stops the lane and
  invents nothing: zero events and zero outbox notices, read back through the
  maintained ``Event``/``Outbox`` rows.
* The zero-mint branches are REACHED, not approximated - with ONE honest
  exception. The corrupt-carrier, invalid-plan, foreign-plan and stale-assess-
  ment branches all run to their branch through the maintained routing doors.
  The repeated-FINGERPRINT pair cannot be produced by this lane's runtime, so
  fix round 1 review Important 2 took option (b): ONE settled failure with
  runtime-published evidence is dispatched through the maintained 13D/14C path
  (graph step/dispatch/switch over the gateway's real ``admit_operation`` ->
  sandbox-boundary stream -> ``stage_python_diagnostic`` -> ``publish_python_report``
  leg) and its fingerprint is read off the PUBLISHED stored bytes; the pair's
  second half refuses at the maintained source-capture door ("identical source
  requires explicit authorized reuse"), which is the blocker recorded by name
  in the test itself - never a fixture-invented reuse authority, never a
  claimed zero-mint property, never an xfail/skip. The stale-assessment branch
  still contrasts minted-vs-waited against the undrifted lane shape.

Every charge/dispatch reading in this file is the maintained ledger reading
(``_v6_ledger``/``_dispatch_consumed`` and the allowance row), so "charged
nothing" is pinned before and after each runtime-state change around the
invalid-plan and stale-assessment legs, not asserted as a fixture count.
The (event, notice) pair is read the same way - through the maintained
``Event``/``Outbox`` rows via ``_exhaustion_mint`` - and in all four reached
legs it is snapshotted BEFORE the routed decision and re-read after it, so the
zero-mint claim is a measured delta and the minted leg's ``(1, 1)`` is a
measured single increment (fix round 3 review Minor 1).
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from src.openship.artifacts.models import Artifact
from src.openship.config import settings
from src.openship.execution.python_publication import decode_python_report
from src.openship.providers.errors import ProviderError
from src.openship.runs.models import Event, Outbox
from src.openship.runs.task_graph import _settled_failure_repair, build_task_graph
from src.openship.runs.tasks.allowances import (
    HARD_CAP_CARRIER_KEY,
    TaskAllowanceRecord,
)
from src.openship.runs.tasks.contracts import TaskPlan
from src.openship.runs.tasks.models import (
    TaskPlanRecord,
    TaskRepairCycle,
    TaskStepAttempt,
)
from src.openship.runs.tasks.repair import failure_fingerprint
from src.openship.runs.tasks.v6_contracts import TaskPlanV2
from src.openship.runs.tasks.verification import VerificationError, _stored_bytes
from tests.conftest import TestSessionLocal
from tests.sandboxes.test_tool import REQUIREMENTS
from tests.test_planning_v2_public_api import (
    BASE_ALLOWANCE,
    _repair_exhaustion_lane,
)
from tests.test_python_failed_publication import (
    _V6_FAILURE_SOURCE,
    _v6_failure_stream,
)
from tests.test_python_repair_loop_v6 import (
    _PublishingRepairGateway,
    _repair_model_turn,
    _widen_v6_loop_limits,
)
from tests.test_task_allowances_v6 import (
    _dispatch_consumed,
    _lane_invocation,
    _lane_state,
    _v6_dispatch_lane,
    _v6_ledger,
)
from tests.test_task_verification_v6 import _store

STEP = "s1"


def _plan_row(db, task_id):
    return (
        db.query(TaskPlanRecord).filter_by(task_id=task_id, revision=1).one_or_none()
    )


def _attempts_on_step(db, task_id):
    return (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task_id, step_id=STEP)
        .order_by(TaskStepAttempt.ordinal)
        .all()
    )


def _exhaustion_mint(db, *, conversation_id, run_id) -> tuple[int, int]:
    """The landed moment and its outbox notice, through the maintained rows."""
    events = (
        db.query(Event)
        .filter_by(conversation_id=conversation_id)
        .filter(Event.type == "task.repair_exhausted", Event.run_id == run_id)
        .count()
    )
    notices = (
        db.query(Outbox)
        .filter_by(conversation_id=conversation_id)
        .filter(
            Outbox.destination == "event",
            Outbox.type == "task.repair_exhausted",
            Outbox.run_id == run_id,
        )
        .count()
    )
    return events, notices


def _corrupt_carrier_json() -> str:
    """The lane's base column with the versioned carrier bound to a non-map."""
    return json.dumps(
        {**BASE_ALLOWANCE, HARD_CAP_CARRIER_KEY: ["carrier-is-not-a-map"]},
        sort_keys=True,
    )


def _malformed_v6_plan_json() -> str:
    """A plan row that is neither ``TaskPlanV2`` nor a schema-1 ``TaskPlan``."""
    return json.dumps(
        {"revision": 1, "goal": "chart the supplied observations", "steps": [{"id": STEP}]}
    )


def _foreign_plan_json() -> str:
    """The explicitly foreign schema-1 plan shape the bounded-repair lanes seed."""
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.runs.tasks.contracts import TaskPlan, TaskStep

    manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    return TaskPlan(
        revision=1,
        intent="Chart the supplied observations and report their averages.",
        steps=(
            TaskStep(
                id=STEP,
                intent="Chart the observations and report their averages.",
                capability=python_ref,
                completion_checks=("The chart and averages both exist.",),
            ),
        ),
        available_capabilities=(python_ref,),
        status="validated",
    ).model_dump_json()


def _assert_runtime_unchanged(before, db, *, task_id):
    """The maintained ledger reading is identical after the routed decision."""
    assert _lane_runtime_state(db, task_id=task_id) == before, (
        before,
        _lane_runtime_state(db, task_id=task_id),
    )


def _lane_runtime_state(db, *, task_id) -> tuple[dict[str, int], dict[str, int], int]:
    """The lane's dispatch charges, usage totals and open reservation rows.

    ``_v6_ledger``/``_dispatch_consumed`` are the maintained ledger readings
    the 12A/14A charge-before-dispatch tests already use, so "the route
    charged nothing" is stated against exactly what the next dispatch would
    write - never against a fixture-local count.
    """
    settled = _v6_ledger(db, task_id)
    return (
        _dispatch_consumed(settled["consumed"]),
        settled["usage"],
        len(settled["rows"]),
    )


def test_exhaustion_rejects_corrupt_v6_carrier_without_silent_success():
    """A corrupt hard-cap carrier is a genuine v6 fault, never a foreign plan.

    The lane is the maintained exhaustion lane at its attempt ceiling, so the
    only remaining decision is the emission door. Reading the public summary
    through the ledger's own accessor fails closed there, and the emitter may
    not dress that up as "nothing to emit": the fault propagates with its own
    ledger identity, no moment lands, and the lane charged nothing.
    """
    with TestSessionLocal() as db:
        lane = _repair_exhaustion_lane(db, total_attempts=1)
        task = lane["task"]
        row = db.get(TaskAllowanceRecord, task.id)
        row.base_json = _corrupt_carrier_json()
        runtime_before = _lane_runtime_state(db, task_id=task.id)
        db.commit()
        minted = (
            lane["conversation"].id,
            lane["invocation"].claim.run_id,
        )
        assert _exhaustion_mint(db, conversation_id=minted[0], run_id=minted[1]) == (0, 0)
        with pytest.raises(ValueError, match="hard-cap carrier is corrupt") as refused:
            _settled_failure_repair(lane["invocation"], lane["published"])
        assert "persisted hard-cap carrier is corrupt" in str(refused.value)
        assert _exhaustion_mint(db, conversation_id=minted[0], run_id=minted[1]) == (0, 0)
        _assert_runtime_unchanged(runtime_before, db, task_id=task.id)


def test_exhaustion_rejects_invalid_v6_plan():
    """A plan row no maintained contract can read refuses, instead of emitting zero.

    The row is v6-shaped but incomplete: it is not a valid ``TaskPlanV2`` and
    it is not an explicitly foreign schema-1 ``TaskPlan``, so the emitter may
    not claim the lane is merely unprojectable. The maintained ``plan_invalid``
    reason surfaces, still with no moment and no payload of its own invention -
    and the (event, notice) pair is read through the maintained rows BEFORE the
    refusal and again after it, so that zero is a measured delta.
    """
    with TestSessionLocal() as db:
        lane = _repair_exhaustion_lane(db, total_attempts=1)
        task = lane["task"]
        row = _plan_row(db, task.id)
        row.plan_json = _malformed_v6_plan_json()
        db.commit()
        run_id = lane["invocation"].claim.run_id
        mint_before = _exhaustion_mint(
            db, conversation_id=lane["conversation"].id, run_id=run_id
        )
        assert mint_before == (0, 0), mint_before
        runtime_before = _lane_runtime_state(db, task_id=task.id)
        # The row really is malformed for BOTH maintained contracts: this is
        # what separates it from the foreign-plan leg below.
        with pytest.raises(ValidationError):
            TaskPlanV2.model_validate_json(row.plan_json)
        with pytest.raises(ValidationError):
            TaskPlan.model_validate_json(row.plan_json)
        with pytest.raises(VerificationError) as refused:
            _settled_failure_repair(lane["invocation"], lane["published"])
        assert refused.value.code == "plan_invalid"
        assert refused.value.message == "the stored plan is not a valid v6 plan"
        mint_after = _exhaustion_mint(
            db, conversation_id=lane["conversation"].id, run_id=run_id
        )
        assert mint_after == (0, 0), mint_after
        assert mint_after == mint_before, "the refused route minted no event/notice"
        _assert_runtime_unchanged(runtime_before, db, task_id=task.id)


def test_foreign_plan_does_not_invent_public_payload():
    """A plan the public v6 read cannot serve stops the lane and mints nothing.

    This is the explicitly foreign shape the bounded-repair lanes seed, so
    omitting a payload stays correct - and it stays the ONLY honest omission:
    the lane still stops with its maintained stop word and its own awaiting
    words, and neither an event nor its outbox notice appears - the pair read
    through the maintained rows before the routed decision and after it.
    """
    with TestSessionLocal() as db:
        lane = _repair_exhaustion_lane(db, total_attempts=1, plan="v5")
        task = lane["task"]
        assert _plan_row(db, task.id).plan_json == _foreign_plan_json()
        mint_before = _exhaustion_mint(
            db,
            conversation_id=lane["conversation"].id,
            run_id=lane["invocation"].claim.run_id,
        )
        assert mint_before == (0, 0), mint_before
        runtime_before = _lane_runtime_state(db, task_id=task.id)
        route = _settled_failure_repair(lane["invocation"], lane["published"])
        assert route is not None
        assert route["stopped"] == "allowance_exhausted"
        assert route["next_action"] == "stop"
        mint_after = _exhaustion_mint(
            db,
            conversation_id=lane["conversation"].id,
            run_id=lane["invocation"].claim.run_id,
        )
        assert mint_after == (0, 0), mint_after
        assert mint_after == mint_before, "the stopped route minted no event/notice"
        assert db.get(TaskAllowanceRecord, task.id).consumed_json == json.dumps(
            {}, sort_keys=True
        )
        _assert_runtime_unchanged(runtime_before, db, task_id=task.id)


def test_repeated_fingerprint_second_failure_records_the_reuse_blocker(monkeypatch, tmp_path):
    """BLOCKER recorded: the lane's runtime cannot produce the pair's second half.

    Fix round 1 review Important 2, option (b). Only the runtime-reachable half
    is claimed: ONE settled failure with runtime-published evidence is
    dispatched through the maintained 13D/14C path - the graph's step/dispatch/
    switch nodes over the gateway's real ``admit_operation`` -> sandbox-boundary
    stream -> ``stage_python_diagnostic`` -> ``publish_python_report`` leg - and
    its fingerprint is read off the PUBLISHED stored bytes. The pair's second
    half cannot exist: re-dispatching the same failing program admits the
    replayed step and then the DISPATCH door refuses at the maintained source
    capture, where ``sandboxes/source_versions.py:358-362`` rejects an identical
    source (same task, step and source digest) with "identical source requires
    explicit authorized reuse" and no reuse-authorized sibling of
    ``capture_source_version`` exists in the runtime - exactly the
    AUTHORIZED IDENTICAL-SOURCE REUSE ROUTE a second settled failure of one
    fingerprint would need, which is the authority Task 19E owns. Unit 14D's own ``test_v6_exhausted_alternative_...`` records the same
    carried-open gate, so nothing here invents a fixture-only reuse door and
    the repeated-fingerprint zero-mint property stays OPEN (not claimed, never
    xfailed); the reproducing command is this file's pytest run. What IS pinned
    is the refusal's own shape: it settles no second attempt, mints no
    exhaustion moment, and leaves the replayed step's charge-before-dispatch
    charged but unsettled.
    """
    store = _store(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe_rows: list[dict] = []
    programs = (_V6_FAILURE_SOURCE,) * 2
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe_rows, lane, programs),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe_rows,
        store=store,
        published={},
        programs=programs,
        streams=(_v6_failure_stream(),) * 2,
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    first_dispatch = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    first_switch = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": first_dispatch["cursor"]}
    )
    assert first_switch["cursor"]["next_action"] == "repair", (
        "one settled failure is progress: the pair rule has nothing to name yet"
    )

    with TestSessionLocal() as db:
        first_row = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).one()
        evidence = db.get(Artifact, first_row.diagnostic_artifact_id)
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
        runtime_after_first = _lane_runtime_state(db, task_id=lane["task_id"])
    assert first_row.status == "failed" and first_row.finished_at is not None
    assert first_row.diagnostic_artifact_id is not None
    published_report = decode_python_report(_stored_bytes(evidence).decode("utf-8"))
    assert failure_fingerprint(published_report, ()), "runtime evidence fingerprints"

    second_step = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": first_switch["cursor"]}
    )
    assert second_step["cursor"]["step_id"] == first_row.step_id
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["dispatch"].runnable.invoke(
            {**state, "cursor": second_step["cursor"]}
        )
    cause = refused.value.cause
    assert type(cause) is ValueError, type(cause)
    assert "identical source requires explicit authorized reuse" in str(cause), str(cause)

    with TestSessionLocal() as db:
        assert (
            _exhaustion_mint(
                db,
                conversation_id=lane["conversation_id"],
                run_id=lane["run_id"],
            )
            == (0, 0)
        )
        attempts = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
        runtime_after_refusal = _lane_runtime_state(db, task_id=lane["task_id"])
    assert sorted(row.ordinal for row in attempts) == [1], (
        "the refused leg settled no second attempt row"
    )
    assert cycle.grant_id is None
    assert runtime_after_first[0] == {"model_turns": 1, "steps": 1, "tool_calls": 1}
    assert runtime_after_refusal[0] == {"model_turns": 2, "steps": 1, "tool_calls": 2}, (
        "the replayed step charged before its dispatch, and the source refusal "
        "left that charge unsettled"
    )


def test_stale_assessment_mints_no_exhaustion_event():
    """A lagging claim owns no repair decision at all: the wait edge keeps it.

    The attempt settled without binding its published report digest, so
    freshness refuses the claim before any exhaustion determination - and the
    same lane shape WITHOUT that drift does mint its one moment, which is how
    this pins the freshness branch rather than an earlier guard. Both lanes
    snapshot their (event, notice) pair through the maintained rows before the
    routed decision, so the waited lane's zero and the minted lane's ``(1, 1)``
    are measured deltas.
    """
    with TestSessionLocal() as db:
        drifted = _repair_exhaustion_lane(db, total_attempts=1)
        current = _repair_exhaustion_lane(db, total_attempts=1)
        stale_attempt = _attempts_on_step(db, drifted["task"].id)[0]
        stale_attempt.diagnostic_digest = None
        db.commit()
        stale_mint_before = _exhaustion_mint(
            db,
            conversation_id=drifted["conversation"].id,
            run_id=drifted["invocation"].claim.run_id,
        )
        fresh_mint_before = _exhaustion_mint(
            db,
            conversation_id=current["conversation"].id,
            run_id=current["invocation"].claim.run_id,
        )
        assert stale_mint_before == (0, 0), stale_mint_before
        assert fresh_mint_before == (0, 0), fresh_mint_before
        drifted_runtime = _lane_runtime_state(db, task_id=drifted["task"].id)
        current_runtime = _lane_runtime_state(db, task_id=current["task"].id)

        stale_route = _settled_failure_repair(drifted["invocation"], drifted["published"])
        assert stale_route is None, "a lagging claim reached the repair decision"
        stale_mint_after = _exhaustion_mint(
            db,
            conversation_id=drifted["conversation"].id,
            run_id=drifted["invocation"].claim.run_id,
        )
        assert stale_mint_after == (0, 0), stale_mint_after
        assert stale_mint_after == stale_mint_before, "the wait edge minted no moment"

        _assert_runtime_unchanged(drifted_runtime, db, task_id=drifted["task"].id)
        fresh_route = _settled_failure_repair(current["invocation"], current["published"])
        assert fresh_route is not None
        assert fresh_route["stopped"] == "allowance_exhausted"
        fresh_mint_after = _exhaustion_mint(
            db,
            conversation_id=current["conversation"].id,
            run_id=current["invocation"].claim.run_id,
        )
        assert fresh_mint_after == (1, 1), fresh_mint_after
        assert fresh_mint_after == (
            fresh_mint_before[0] + 1,
            fresh_mint_before[1] + 1,
        ), "exactly one moment and one notice landed"
        _assert_runtime_unchanged(current_runtime, db, task_id=current["task"].id)
