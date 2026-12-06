"""Per-criterion v6 step verdicts built from durable published evidence.

This module reads only records: the task's current plan revision, the
committed attempts that bind step attempts to operations, the artifact rows
those operations recorded, and the bytes the store still proves for them.
It reuses the v5 verification discipline exactly - ``_published_rows`` makes
the operation the only authority for what it published (no model-named
identity is ever consulted), ``_artifact_covers`` revalidates same-scope
provenance and ``_stored_bytes`` rehashes what is actually stored - and
delegates each criterion to ``evaluate_criterion``, whose outcome is what
appears in the report with its evidence-binding refs.

What it deliberately cannot do:

* Supply evidence through a dependency that was skipped or whose latest
  attempt failed: such a step contributes nothing to a dependent criterion,
  so the dependent outcome stays ``needs_input``/``failed``, never ``passed``.
* Go beyond the cited published rows for a semantic criterion: the reviewed
  judge in ``evaluate_criterion`` decides only its closed predicate set over
  cited, digest-verified evidence, and anything outside it honestly stages
  ``needs_input`` - a missing or unsupported method can never pass.
* Charge or dispatch anything: verification reads evidence only, and the
  attempt's own accounting (blocker 2) is never re-opened here.
* Fabricate coverage: an unsupported, oversized or unresolvable criterion
  stays unverified.
"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

from ...artifacts.models import Artifact
from ...capabilities.contracts import CapabilityDescriptor
from ...capabilities.definitions import get_tool_definition_by_id
from ...config import settings
from ...runs.queue import Claim
from .checks import evaluate_criterion, validate_observation_bytes
from .models import TaskPlanRecord, TaskRecord, TaskRunBinding, TaskStepAttempt
from .v6_contracts import (
    CriterionOutcomeV2,
    EvidenceBinding,
    TaskPlanV2,
    TaskPlanV3,
    VerificationReportV2,
    canonical_plan_bytes,
    parse_canonical_plan,
)
from .verification import (
    VerificationError,
    _artifact_covers,
    _operation_row,
    _published_rows,
    _stored_bytes,
)


def _step_attempts(db, task_id: UUID, step_id: str) -> list[TaskStepAttempt]:
    """This task's committed attempts for one step, oldest first.

    The task-member variant of the v5 ``_step_attempts``: a v6 task spans
    several bound runs, so its attempts are read by task identity, not one
    run.
    """
    return (
        db.query(TaskStepAttempt)
        .filter(TaskStepAttempt.task_id == task_id, TaskStepAttempt.step_id == step_id)
        .order_by(TaskStepAttempt.ordinal)
        .all()
    )


def _committed_observation(
    db,
    *,
    task: TaskRecord,
    task_id: UUID,
    step_id: str,
    plan_revision: int,
    skipped: set[str],
) -> tuple[UUID, bytes, str] | None:
    """The operation's committed observation payload, when it published no rows.

    An observation-only capability (workspace discovery/read, AWS catalog
    discovery) publishes no artifact rows: the payload the handler returned is
    committed on the operation row itself, with the digest the publisher
    recorded there. This door returns those bytes under the OPERATION's
    identity - the provenance the product already recorded - and revalidates
    every eligibility the the published-evidence door relies on before it
    reads a byte: the step is not durably skipped, its latest attempt really
    succeeded and is current at this plan revision (or the step's canonical
    bytes are unchanged across the revisions, the same currency rule the
    producer door uses), the operation belongs to a run bound to this task
    inside this task's project and conversation, and no artifact row was
    published for it. The payload then rehashes against the recorded digest,
    so a tampered or missing one resolves to nothing and fails closed. A step
    whose operation published artifact rows keeps using ``_published_evidence``
    and never resolves through here.
    """
    if step_id in skipped:
        return None
    attempts = _step_attempts(db, task_id, step_id)
    if not attempts or attempts[-1].status != "succeeded":
        return None
    if attempts[-1].plan_revision != plan_revision and not _stable_step_across_revisions(
        db,
        task_id=task_id,
        step_id=step_id,
        from_revision=attempts[-1].plan_revision,
        to_revision=plan_revision,
    ):
        return None
    operation = _operation_row(db, attempts[-1].operation_id)
    if (
        operation is None
        or operation.status != "succeeded"
        or operation.project_id != task.project_id
        or operation.conversation_id != task.conversation_id
        or operation.result_json is None
        or operation.result_digest is None
    ):
        return None
    binding = db.query(TaskRunBinding).filter_by(run_id=operation.run_id).one_or_none()
    if (binding is None and operation.run_id != task.run_id) or (
        binding is not None and binding.task_id != task_id
    ):
        return None
    if _published_rows(db, operation):
        return None
    try:
        output_ids = json.loads(operation.output_artifact_ids or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(output_ids, list) or output_ids != []:
        return None
    try:
        definition = get_tool_definition_by_id(operation.capability_id)
    except LookupError:
        return None
    if definition.artifact_kind is not None or definition.handler_result_model is not None:
        return None
    data = operation.result_json.encode("utf-8")
    if (
        hashlib.sha256(data).hexdigest() != operation.result_digest
        or len(data) > settings.artifact_upload_max_bytes
    ):
        return None
    return operation.id, data, operation.result_digest


def _published_evidence(
    db,
    *,
    task: TaskRecord,
    task_id: UUID,
    step_id: str,
) -> dict[UUID, bytes]:
    """Bytes the step's latest succeeded attempt published, or nothing at all.

    A failed, skipped or missing attempt publishes no evidence: the operation
    rows and provenance checks below are never reached, so neither a failed
    dependency's real failure-diagnostic artifacts nor a skipped step's
    planned outputs can bind into a dependent criterion.
    """
    attempts = _step_attempts(db, task_id, step_id)
    if not attempts or attempts[-1].status != "succeeded":
        return {}
    operation = _operation_row(db, attempts[-1].operation_id)
    if (
        operation is None
        or operation.status != "succeeded"
        or operation.project_id != task.project_id
        or operation.conversation_id != task.conversation_id
    ):
        return {}
    evidence: dict[UUID, bytes] = {}
    for row in _published_rows(db, operation):
        if not _artifact_covers(row, operation):
            continue
        data = _stored_bytes(row)
        if data is not None:
            evidence[row.id] = data
    return evidence


def _skipped_steps(task: TaskRecord) -> set[str]:
    """The durable skip state this task carries (a resolved user-skip)."""
    try:
        skipped = json.loads(task.skipped_steps_json)
    except (TypeError, ValueError):
        raise VerificationError(
            "state_corrupt", "the durable skip state is not readable"
        ) from None
    return {str(step) for step in skipped} if isinstance(skipped, list) else set()


def _verified_steps(task: TaskRecord) -> set[str]:
    """The steps this task's durable ledger currently carries a passing verdict for.

    A verdict is current only while the plan revision that produced it is
    current: the ledger keeps the list on the task row and a revision that
    invalidated a step drops it, so a producer whose verdict was dropped
    contributes nothing to a dependent.
    """

    try:
        verified = json.loads(task.verified_steps_json)
    except (TypeError, ValueError):
        raise VerificationError(
            "state_corrupt", "the durable verified-step state is not readable"
        ) from None
    return {str(step) for step in verified} if isinstance(verified, list) else set()


def _stable_step_across_revisions(
    db,
    *,
    task_id: UUID,
    step_id: str,
    from_revision: int,
    to_revision: int,
) -> bool:
    """Whether one step's canonical bytes are identical across two revisions.

    A revision preserves stable executed step IDs and their immutable
    canonical bytes; it only rewrites the steps it actually changed. So the
    question this door asks is durable: read the plan rows of both revisions
    and compare exactly the step's own canonical bytes. A missing or corrupt
    row answers ``False`` - coverage is never assumed from a record the
    ledger cannot show.
    """

    def step_bytes(revision: int) -> str | None:
        row = (
            db.query(TaskPlanRecord)
            .filter(
                TaskPlanRecord.task_id == task_id,
                TaskPlanRecord.revision == revision,
            )
            .one_or_none()
        )
        if row is None:
            return None
        try:
            plan = parse_canonical_plan(row.plan_json)
        except (ValueError, TypeError):
            return None
        step = next((item for item in plan.steps if item.id == step_id), None)
        if step is None:
            return None
        return canonical_plan_bytes(step).decode("utf-8")

    current = step_bytes(to_revision)
    origin = step_bytes(from_revision)
    return current is not None and origin is not None and current == origin


def _producer_alias(
    db,
    *,
    task,
    task_id: UUID,
    producer_id: str,
    plan_revision: int,
    verified: set[str],
    skipped: set[str],
    require_verified: bool = True,
    declared_aliases: tuple[str, ...] = (),
) -> dict[str, UUID]:
    """Map one producer's published aliases to artifacts - only once verified.

    Success alone is not coverage: a producer whose latest attempt merely
    succeeded, with no current passing verdict for itself, exposes nothing.
    The producer must carry a durable verdict at this plan revision, its
    latest attempt must really have succeeded at that same revision, and it
    must not have been skipped; its published rows then revalidate scope and
    bytes. A failed, skipped, unverified or verdict-invalidated producer maps
    to nothing, so a dependent criterion stays ``needs_input``.

    ``require_verified`` is False only for the step being verified itself: its
    own published output is the evidence its verdict is about, and demanding
    that verdict before evaluating it would be circular.
    """
    if producer_id in skipped:
        return {}
    if require_verified and producer_id not in verified:
        return {}
    attempts = _step_attempts(db, task_id, producer_id)
    if not attempts or attempts[-1].status != "succeeded":
        return {}
    # A verdict stays current across a later revision when the step it covers
    # is UNAFFECTED by it: a revision preserves stable executed step IDs and
    # their immutable canonical bytes, so a producer whose step bytes are
    # identical in the revision that made the attempt and in the current plan
    # still carries its passing verdict. Only a step the revision changed -
    # or a producer whose verdict was dropped from the ledger - loses
    # coverage here; refusing every older-revision attempt outright would
    # hide a verified output a later revision never touched.
    if attempts[-1].plan_revision != plan_revision and not _stable_step_across_revisions(
        db,
        task_id=task_id,
        step_id=producer_id,
        from_revision=attempts[-1].plan_revision,
        to_revision=plan_revision,
    ):
        return {}
    operation = _operation_row(db, attempts[-1].operation_id)
    if (
        operation is None
        or operation.status != "succeeded"
        or operation.project_id != task.project_id
        or operation.conversation_id != task.conversation_id
    ):
        return {}
    aliases: dict[str, UUID] = {}
    valid_rows = []
    for row in _published_rows(db, operation):
        if not _artifact_covers(row, operation):
            continue
        data = _stored_bytes(row)
        if data is not None:
            valid_rows.append(row)
            if row.display_name:
                aliases[row.display_name] = row.id
    if len(valid_rows) == 1 and len(declared_aliases) == 1 and declared_aliases[0]:
        aliases.setdefault(declared_aliases[0], valid_rows[0].id)
    return aliases


def resolve_step_outputs(
    db,
    *,
    task: TaskRecord,
    task_id: UUID,
    plan: TaskPlanV2 | TaskPlanV3,
    step,
    skipped: set[str],
    verified: set[str],
    pool: dict[UUID, bytes],
) -> dict:
    """Resolve a step's declared inputs and criterion selectors into evidence.

    Returns ``{"evidence": {artifact_id: bytes}, "selectors": {(step_id, alias):
    artifact_id}}``. An admitted upload is read from storage; a producer's
    published alias resolves only once that producer carries a current passing
    verdict at this plan revision. A selector that resolves to nothing stays
    absent, so a dependent criterion that depends on it stays ``needs_input``
    rather than passing on a guess.
    """
    evidence: dict[UUID, bytes] = {}
    selectors: dict[tuple[str, str], UUID] = {}

    declared_by_step = {
        plan_step.id: tuple(getattr(plan_step, "output_aliases", ()) or ())
        for plan_step in plan.steps
    }

    def _alias_map(producer_id: str, *, require_verified: bool = True) -> dict[str, UUID]:
        return _producer_alias(
            db,
            task=task,
            task_id=task_id,
            producer_id=producer_id,
            plan_revision=plan.revision,
            verified=verified,
            skipped=skipped,
            require_verified=require_verified,
            declared_aliases=declared_by_step.get(producer_id, ()),
        )

    # The step's own published aliases (a criterion may cite its own output).
    # Its own verdict is the one being decided now, so demanding it before
    # evaluating it would be circular: the step's own bytes are evidence for
    # its own verdict without that verdict.
    own = _alias_map(step.id, require_verified=False)
    for alias, artifact_id in own.items():
        selectors[(step.id, alias)] = artifact_id
    # Each declared dependency's published aliases.
    for dependency in step.dependencies:
        for alias, artifact_id in _alias_map(dependency).items():
            selectors[(dependency, alias)] = artifact_id

    # Declared artifact inputs (an admitted upload) are read from storage; a
    # declared step_output input resolves only through a producer that really
    # succeeded and was verified.
    for binding in step.input_bindings:
        if binding.kind == "artifact" and binding.ref is not None:
            row = db.get(Artifact, binding.ref)
            if row is not None:
                data = _stored_bytes(row)
                if data is not None:
                    evidence[row.id] = data
        elif binding.kind == "step_output" and binding.selector is not None:
            artifact_id = _alias_map(binding.selector.step_id).get(binding.selector.alias)
            if artifact_id is not None:
                selectors[(binding.selector.step_id, binding.selector.alias)] = artifact_id

    # A criterion never reaches storage on its own: the only bytes that enter
    # the pool are the step's own published rows, a dependency that really
    # succeeded and was verified, the inputs the step itself declared and the
    # selectors those inputs resolved through - so a failed, skipped or
    # unverified producer leaves its dependent criterion ``needs_input``
    # rather than evaluating bytes it was never entitled to read.
    for (_producer, alias), artifact_id in selectors.items():
        if artifact_id not in pool and artifact_id not in evidence:
            row = db.get(Artifact, artifact_id)
            if row is not None:
                data = _stored_bytes(row)
                if data is not None:
                    evidence[artifact_id] = data

    return {"evidence": evidence, "selectors": selectors}


def _operation_matches_task(db, *, operation, task: TaskRecord, task_id: UUID) -> bool:
    if (
        operation is None
        or operation.project_id != task.project_id
        or operation.conversation_id != task.conversation_id
    ):
        return False
    op_binding = db.query(TaskRunBinding).filter_by(run_id=operation.run_id).one_or_none()
    return (op_binding is None and operation.run_id == task.run_id) or (
        op_binding is not None and op_binding.task_id == task_id
    )


def _outcome_report(
    *,
    task_id: UUID,
    step_id: str,
    plan_revision: int,
    status: str,
    criterion_id: str,
    explanation: str,
    emit_outcome_on_fail: bool,
    evidence_refs: tuple[UUID, ...] = (),
) -> VerificationReportV2:
    outcomes = (
        (
            CriterionOutcomeV2(
                criterion_id=criterion_id,
                status=status,
                explanation=explanation[:1024],
                evidence_refs=evidence_refs[:16],
            ),
        )
        if status == "passed" or emit_outcome_on_fail
        else ()
    )
    return VerificationReportV2(
        task_id=task_id,
        step_id=step_id,
        plan_revision=plan_revision,
        status=status,
        outcomes=outcomes,
        evidence_refs=evidence_refs[:32],
        explanation=explanation[:2048],
    )


def _verify_operation_step(
    db,
    *,
    task: TaskRecord,
    task_id: UUID,
    plan: TaskPlanV2 | TaskPlanV3,
    step,
    descriptor: CapabilityDescriptor | None,
    skipped: set[str],
    evidence_pool: dict[UUID, bytes],
) -> VerificationReportV2:
    """Verify a step with no completion_criteria via descriptor.verification_mode."""
    mode = descriptor.verification_mode if descriptor is not None else "artifact_criteria"
    emit_outcome_on_fail = mode in ("execution_outcome", "observation_schema")
    criterion_id = (
        mode if emit_outcome_on_fail else f"{step.id}-execution"[:64]
    )

    def _reply(
        status: str, explanation: str, *, evidence_refs: tuple[UUID, ...] = ()
    ) -> VerificationReportV2:
        return _outcome_report(
            task_id=task_id,
            step_id=step.id,
            plan_revision=plan.revision,
            status=status,
            criterion_id=criterion_id,
            explanation=explanation,
            emit_outcome_on_fail=emit_outcome_on_fail,
            evidence_refs=evidence_refs,
        )

    if step.id in skipped:
        return _reply(
            "needs_input",
            f"Step {step.id} was skipped and has no verified operation covering it.",
        )
    if step.capability is not None and descriptor is None:
        return _reply(
            "needs_input",
            f"Step {step.id} references an unregistered capability ({step.capability.id}).",
        )

    attempts = _step_attempts(db, task_id, step.id)
    latest = attempts[-1] if attempts else None
    if latest is None:
        return _reply(
            "needs_input",
            f"Step {step.id} declares no completion criteria and has no succeeded operation covering it.",
        )
    if latest.status != "succeeded":
        if latest.status == "failed":
            return _reply(
                "failed",
                f"Step {step.id} declares no completion criteria and its latest attempt failed.",
            )
        return _reply(
            "needs_input",
            f"Step {step.id} declares no completion criteria and has no succeeded operation covering it.",
        )
    if latest.plan_revision != plan.revision and not _stable_step_across_revisions(
        db,
        task_id=task_id,
        step_id=step.id,
        from_revision=latest.plan_revision,
        to_revision=plan.revision,
    ):
        return _reply(
            "needs_input",
            f"Step {step.id}'s latest attempt belongs to plan revision {latest.plan_revision}, not current revision {plan.revision}.",
        )

    operation = _operation_row(db, latest.operation_id)
    if not _operation_matches_task(db, operation=operation, task=task, task_id=task_id):
        return _reply(
            "needs_input",
            f"Step {step.id} declares no completion criteria and has no operation in this task scope to verify against.",
        )
    if step.capability is not None and operation.capability_id != step.capability.id:
        return _reply(
            "needs_input",
            f"Step {step.id}'s committed operation capability does not match the planned capability.",
        )
    if operation.status != "succeeded":
        status = "failed" if operation.status == "failed" else "needs_input"
        return _reply(
            status,
            f"Step {step.id}'s committed operation status is {operation.status}, not succeeded.",
        )

    try:
        declared_ids = [
            UUID(str(item))
            for item in json.loads(operation.output_artifact_ids or "")
        ]
    except (TypeError, ValueError):
        declared_ids = None
    if declared_ids is None or not all(ref in evidence_pool for ref in declared_ids):
        return _reply(
            "needs_input",
            f"Step {step.id} declares no completion criteria and its declared outputs are not all published.",
        )
    cited = tuple(dict.fromkeys(declared_ids)) if declared_ids else (operation.id,)

    if mode == "observation_schema" and descriptor is not None and descriptor.output_schema:
        if operation.result_json is None or operation.result_digest is None:
            return _reply(
                "needs_input",
                f"Step {step.id} has no committed observation payload to validate against output_schema.",
            )
        data = operation.result_json.encode("utf-8")
        if (
            hashlib.sha256(data).hexdigest() != operation.result_digest
            or len(data) > settings.artifact_upload_max_bytes
        ):
            return _reply(
                "needs_input",
                f"Step {step.id}'s committed observation failed digest or size verification.",
            )
        valid, detail = validate_observation_bytes(data, descriptor.output_schema)
        if not valid:
            return _reply(
                "failed",
                f"Step {step.id} observation failed output_schema validation: {detail}",
                evidence_refs=cited,
            )

    explanation = (
        f"Step {step.id} ran to success and its committed observation satisfied output_schema."
        if mode == "observation_schema"
        else (
            f"Step {step.id} ran to success under execution_outcome verification."
            if mode == "execution_outcome"
            else f"Step {step.id} is covered: its operation ran to success and published every output the plan declared."
        )
    )
    return _reply("passed", explanation, evidence_refs=cited)


def verify_step_v6(
    db,
    *,
    claim: Claim,
    task_id: UUID,
    step_id: str,
) -> VerificationReportV2:
    """One v6 step's per-criterion verdict, or the gap that keeps it unverified.

    Every criterion of the step's plan entry is evaluated against evidence
    the backend resolved from published rows only: the step's own
    operation's rows plus each dependency's rows - the latter only if that
    dependency's latest attempt really succeeded and it was not skipped.
    A cited binding that resolves to nothing makes its criterion outcome
    ``needs_input``; ``evaluate_criterion`` decides the rest, and the report
    can only claim ``passed`` when every recorded outcome passed.
    """
    if not isinstance(claim, Claim):
        raise VerificationError(
            "claim_invalid", "a worker claim is required to verify a v6 step"
        )
    task = db.get(TaskRecord, task_id)
    if task is None:
        raise VerificationError("task_unknown", "the task does not exist in this scope")
    if task.graph_version != 6:
        raise VerificationError(
            "graph_version", "v6 verification applies to v6 tasks only"
        )
    if claim.user_id is None or claim.user_id != task.initiator_id:
        raise VerificationError(
            "claim_scope", "the claim does not belong to the task's initiator"
        )
    binding = db.query(TaskRunBinding).filter_by(run_id=claim.run_id).one_or_none()
    if (binding is None and task.run_id != claim.run_id) or (
        binding is not None and binding.task_id != task_id
    ):
        raise VerificationError(
            "claim_task_mismatch", "the claimed run does not belong to this task"
        )

    row = (
        db.query(TaskPlanRecord)
        .filter(
            TaskPlanRecord.task_id == task_id,
            TaskPlanRecord.revision == task.current_revision,
        )
        .one_or_none()
    )
    if row is None:
        raise VerificationError(
            "plan_missing", "the task has no current plan revision to verify"
        )
    try:
        plan = parse_canonical_plan(row.plan_json)
    except (ValueError, TypeError) as exc:
        raise VerificationError(
            "plan_invalid", "the stored plan is not a valid v6 plan"
        ) from exc
    if (
        plan.revision != row.revision
        or row.digest
        != hashlib.sha256(row.plan_json.encode("utf-8")).hexdigest()
    ):
        raise VerificationError(
            "state_corrupt",
            "the stored plan identity does not match its digest",
        )
    step = next((item for item in plan.steps if item.id == step_id), None)
    if step is None:
        raise VerificationError(
            "step_unknown", "the step does not belong to the current plan"
        )

    descriptor: CapabilityDescriptor | None = None
    if step.capability is not None:
        try:
            descriptor = get_tool_definition_by_id(step.capability.id).to_descriptor()
        except LookupError:
            descriptor = None

    skipped = _skipped_steps(task)
    verified = _verified_steps(task)
    evidence_pool: dict[UUID, bytes] = {}
    if step_id not in skipped:
        evidence_pool.update(
            _published_evidence(db, task=task, task_id=task_id, step_id=step_id)
        )
        for dependency in step.dependencies:
            # A dependency contributes only what its own verified verdict
            # covers: an unverified producer's bytes never stand in for
            # coverage this task never established.
            if dependency not in skipped and dependency in verified:
                evidence_pool.update(
                    _published_evidence(
                        db, task=task, task_id=task_id, step_id=dependency
                    )
                )

    # Widen the pool with the step's declared verified inputs: an admitted
    # upload the backend reads from storage, and a producer's published output
    # resolved through its :class:`StepOutputRef` selector - the latter only
    # once that producer carries a current passing verdict. Nothing is invented:
    # an unverified producer resolves to nothing, so a dependent stays
    # unverified.
    resolved = resolve_step_outputs(
        db,
        task=task,
        task_id=task_id,
        plan=plan,
        step=step,
        skipped=skipped,
        verified=verified,
        pool=evidence_pool,
    )
    evidence_pool.update(resolved["evidence"])
    selector_ids = resolved["selectors"]

    # An observation-only capability publishes no artifact rows: its committed
    # payload lives on the operation row, with the digest the publisher recorded
    # there and mirrored onto the attempt. A criterion that cites the step's
    # declared output alias resolves to THAT payload under the operation's own
    # identity - the provenance the product recorded - and the digest the
    # binding carries is the recorded one, so ``_bound_bytes`` rehashes the
    # stored payload and a tampered or missing one fails closed. A step that
    # published artifacts keeps using those rows and never reaches here.
    observation = (
        _committed_observation(
            db,
            task=task,
            task_id=task_id,
            step_id=step_id,
            plan_revision=plan.revision,
            skipped=skipped,
        )
        if step_id not in skipped
        else None
    )

    if not step.completion_criteria:
        return _verify_operation_step(
            db,
            task=task,
            task_id=task_id,
            plan=plan,
            step=step,
            descriptor=descriptor,
            skipped=skipped,
            evidence_pool=evidence_pool,
        )

    outcomes = []
    for criterion in step.completion_criteria:
        bindings = []
        for binding in criterion.evidence_bindings:
            if binding.kind == "step_output" and binding.selector is not None:
                artifact_id = selector_ids.get((binding.selector.step_id, binding.selector.alias))
                if artifact_id is not None and artifact_id in evidence_pool:
                    bindings.append(
                        EvidenceBinding(
                            kind="artifact",
                            ref=artifact_id,
                            expected_sha256=hashlib.sha256(evidence_pool[artifact_id]).hexdigest(),
                        )
                    )
                elif (
                    observation is not None
                    and binding.selector.step_id == step_id
                    and binding.selector.alias in step.output_aliases
                ):
                    payload_id, payload, payload_digest = observation
                    evidence_pool[payload_id] = payload
                    bindings.append(
                        EvidenceBinding(
                            kind="operation",
                            ref=payload_id,
                            expected_sha256=payload_digest,
                        )
                    )
                else:
                    bindings.append(binding)
            else:
                bindings.append(binding)
        resolved_criterion = criterion.model_copy(
            update={"evidence_bindings": tuple(bindings)}
        )
        outcomes.append(
            evaluate_criterion(
                resolved_criterion,
                evidence={
                    binding.ref: evidence_pool[binding.ref]
                    for binding in resolved_criterion.evidence_bindings
                    if binding.ref is not None and binding.ref in evidence_pool
                },
            )
        )

    required = [
        result
        for result, criterion in zip(outcomes, step.completion_criteria)
        if criterion.required
    ]
    if not step.completion_criteria or not required:
        # A step with no required criterion is never covered by its verdict: an
        # optional check that happens to pass cannot stand in for a required one.
        status = "needs_input"
    elif any(result.status == "failed" for result in required):
        status = "failed"
    elif all(result.status == "passed" for result in required):
        status = "passed"
    else:
        status = "needs_input"

    cited = tuple(
        dict.fromkeys(
            ref for result in outcomes for ref in result.evidence_refs
        )
    )[:32]
    explanation = (
        f"Step {step_id} is covered: every recorded criterion outcome passed "
        "against the evidence cited below."
        if status == "passed"
        else (
            f"Step {step_id} declares no completion criteria to verify."
            if not outcomes
            else (
                f"Step {step_id} has a failed criterion outcome: the records "
                "contradict the criterion."
                if status == "failed"
                else (
                    f"Step {step_id} is not verified: at least one criterion "
                    "outcome is unresolved (missing, unsupported or "
                    "unjudgeable evidence)."
                )
            )
        )
    )
    return VerificationReportV2(
        task_id=task_id,
        step_id=step_id,
        plan_revision=plan.revision,
        status=status,
        outcomes=tuple(
            CriterionOutcomeV2(
                criterion_id=result.criterion_id,
                status=result.status,
                explanation=result.explanation,
                evidence_refs=result.evidence_refs,
            )
            for result in outcomes
        ),
        evidence_refs=cited,
        explanation=explanation,
    )
