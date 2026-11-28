"""The one citation catalog every v6 stage shares: scoped resolution, not guesses.

These are the unit doors over Task 2's catalog: the tokens a stage prompt
renders are exactly the tokens the validator admits, metadata-only visibility
is never proof of inspection, capability names are not evidence, foreign or
changed-digest tokens refuse, and duplicate names keep distinct digests. The
connected lanes own the real-row journeys; this module owns the catalog door
itself, so a drift here is caught without a worker.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef
from src.openship.providers.errors import ProviderError
from src.openship.runs.sessions.evidence import (
    EvidenceCatalog,
    EvidenceRef,
    EvidenceReferenceError,
    _catalog_digest,
    render_stage_prompt,
)
from src.openship.runs.tasks.contracts import TaskAttempt, TaskContext, TaskProgress
from src.openship.runs.tasks.inference import (
    evidence_only_assessment,
    validate_plan_draft,
)
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.sandboxes.profile_schema import catalog_digest
from src.openship.sandboxes.profiles import runtime_catalog


def _catalog(*refs):
    """One catalog over the given records, digest computed by the door itself."""

    message_refs = tuple(ref for ref in refs if ref.kind == "message")
    artifact_refs = tuple(ref for ref in refs if ref.kind == "artifact")
    result_refs = tuple(ref for ref in refs if ref.kind in ("operation", "report"))
    payload = {
        "session_id": uuid4(),
        "run_id": uuid4(),
        "admitted_message_ids": tuple(ref.id for ref in message_refs),
        "message_refs": message_refs,
        "artifact_refs": artifact_refs,
        "result_refs": result_refs,
    }
    return EvidenceCatalog(**payload, digest=_catalog_digest(payload))


def _python_ref():
    matches = [item for item in list_capability_manifests() if item.id == "python_execute"]
    assert matches, "python_execute is production-registered"
    manifest = matches[0]
    return CapabilityRef(
        id=manifest.id, version=manifest.version, manifest_digest=manifest.manifest_digest
    )


def _snapshot(*, original_intent):
    """One synthetic admitted snapshot for the validator unit doors."""

    from src.openship.capabilities.catalog import load_aws_read_catalog

    profile_catalog = runtime_catalog()
    aws_catalog = load_aws_read_catalog()
    return ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=uuid4(),
        session_epoch=1,
        input_frontier=1,
        allowed_capabilities=(_python_ref(),),
        selected_artifacts=(),
        connector_refs=(),
        credential_binding_refs=(),
        admitted_context_message_ids=(),
        conversation_artifacts=(),
        preferred_search_kind=None,
        aws_read_catalog_digest=aws_catalog.digest,
        profile_catalog=profile_catalog,
        profile_catalog_digest=catalog_digest(profile_catalog),
        task_context=TaskContext(
            root_run_id=uuid4(),
            project_id=uuid4(),
            conversation_id=uuid4(),
            initiator_id=uuid4(),
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent=original_intent,
        ),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=8,
            max_tool_calls=16,
            max_model_turns=16,
            max_generation_attempts=16,
            max_output_tokens=48_000,
        ),
    )


def test_prior_artifact_prompt_token_validates_in_same_catalog():
    """The chart token a stage prompt renders is the token its validator admits.

    A prior task's published chart is admitted as conversation context: the
    stage sees it once, cites it once, and the same catalog resolves the
    citation - no second list a stage could drift against.
    """

    chart = EvidenceRef(
        kind="artifact",
        id=uuid4(),
        sha256=hashlib.sha256(b"chart-bytes").hexdigest(),
        size_bytes=10,
        media_type="image/png",
        display_name="wages-chart.png",
        availability="inspected",
    )
    message = EvidenceRef(
        kind="message", id=uuid4(), text="What does the X axis represent?"
    )
    catalog = _catalog(message, chart)
    rendered = render_stage_prompt(
        catalog, purpose="answer the admitted question"
    ).citation_tokens
    assert rendered == tuple(ref.token for ref in catalog.refs)
    assert frozenset(rendered) == frozenset(ref.token for ref in catalog.refs)
    chart_token = chart.token
    assert chart_token in rendered
    resolved = catalog.require(chart_token)
    assert resolved.id == chart.id and resolved.sha256 == chart.sha256


def test_metadata_is_not_inspection():
    """Citing a chart's existence is not proof its bytes were inspected."""

    chart = EvidenceRef(
        kind="artifact",
        id=uuid4(),
        sha256=hashlib.sha256(b"chart-bytes").hexdigest(),
        size_bytes=10,
        media_type="image/png",
        display_name="wages-chart.png",
        availability="metadata",
    )
    catalog = _catalog(chart)
    token = chart.token
    assert catalog.require(token).availability == "metadata"
    with pytest.raises(EvidenceReferenceError):
        catalog.require(token, inspected=True)
    # The same door admits an inspected record when the bytes really were read.
    read = chart.model_copy(update={"availability": "inspected"})
    assert _catalog(read).require(read.token, inspected=True).availability == "inspected"


