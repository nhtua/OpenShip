"""The durable wait/resume boundary of the one continuing conversation graph.

Three nodes share ONE ledger fact: the request a person answers. ``prepare_wait``
lands that request BEFORE any interrupt exists, ``wait`` interrupts with its
identity and nothing else, and ``resume_decision`` reads back the command the
ledger says was committed and hands the task to the one stage that choice
actually unlocks. Between the request row and the interrupt nothing infers,
allocates a second identity, publishes a result, charges work or dispatches a
tool: a parked wait costs the ledger exactly what it already owed.

A task parked before its first canonical plan is the honest special case:
revision 1 is the task's RESERVED first revision, not an approved plan, so its
only wait is a clarification carrying the explicit no-plan marker - confirming
or granting against a plan the ledger does not hold is refused, never parked.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from langgraph.types import interrupt

from ...providers.errors import ProviderError
from ..sessions.runtime import SessionRuntime
from ..tasks.models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskRecord,
    TaskRunBinding,
)
from ..tasks.recovery import _close_interrupted_calls
from ..tasks.task_context import TaskExecutionContext
from ..tasks.v6_decisions import (
    REQUEST_KINDS,
    TaskDecisionError,
    _canonical_plan_digest,
    prepare_continuation_request,
)
from ..tasks.v6_state import task_for_run

#: The stage each committed action unlocks. ``answer`` is routed by the ledger
#: read below (a plan-less task drafts, a planned task continues), so it names
#: no stage here; a stop ends the episode and pays nothing.
_ROUTE_STAGE = {
    "confirm": "task_step",
    "resume_configuration": "task_step",
    "continue_execution": "task_step",
    "repeat_step": "task_step",
    "continue_next": "task_step",
    "authorize_repair_cycle": "diagnose_failure",
    "continue_and_repair": "diagnose_failure",
}
#: What the episode says when a decision settles the wait by stopping: no
#: successor, no grant and no dispatch - the copy the person reads is the truth.
_STOP_COPY = {
    "reject": (
        "The plan was rejected: no step ran, no tool was dispatched and nothing "
        "was changed."
    ),
    "abort": (
        "The task was aborted at its uncertain step: no step ran again, no tool "
        "was dispatched and nothing was changed."
    ),
    "stop_task": (
        "The task was stopped: no further step ran and nothing was changed."
    ),
    "provide_guidance": (
        "The guidance was retained: it grants no work, dispatches nothing and "
        "changes nothing by itself."
    ),
}


def _wait_refusal(blocked: ValueError) -> ProviderError:
    """Turn a ledger refusal into the honest episode-level blocker."""

    return ProviderError(
        "invalid_request",
        safe_message=f"this wait cannot be parked: {blocked}",
    )


def _resumed_identity(resumed: object) -> UUID | None:
    """The request a resume names, or None when it names none.

    A resume carries one committed identity in either shape the graph replays it:
    ``worker.py`` sends the bare request id, a caller answering the interrupt
    payload hands back ``{"request_id": ...}`` - the same fact in the shape the
    ``wait`` node raised it. Both name the same request; anything else names none.
    """

    if isinstance(resumed, dict):
        resumed = resumed.get("request_id")
    if resumed is None:
        return None
    try:
        return UUID(str(resumed))
    except ValueError:
        return None


def build_wait_nodes(*, runtime_factory: Callable[[], SessionRuntime]) -> dict[str, Callable]:
    """The named wait nodes this module owns, over one live runtime factory."""

    def prepare_wait(state: dict) -> dict:
        """Land the durable request a person answers, before any interrupt.

        Allocation is idempotent through the maintained door: while the task
        holds an open schema-2 request, any further wait - of any kind - reuses
        that same identity, so a re-parked lane cannot stack a second request.
        Nothing here infers, publishes, charges or dispatches: the wait's only
        side effect is the one request row, and the cursor names it so the
        ``wait`` node can interrupt on exactly that identity. A task parked
        before its first canonical plan waits for a clarification only - the
        request payload carries the explicit no-plan marker rather than an
        empty plan manufactured to park a wait.
        """
        runtime = runtime_factory()
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        cursor = dict(state.get("cursor") or {})
        kind = state.get("wait_kind") or cursor.get("wait_kind")
        if kind not in REQUEST_KINDS:
            raise ProviderError(
                "invalid_request",
                safe_message="a wait names one of the seven request kinds.",
            )
        task_id_raw = state.get("task_id") or cursor.get("task_id")
        if not task_id_raw:
            raise ProviderError(
                "invalid_request",
                safe_message="a wait is only parked for a task this run belongs to.",
            )
        task_id = UUID(str(task_id_raw))
        task_cursor = dict(state.get("task_cursor") or {})
        prompt = (
            state.get("prompt") or cursor.get("prompt") or task_cursor.get("awaiting") or None
        )
        diagnosis = (
            state.get("diagnosis") or cursor.get("diagnosis") or task_cursor.get("diagnosis") or None
        )
        with session_factory() as db:
            task = task_for_run(db, runtime.run_id)
            if task is None or task.id != task_id:
                raise ProviderError(
                    "invalid_request",
                    safe_message="this run does not belong to the task the wait names.",
                )
            plan_digest = _canonical_plan_digest(db, task)
            if plan_digest is None and kind != "clarification":
                raise ProviderError(
                    "invalid_request",
                    safe_message=(
                        "a task parked before its first canonical plan waits only for a "
                        "clarification: there is no plan to confirm, grant or continue."
                    ),
                )
            try:
                request = prepare_continuation_request(
                    db,
                    task_id=task_id,
                    originating_run_id=runtime.run_id,
                    kind=kind,
                    now=datetime.now(UTC),
                    prompt=prompt,
                    diagnosis=diagnosis,
                )
                row = (
                    db.query(TaskDecisionRecord)
                    .filter_by(task_id=task_id, request_id=request.request_id)
                    .filter(TaskDecisionRecord.schema_version == 2)
                    .one()
                )
                decision_id = row.id
                plan_revision = int(task.current_revision)
                db.commit()
            except (ValueError, TaskDecisionError) as blocked:
                db.rollback()
                raise _wait_refusal(blocked) from blocked
        return {
            "cursor": {
                "stage": "wait",
                "run_id": str(runtime.run_id),
                "task_id": str(task_id),
                "plan_revision": plan_revision,
                "wait_kind": kind,
                "request_id": str(request.request_id),
                "decision_id": str(decision_id),
            }
        }

    def wait(state: dict) -> dict:
        """Interrupt on the parked request identity and nothing else.

        No inference, no ID allocation, no publication, no execution and no
        charge runs before ``interrupt``: the resume value the worker replays
        through ``Command(resume=committed_identity)`` is handed onward inside
        the cursor, and ``resume_decision`` reads the committed choice from the
        ledger rather than trusting this value.
        """
        cursor = dict(state.get("cursor") or {})
        request_id = cursor.get("request_id")
        if not request_id:
            raise ProviderError(
                "invalid_request",
                safe_message="a wait only interrupts on the request it parked.",
            )
        resumed = interrupt({"request_id": str(request_id)})
        return {"cursor": {**cursor, "stage": "resume_decision", "resumed": resumed}}

    def resume_decision(state: dict) -> dict:
        """Route the committed choice: only the ledger's action decides.

        The resume value must name the request the wait parked, and the choice
        itself is read back from the committed command record - a resume that
        claims another action, another request or another run's lineage is
        refused. The wait's own plan binding is reconciled against the plan the
        ledger holds now: a wait allocated against a plan that has since moved
        refuses, it cannot release a successor against an old digest. A skip is
        recorded as skipped (never verified, never replayed), a repeat closes
        the transcript calls the step is about to supersede before it runs
        again, and a stop ends the episode with what it says.
        """
        runtime = runtime_factory()
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        cursor = dict(state.get("cursor") or {})
        request_id_raw = cursor.get("request_id")
        if not request_id_raw:
            raise ProviderError(
                "invalid_request",
                safe_message="a resume names the request it resumes.",
            )
        request_id = UUID(str(request_id_raw))
        resumed = cursor.get("resumed")
        if resumed is not None:
            named = _resumed_identity(resumed)
            if named is None or named != request_id:
                raise ProviderError(
                    "invalid_request",
                    safe_message="a resume must name the request it resumes.",
                )
        validator = getattr(runtime.clients, "validate_decision", None)
        if validator is not None and not validator(str(request_id), resumed):
            raise ProviderError(
                "invalid_request",
                safe_message="the committed decision failed validation.",
            )
        with session_factory() as db:
            task = task_for_run(db, runtime.run_id)
            if task is None:
                raise ProviderError(
                    "invalid_request",
                    safe_message="the resumed task is not in this run's lineage.",
                )
            decision = (
                db.query(TaskDecisionRecord)
                .filter_by(request_id=request_id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one_or_none()
            )
            if decision is None:
                raise ProviderError(
                    "invalid_request",
                    safe_message="no durable v6 request carries this wait.",
                )
            if runtime.run_id != decision.run_id and (
                db.query(TaskRunBinding)
                .filter_by(task_id=task.id, run_id=runtime.run_id)
                .one_or_none()
            ) is None:
                raise ProviderError(
                    "invalid_request",
                    safe_message="this run is not on the lineage the wait belongs to.",
                )
            commands = (
                db.query(TaskDecisionCommandRecord)
                .filter_by(task_id=task.id, request_id=request_id)
                .filter(TaskDecisionCommandRecord.schema_version == 2)
                .all()
            )
            if len(commands) != 1:
                raise ProviderError(
                    "invalid_request",
                    safe_message="only one committed command carries this wait.",
                )
            command = commands[0]
            action = str(command.action)
            if int(command.plan_revision) != int(task.current_revision):
                raise ProviderError(
                    "invalid_request",
                    safe_message="the committed decision names a plan revision the task no longer has.",
                )
            try:
                carried = json.loads(decision.request_json)
            except (TypeError, ValueError):
                carried = None
            if not isinstance(carried, dict):
                raise ProviderError(
                    "invalid_request",
                    safe_message="the persisted request payload is corrupt.",
                )
            plan_digest = _canonical_plan_digest(db, task)
            bound_plan = carried.get("plan") or {}
            if bound_plan.get("state") == "canonical" and bound_plan.get("digest") != plan_digest:
                raise ProviderError(
                    "invalid_request",
                    safe_message="the wait was allocated against a plan the ledger no longer holds.",
                )
            task_id = task.id
            plan_revision = int(task.current_revision)
            attempt_ordinal = int(cursor.get("attempt") or 1)
            skip_step = str(cursor.get("step_id") or "")
            skipped = json.loads(task.skipped_steps_json or "[]")
            if not isinstance(skipped, list):
                raise ProviderError(
                    "invalid_request",
                    safe_message="the task's skip record is corrupt.",
                )
            skipped = [str(item) for item in skipped]
        if action in _STOP_COPY:
            return {
                "assistant_response": _STOP_COPY[action],
                "finish_reason": "stop",
                "usage": None,
                "cursor": None,
                "task_cursor": None,
            }
        if action == "continue_next" and skip_step:
            with session_factory() as db:
                locked = (
                    db.query(TaskRecord)
                    .filter_by(id=task_id)
                    .with_for_update()
                    .populate_existing()
                    .one()
                )
                locked_skipped = json.loads(locked.skipped_steps_json or "[]")
                if not isinstance(locked_skipped, list):
                    raise ProviderError(
                        "invalid_request",
                        safe_message="the task's skip record is corrupt.",
                    )
                locked_skipped = [str(item) for item in locked_skipped]
                if skip_step not in locked_skipped:
                    locked_skipped.append(skip_step)
                locked.skipped_steps_json = json.dumps(locked_skipped, sort_keys=True)
                db.commit()
            skipped = locked_skipped
        if action == "repeat_step" and skip_step:
            _close_interrupted_calls(
                SimpleNamespace(
                    session_factory=session_factory,
                    claim=runtime.claim,
                    task_context=TaskExecutionContext.from_admitted(
                        run_id=runtime.run_id,
                        execution=runtime.execution,
                        task_id=task_id,
                        plan_revision=plan_revision,
                        plan_digest=plan_digest,
                    ),
                ),
                step_id=skip_step,
                below_attempt=attempt_ordinal + 1,
            )
        stage = _ROUTE_STAGE.get(action) or ("task_step" if action == "answer" else None)
        if action == "answer" and plan_digest is None:
            stage = "draft_plan"
        if stage is None:
            raise ProviderError(
                "invalid_request",
                safe_message="this committed action unlocks no stage of the task.",
            )
        return {
            "cursor": {
                "stage": stage,
                "run_id": str(runtime.run_id),
                "task_id": str(task_id),
                "plan_revision": plan_revision,
            },
            "task_cursor": {
                **dict(state.get("task_cursor") or {}),
                "skipped": skipped,
            },
        }

    return {
        "prepare_wait": prepare_wait,
        "wait": wait,
        "resume_decision": resume_decision,
    }
