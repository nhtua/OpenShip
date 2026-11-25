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