def test_capability_name_is_not_evidence():
    """A capability name is a choice, never a citation the catalog admits."""

    chart = EvidenceRef(
        kind="artifact",
        id=uuid4(),
        sha256=hashlib.sha256(b"chart-bytes").hexdigest(),
        availability="inspected",
    )
    catalog = _catalog(chart)
    for not_evidence in ("python_execute", "brave_web_search", str(chart.id)):
        with pytest.raises(EvidenceReferenceError):
            catalog.require(not_evidence)


def test_foreign_or_changed_digest_token_is_refused():
    """A token from another catalog, or one whose digest drifted, refuses."""

    admitted = EvidenceRef(
        kind="artifact",
        id=uuid4(),
        sha256=hashlib.sha256(b"stored").hexdigest(),
        availability="inspected",
    )
    catalog = _catalog(admitted)
    foreign = f"artifact:{uuid4()}:{admitted.sha256}"
    changed = f"artifact:{admitted.id}:{hashlib.sha256(b'changed').hexdigest()}"
    for refused_token in (foreign, changed):
        with pytest.raises(EvidenceReferenceError):
            catalog.require(refused_token)


def test_complete_tool_pairs_survive_end_and_provider_change():
    """Every saved call has its result, paired only within its own origin.

    Two episodes reuse the same provider call IDs; the pairing stays origin-
    qualified, so a restarted worker or a changed provider never aliases a
    call into another run's turn.
    """

    from src.openship.providers.contracts import ChatMessage
    from src.openship.runs.transcript import RunTranscriptEntry, paired_call_map

    def _entry(ordinal, turn, message, **internal):
        return RunTranscriptEntry(
            ordinal=ordinal,
            model_turn_ordinal=turn,
            created_at=datetime.fromtimestamp(0, tz=UTC),
            message=message,
            **internal,
        )

    first_run, second_run = uuid4(), uuid4()
    call = {"name": "python_execute", "arguments": {"source": "print(1)"}}
    first = (
        _entry(
            0,
            0,
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[call | {"provider_call_id": "call-1"}],
            ),
            logical_call_ids=("model:0:call:0",),
        ),
        _entry(
            1,
            0,
            ChatMessage(
                role="tool",
                name="python_execute",
                content='{"ok": true}',
                tool_call_id="call-1",
            ),
            logical_call_id="model:0:call:0",
        ),
    )
    # The resumed episode reuses the provider call ID with fresh identities.
    second = (
        _entry(
            0,
            0,
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[call | {"provider_call_id": "call-1"}],
            ),
            logical_call_ids=("model:0:call:0",),
        ),
        _entry(
            1,
            0,
            ChatMessage(
                role="tool",
                name="python_execute",
                content='{"ok": true}',
                tool_call_id="call-1",
            ),
            logical_call_id="model:0:call:0",
        ),
    )
    pairs = paired_call_map(((first_run, first), (second_run, second)))
    # One pair per origin: the reused provider call ID never aliases across
    # runs, and each pair carries its own run-qualified logical identity.
    assert len(pairs) == 2
    assert {key[0] for key in pairs} == {first_run, second_run}
    logical = {value[0] for value in pairs.values()}
    assert len(logical) == 2
    assert all(value[2] for value in pairs.values())
    call_ids = {
        item.logical_call_ids[0] for item in (*first, *second) if item.logical_call_ids
    }
    result_ids = {item.logical_call_id for item in (*first, *second) if item.logical_call_id}
    assert call_ids == result_ids


def test_duplicate_names_bind_distinct_artifact_digests():
    """Two admitted uploads sharing a name keep their distinct digests.

    The catalog carries both identities exactly; a plan that names the shared
    name is refused by the planning door, never paired by position.
    """

    first = EvidenceRef(
        kind="artifact",
        id=uuid4(),
        sha256=hashlib.sha256(b"first").hexdigest(),
        display_name="data.csv",
        availability="inspected",
    )
    second = EvidenceRef(
        kind="artifact",
        id=uuid4(),
        sha256=hashlib.sha256(b"second").hexdigest(),
        display_name="data.csv",
        availability="inspected",
    )
    catalog = _catalog(first, second)
    assert len(catalog.artifact_refs) == 2
    assert {ref.token for ref in catalog.artifact_refs} == {first.token, second.token}
    assert catalog.require(first.token).id == first.id
    assert catalog.require(second.token).id == second.id

    execution = _snapshot(original_intent="Read data.csv")
    with pytest.raises(ProviderError):
        validate_plan_draft(
            {
                "goal": "Read data.csv",
                "summary": "Read the admitted data.",
                "constraints": [],
                "steps": [
                    {
                        "id": "read",
                        "title": "Read the data",
                        "capability": None,
                        "input_names": ["data.csv"],
                        "output_aliases": [],
                        "reviewed_checks": [],
                    }
                ],
            },
            task_id=uuid4(),
            revision=1,
            execution=execution,
            catalog=catalog,
        )


def test_evidence_only_assessment_never_claims_executable_work():
    """The durable-evidence fallback is a blocker, never a defaulted task."""

    diagnosis = TaskProgress(
        current_revision=1,
        status="running",
        step_ids=("inspect",),
        attempts=(TaskAttempt(step_id="inspect", attempt=1, status="interrupted"),),
        last_disposition="uncertain",
    )
    fallback = evidence_only_assessment(diagnosis, ())
    assert fallback.classification == "blocked"
    assert fallback.recommended_recovery_action is None
    assert fallback.failure == "uncertain"


def test_report_evidence_ref_requires_sha256():
    """A report citation without a stored digest is rejected just like an artifact."""

    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        EvidenceRef(kind="report", id=uuid4())


def test_resolve_catalog_pointers_refuses_foreign_selected_and_conversation_artifacts(tmp_path):
    """Foreign selected or conversation artifacts are refused even if ready and digest-matching."""

    from src.openship.artifacts.models import Artifact
    from src.openship.auth.models import User
    from src.openship.chat.models import Conversation, Message
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.evidence import resolve_catalog_pointers
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.contracts import ConversationArtifact
    from src.openship.workspace.models import Project
    from tests.conftest import TestSessionLocal

    body = b"foreign-bytes"
    sha = hashlib.sha256(body).hexdigest()
    foreign_art_id = uuid4()

    with TestSessionLocal() as db:
        suffix = uuid4().hex[:8]
        user = User(username=f"ev_{suffix}", email=f"ev_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conv_a = Conversation(user_id=user.id, project_id=project.id, title="a")
        conv_b = Conversation(user_id=user.id, project_id=project.id, title="b")
        db.add_all([conv_a, conv_b])
        db.flush()
        sess = ConversationSession(
            id=uuid4(),
            conversation_id=conv_a.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=2,
            status="idle",
            input_frontier=0,
        )
        db.add(sess)
        db.flush()
        run = Run(
            conversation_id=conv_a.id,
            project_id=project.id,
            session_id=sess.id,
            graph_thread_id=str(sess.id),
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
            attempt=1,
            execution_configuration="{}",
        )
        db.add(run)
        db.flush()
        msg = Message(
            conversation_id=conv_a.id,
            run_id=run.id,
            role="user",
            content="inspect",
        )
        db.add(msg)
        foreign_art = Artifact(
            id=foreign_art_id,
            conversation_id=conv_b.id,
            project_id=project.id,
            kind="upload",
            media_type="text/plain",
            display_name="secret.txt",
            size_bytes=len(body),
            sha256=sha,
            relative_storage_key=f"{foreign_art_id}/content",
            status="ready",
            source="upload",
        )
        db.add(foreign_art)
        db.commit()

        from src.openship.capabilities.contracts import ArtifactRef as CapArtifactRef

        base_exec = _snapshot(original_intent="inspect")
        selected_exec = base_exec.model_copy(
            update={
                "selected_artifacts": (
                    CapArtifactRef(
                        id=foreign_art_id,
                        sha256=sha,
                        size_bytes=len(body),
                        media_type="text/plain",
                    ),
                )
            }
        )
        with pytest.raises(EvidenceReferenceError, match="admitted_artifact_unreadable"):
            resolve_catalog_pointers(
                db, session_id=sess.id, run_id=run.id, execution=selected_exec
            )

        conv_exec = base_exec.model_copy(
            update={
                "conversation_artifacts": (
                    ConversationArtifact(
                        id=foreign_art_id,
                        name="secret.txt",
                        media_type="text/plain",
                        size_bytes=len(body),
                        sha256=sha,
                    ),
                )
            }
        )
        with pytest.raises(EvidenceReferenceError, match="conversation_artifact_unreadable"):
            resolve_catalog_pointers(
                db, session_id=sess.id, run_id=run.id, execution=conv_exec
            )


def test_released_zero_sha_diagnostics_and_foreign_evidence_are_blocked():
    """Released/staging zero-sha diagnostics stay out of result_refs; foreign rows refuse."""

    from src.openship.artifacts.models import Artifact
    from src.openship.auth.models import User
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.chat.models import Conversation, Message
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.evidence import (
        build_stage_catalog,
        resolve_catalog_pointers,
        resolve_inspected_projection,
    )
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
    from src.openship.workspace.models import Project
    from tests.conftest import TestSessionLocal

    py_manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    zero_sha = "0" * 64
    empty_digest = hashlib.sha256(b"{}").hexdigest()

    with TestSessionLocal() as db:
        suffix = uuid4().hex[:8]
        user = User(username=f"ev2_{suffix}", email=f"ev2_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conv_a = Conversation(user_id=user.id, project_id=project.id, title="a")
        conv_b = Conversation(user_id=user.id, project_id=project.id, title="b")
        db.add_all([conv_a, conv_b])
        db.flush()
        sess = ConversationSession(
            id=uuid4(),
            conversation_id=conv_a.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=2,
            status="idle",
            input_frontier=0,
        )
        db.add(sess)
        db.flush()
        run_a = Run(
            conversation_id=conv_a.id,
            project_id=project.id,
            session_id=sess.id,
            graph_thread_id=str(sess.id),
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
            attempt=1,
            execution_configuration="{}",
        )
        db.add(run_a)
        db.flush()
        db.add(
            Message(
                conversation_id=conv_a.id,
                run_id=run_a.id,
                role="user",
                content="inspect",
            )
        )
        task = TaskRecord(
            run_id=run_a.id,
            project_id=project.id,
            conversation_id=conv_a.id,
            initiator_id=user.id,
            graph_version=6,
            status="running",
        )
        db.add(task)
        db.flush()

        # 1. Released diagnostic reservation (status="deleted", sha256="0"*64)
        #    and staging TaskStepAttempt diagnostic must never leak into result_refs.
        op_released = ToolOperation(
            id=uuid4(),
            project_id=project.id,
            conversation_id=conv_a.id,
            run_id=run_a.id,
            principal_id=user.id,
            logical_call_id="model:0:call:0",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="failed",
            error_code="python_exception",
            output_artifact_ids="[]",
        )
        op_staging = ToolOperation(
            id=uuid4(),
            project_id=project.id,
            conversation_id=conv_a.id,
            run_id=run_a.id,
            principal_id=user.id,
            logical_call_id="model:0:call:1",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="failed",
            error_code="python_exception",
            output_artifact_ids="[]",
        )
        db.add_all([op_released, op_staging])
        db.flush()

        released_diag = Artifact(
            id=uuid4(),
            conversation_id=conv_a.id,
            project_id=project.id,
            kind="cloud_observation",
            media_type="application/json",
            display_name=f"python-report-{op_released.id}.json",
            size_bytes=0,
            sha256=zero_sha,
            relative_storage_key=f"{uuid4()}/content",
            status="deleted",
            source="tool",
            request_key=str(uuid4()),
            originating_run_id=run_a.id,
            originating_operation_id=op_released.id,
        )
        staging_diag = Artifact(
            id=uuid4(),
            conversation_id=conv_a.id,
            project_id=project.id,
            kind="cloud_observation",
            media_type="application/json",
            display_name=f"python-report-{op_staging.id}.json",
            size_bytes=12,
            sha256=hashlib.sha256(b"uncommitted!").hexdigest(),
            relative_storage_key=f"{uuid4()}/content",
            status="staging",
            source="tool",
            request_key=str(uuid4()),
            originating_run_id=run_a.id,
            originating_operation_id=op_staging.id,
        )
        db.add_all([released_diag, staging_diag])
        db.flush()

        db.add_all(
            [
                TaskStepAttempt(
                    task_id=task.id,
                    run_id=run_a.id,
                    plan_revision=1,
                    step_id="step-released",
                    ordinal=1,
                    graph_version=6,
                    status="failed",
                    operation_id=op_released.id,
                    diagnostic_artifact_id=released_diag.id,
                    diagnostic_digest=zero_sha,
                ),
                TaskStepAttempt(
                    task_id=task.id,
                    run_id=run_a.id,
                    plan_revision=1,
                    step_id="step-staging",
                    ordinal=1,
                    graph_version=6,
                    status="failed",
                    operation_id=op_staging.id,
                    diagnostic_artifact_id=staging_diag.id,
                    diagnostic_digest=staging_diag.sha256,
                ),
            ]
        )
        db.commit()

        base_exec = _snapshot(original_intent="inspect")
        catalog = build_stage_catalog(
            db, session_id=sess.id, run_id=run_a.id, execution=base_exec
        )
        assert catalog.result_refs == ()

        # 2. Projection refuses foreign artifact/report/operation or drifted operation digest.
        foreign_sha = hashlib.sha256(b"foreign-secret").hexdigest()
        foreign_art = Artifact(
            id=uuid4(),
            conversation_id=conv_b.id,
            project_id=project.id,
            kind="upload",
            media_type="text/plain",
            display_name="foreign.txt",
            size_bytes=14,
            sha256=foreign_sha,
            relative_storage_key=f"{uuid4()}/content",
            status="ready",
            source="upload",
        )
        db.add(foreign_art)
        db.flush()

        foreign_ref = EvidenceRef(
            kind="artifact",
            id=foreign_art.id,
            sha256=foreign_sha,
            availability="metadata",
        )
        forged_art_payload = {
            "session_id": sess.id,
            "run_id": run_a.id,
            "admitted_message_ids": (),
            "message_refs": (),
            "artifact_refs": (foreign_ref,),
            "result_refs": (),
        }
        forged_art_catalog = EvidenceCatalog(
            **forged_art_payload, digest=_catalog_digest(forged_art_payload)
        )
        with pytest.raises(EvidenceReferenceError, match="inspected_evidence_drifted"):
            resolve_inspected_projection(db, forged_art_catalog)

        foreign_op = ToolOperation(
            id=uuid4(),
            project_id=project.id,
            conversation_id=conv_b.id,
            run_id=run_a.id,
            principal_id=user.id,
            logical_call_id="model:foreign:call:0",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="succeeded",
            result_json='{"secret":true}',
            result_digest=hashlib.sha256(b'{"secret":true}').hexdigest(),
            output_artifact_ids="[]",
        )
        db.add(foreign_op)
        db.flush()
        forged_op_payload = {
            "session_id": sess.id,
            "run_id": run_a.id,
            "admitted_message_ids": (),
            "message_refs": (),
            "artifact_refs": (),
            "result_refs": (
                EvidenceRef(
                    kind="operation",
                    id=foreign_op.id,
                    sha256=foreign_op.result_digest,
                    operation_id=foreign_op.id,
                    availability="metadata",
                ),
            ),
        }
        forged_op_catalog = EvidenceCatalog(
            **forged_op_payload, digest=_catalog_digest(forged_op_payload)
        )
        with pytest.raises(EvidenceReferenceError, match="inspected_evidence_drifted"):
            resolve_inspected_projection(db, forged_op_catalog)

        # 3. Foreign diagnostic attempt artifact is refused in resolve_catalog_pointers.
        op_foreign_diag = ToolOperation(
            id=uuid4(),
            project_id=project.id,
            conversation_id=conv_a.id,
            run_id=run_a.id,
            principal_id=user.id,
            logical_call_id="model:0:call:2",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="failed",
            error_code="python_exception",
            output_artifact_ids="[]",
        )
        db.add(op_foreign_diag)
        db.flush()
        foreign_attempt = TaskStepAttempt(
            task_id=task.id,
            run_id=run_a.id,
            plan_revision=1,
            step_id="step-foreign-diag",
            ordinal=1,
            graph_version=6,
            status="failed",
            operation_id=op_foreign_diag.id,
            diagnostic_artifact_id=foreign_art.id,
            diagnostic_digest=foreign_sha,
        )
        db.add(foreign_attempt)
        db.flush()
        with pytest.raises(EvidenceReferenceError, match="diagnostic_artifact_unreadable"):
            resolve_catalog_pointers(
                db, session_id=sess.id, run_id=run_a.id, execution=base_exec
            )
        db.rollback()

        # 4. Foreign output artifact on a succeeded ToolOperation is refused.
        op_foreign_out = ToolOperation(
            id=uuid4(),
            project_id=project.id,
            conversation_id=conv_a.id,
            run_id=run_a.id,
            principal_id=user.id,
            logical_call_id="model:0:call:3",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="succeeded",
            result_json='{"ok":true}',
            result_digest=hashlib.sha256(b'{"ok":true}').hexdigest(),
            output_artifact_ids=f'["{foreign_art.id}"]',
        )
        db.add(op_foreign_out)
        db.flush()
        with pytest.raises(EvidenceReferenceError, match="committed_result_unreadable"):
            resolve_catalog_pointers(
                db, session_id=sess.id, run_id=run_a.id, execution=base_exec
            )


def test_resolve_catalog_pointers_names_origin_message_for_a_successor():
    """A successor run carries no fresh primary message of its own: its episode
    continues through the origin's checkpoint, so the catalog door resolves the
    origin task's admitted message through the task lineage instead of refusing
    ``admitted_message_missing``."""
    from src.openship.auth.models import User
    from src.openship.chat.models import Conversation, Message
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.evidence import resolve_catalog_pointers
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.models import TaskRecord, TaskRunBinding
    from src.openship.workspace.models import Project
    from tests.conftest import TestSessionLocal

    with TestSessionLocal() as db:
        suffix = uuid4().hex[:8]
        user = User(
            username=f"ev6c_{suffix}",
            email=f"ev6c_{suffix}@test",
            password_hash="x",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="ep")
        db.add(conversation)
        db.flush()
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="idle",
        )
        db.add(session)
        db.flush()
        origin = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="timed_out",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        db.add(origin)
        db.flush()
        db.add(
            Message(
                conversation_id=conversation.id,
                run_id=origin.id,
                role="user",
                content="the origin turn",
            )
        )
        db.flush()
        task = TaskRecord(
            run_id=origin.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=6,
            status="waiting",
            fence=1,
        )
        db.add(task)
        db.flush()
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="queued",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        db.add(successor)
        db.flush()
        db.add(TaskRunBinding(task_id=task.id, run_id=successor.id))
        db.commit()

        admitted, selected, conversation_refs, result_refs = resolve_catalog_pointers(
            db,
            session_id=session.id,
            run_id=successor.id,
            execution=_snapshot(original_intent="continue the episode"),
        )
        assert [str(item.run_id) for item in admitted] == [str(origin.id)]
        assert admitted[0].content == "the origin turn"
        assert (selected, conversation_refs, result_refs) == ([], [], ())
