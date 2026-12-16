from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.openship.capabilities.catalog import (
    list_capability_manifests,
    resolve_capability,
)
from src.openship.capabilities.contracts import (
    CapabilityDescriptor,
    CapabilityIOTraits,
    CapabilityManifestV2,
    CapabilityRef,
    ConnectorRef,
    ExecutionConfig,
    ExecutionConfigV2,
    ProfileRequirement,
    ResourceBindingRef,
    SkillDescriptor,
    ToolFailureReportV1,
    canonical_digest,
    decode_capability_manifest,
    decode_execution_config,
    resolve_dispatch_surface,
)
from src.openship.capabilities.definitions import (
    ToolDefinitionEntry,
    get_tool_definition,
    get_tool_definition_by_id,
    implementation_digest_for,
    register_tool_definition,
    unregister_tool_definition,
)


class ArgumentsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    count: int = Field(ge=1, le=3)


class PublicResultModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    label: str
    result_id: uuid.UUID


def _manifest() -> CapabilityManifestV2:
    implementation_files = ("tests/execution/test_definition_registry.py",)
    fields: dict[str, Any] = {
        "schema_version": 2,
        "id": "registry_test_tool",
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(implementation_files),
        "description": "A bounded test registry tool.",
        "input_schema": ArgumentsModel.model_json_schema(),
        "output_schema": PublicResultModel.model_json_schema(),
        "effect": "read_only_local",
        "enablement_requirements": (),
        "limits": {"max_model_result_bytes": 1024},
        "outputs": (),
        "connector_kinds": (),
        "operations": (),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    return CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))


def test_registered_definition_supplies_validation_projection_and_model_description():
    manifest = _manifest()
    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="A bounded test registry tool.",
        argument_model=ArgumentsModel,
        result_model=PublicResultModel,
        handler=lambda arguments, _context, _control: arguments,
        implementation_files=("tests/execution/test_definition_registry.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["private_result_id"],
        },
    )
    register_tool_definition(entry)
    try:
        ref = CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        )
        resolved = resolve_capability(ref, frozenset({manifest.id}))
        definition = get_tool_definition(resolved)

        assert definition is entry
        assert definition.description == "A bounded test registry tool."
        assert definition.validate_arguments({"count": 2}) == ArgumentsModel(count=2)
        result_id = uuid.uuid4()
        assert definition.project_result(
            {"private_label": "safe", "private_result_id": str(result_id)}
        ) == {"label": "safe", "result_id": str(result_id)}
        with pytest.raises(ValidationError):
            definition.validate_arguments({"count": 4})
    finally:
        unregister_tool_definition(manifest.id)


def test_execution_config_decoder_preserves_v1_and_round_trips_v2_references():
    legacy = ExecutionConfig(graph_kind="tool", graph_version=1)
    assert decode_execution_config(legacy.model_dump_json()) == legacy

    connector = ConnectorRef(
        id=uuid.uuid4(),
        kind="aws",
        configuration_revision=3,
        visibility="global",
        credential_version_id=uuid.uuid4(),
    )
    binding = ResourceBindingRef(
        id=uuid.uuid4(),
        revision=4,
        connector_id=connector.id,
        connector_revision=connector.configuration_revision,
    )
    managed = ExecutionConfigV2(
        graph_kind="tool",
        graph_version=2,
        connector_refs=(connector,),
        resource_binding_refs=(binding,),
        selected_resource_binding_refs=(binding,),
        admitted_context_message_ids=(uuid.uuid4(),),
    )

    decoded = decode_execution_config(managed.model_dump_json())

    assert decoded == managed
    assert "secret" not in managed.model_dump_json().lower()

    secret_bearing = managed.model_dump(mode="json")
    secret_bearing["settings"] = {"credential": "must-not-be-stored"}
    with pytest.raises(ValidationError):
        ExecutionConfigV2.model_validate_json(json.dumps(secret_bearing))


def test_capability_manifest_decoder_preserves_v1_and_reads_connector_requirements():
    legacy = next(
        manifest
        for manifest in list_capability_manifests()
        if manifest.schema_version == 1
    )
    assert decode_capability_manifest(legacy.model_dump_json()) == legacy

    fields: dict[str, Any] = {
        "schema_version": 2,
        "id": "managed_test_tool",
        "version": "1.0.0",
        "implementation_digest": "2" * 64,
        "description": "A bounded managed test tool.",
        "input_schema": ArgumentsModel.model_json_schema(),
        "output_schema": PublicResultModel.model_json_schema(),
        "effect": "read_only_external",
        "enablement_requirements": ("connector",),
        "limits": {"timeout_seconds": 5},
        "outputs": (),
        "connector_kinds": ("brave",),
        "operations": ("web_search",),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    current = CapabilityManifestV2(
        **fields,
        manifest_digest=canonical_digest(fields),
    )

    assert decode_capability_manifest(current.model_dump_json()) == current


def test_execution_config_decoder_rejects_unknown_versions():
    with pytest.raises(ValueError, match="unsupported execution configuration version"):
        decode_execution_config({"schema_version": 99, "graph_kind": "tool"})


def test_custom_minimal_entry_to_descriptor_and_fallback_failure_projection():
    manifest = _manifest()
    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="A" * 200,
        argument_model=ArgumentsModel,
        result_model=PublicResultModel,
        handler=lambda arguments, _context, _control: arguments,
        implementation_files=("tests/execution/test_definition_registry.py",),
    )
    # Minimal custom entry with manifest.description differing only for truncation test:
    # test direct descriptor derivation first.
    descriptor = entry.to_descriptor()
    assert isinstance(descriptor, CapabilityDescriptor)
    assert descriptor.id == manifest.id
    assert descriptor.version == manifest.version
    assert descriptor.manifest_digest == manifest.manifest_digest
    assert len(descriptor.summary) == 160
    assert descriptor.summary.endswith("...")
    assert descriptor.risk_tier == "read_only_local"
    assert descriptor.verification_mode == "execution_outcome"
    assert descriptor.profile_requirement == ProfileRequirement()
    assert descriptor.io_traits == CapabilityIOTraits()

    # Register minimal entry matching manifest description via public registry.
    registered_entry = ToolDefinitionEntry(
        manifest=manifest,
        description=manifest.description,
        argument_model=ArgumentsModel,
        result_model=PublicResultModel,
        handler=lambda arguments, _context, _control: arguments,
        implementation_files=("tests/execution/test_definition_registry.py",),
    )
    register_tool_definition(registered_entry)
    try:
        looked_up = get_tool_definition_by_id(manifest.id)
        assert looked_up is registered_entry
        looked_up_desc = looked_up.to_descriptor()
        assert looked_up_desc.summary == manifest.description
        report = looked_up.project_failure(RuntimeError("transient error"))
        assert isinstance(report, ToolFailureReportV1)
        assert report.capability_id == manifest.id
        assert report.error_code == "provider_unavailable"
        assert report.retryable is True
        assert "transient error" in report.summary
        overridden = looked_up.project_failure(
            RuntimeError("bad"), capability_id="custom_override"
        )
        assert overridden.capability_id == "custom_override"
    finally:
        unregister_tool_definition(manifest.id)


def test_builtin_descriptors_match_declarative_traits():
    descriptors = {}
    for manifest in list_capability_manifests():
        entry = get_tool_definition(manifest)
        assert entry.diagnostic_projector is not None
        descriptor = entry.to_descriptor()
        assert 1 <= len(descriptor.summary) <= 160
        descriptors[descriptor.id] = descriptor

    for search_id, connector_kind in (
        ("brave_web_search", "brave"),
        ("tavily_web_search", "tavily"),
    ):
        search = descriptors[search_id]
        assert search.io_traits.exposes_iterable_path == "$.items[*].url"
        assert search.risk_tier == "read_only_external"
        assert search.verification_mode == "execution_outcome"
        assert search.connector_kinds == (connector_kind,)

    from src.openship.runs.nodes.execution import _extract_jsonpath

    sample_search_payload = {
        "items": [
            {"rank": 1, "title": "Primary", "url": "https://example.org/primary", "snippet": "a"},
            {"rank": 2, "title": "Secondary", "url": "https://example.org/secondary", "snippet": "b"},
        ]
    }
    assert _extract_jsonpath(
        sample_search_payload, descriptors["tavily_web_search"].io_traits.exposes_iterable_path
    ) == ["https://example.org/primary", "https://example.org/secondary"]

    download = descriptors["download_file"]
    assert download.io_traits.produces_artifact is True
    assert download.io_traits.max_output_aliases == 1
    assert download.risk_tier == "read_only_external"
    assert download.verification_mode == "execution_outcome"

    assert "workspace_list_files" not in descriptors

    # Review S1: the ten workspace capabilities collapsed to five; the read
    # family is one read_only_local capability, the filesystem family one
    # mutating_local capability.
    ws_read = descriptors["workspace_read"]
    assert ws_read.io_traits.produces_artifact is False
    assert ws_read.io_traits.max_output_aliases == 0
    assert ws_read.risk_tier == "read_only_local"
    assert ws_read.verification_mode == "execution_outcome"

    for rw_id in (
        "workspace_fs",
        "workspace_write_file",
        "workspace_edit_file",
    ):
        ws_rw = descriptors[rw_id]
        assert ws_rw.io_traits.produces_artifact is False
        assert ws_rw.io_traits.max_output_aliases == 0
        assert ws_rw.risk_tier == "mutating_local"
        assert ws_rw.verification_mode == "execution_outcome"

    py = descriptors["python_execute"]
    assert py.io_traits.produces_artifact is True
    assert py.io_traits.max_output_aliases == 16
    assert py.io_traits.requires_prior_read is False
    assert py.profile_requirement == ProfileRequirement(required=True)
    assert py.risk_tier == "mutating_local"
    assert py.verification_mode == "artifact_criteria"


def test_workspace_capabilities_collapse_to_five():
    """Review S1: the ten workspace capabilities are exactly five.

    The four read operations fold into ``workspace_read``, the three
    filesystem operations into ``workspace_fs``; write, edit, and register
    keep their own capabilities. No legacy id survives as an alias.
    """
    ids = {
        item.id
        for item in list_capability_manifests()
        if item.id.startswith("workspace_")
    }
    assert ids == {
        "workspace_read",
        "workspace_fs",
        "workspace_write_file",
        "workspace_edit_file",
        "workspace_register_artifact",
    }


def test_merged_read_manifest_declares_its_four_operations():
    manifests = {item.id: item for item in list_capability_manifests()}
    read = manifests["workspace_read"]
    assert set(read.operations) == {"list_dir", "read_file", "glob", "grep"}
    assert read.effect == "read_only_local"
    definition = get_tool_definition(read)
    assert definition.risk_tier == "read_only_local"
    assert definition.io_traits.produces_artifact is False
    assert definition.io_traits.max_output_aliases == 0


def test_merged_fs_manifest_declares_its_operations_and_mutating_tier():
    manifests = {item.id: item for item in list_capability_manifests()}
    fs = manifests["workspace_fs"]
    assert set(fs.operations) == {"mkdir", "move", "delete"}
    assert fs.effect == "mutating_local"
    definition = get_tool_definition(fs)
    assert definition.risk_tier == "mutating_local"
    assert definition.io_traits.produces_artifact is False


def test_merged_manifests_keep_the_union_of_their_limits():
    """The merge loosens no cap: every merged operation's limit keys survive.

    ``max_model_result_bytes`` collides across the read family at the same
    value; the union keeps each named key at the strictest (max) value any
    merged operation declared, so ``_fit_under_limit`` trims as before.
    """
    manifests = {item.id: item for item in list_capability_manifests()}
    read = manifests["workspace_read"]
    assert read.limits["max_model_result_bytes"] == 16 * 1024
    assert read.limits["max_page_size"] == 500
    assert read.limits["default_read_bytes"] == 12 * 1024
    assert read.limits["max_read_bytes"] == 16 * 1024
    assert read.limits["max_results"] == 500
    assert read.limits["max_matches"] == 200
    fs = manifests["workspace_fs"]
    assert fs.limits["max_model_result_bytes"] == 16 * 1024


def test_write_and_edit_capabilities_keep_their_tiers():
    manifests = {item.id: item for item in list_capability_manifests()}
    for capability_id in ("workspace_write_file", "workspace_edit_file"):
        definition = get_tool_definition(manifests[capability_id])
        assert definition.risk_tier == "mutating_local"
        assert definition.io_traits.produces_artifact is False
        assert definition.io_traits.max_output_aliases == 0


def test_register_keeps_its_output_alias_and_io_traits():
    """Review C5 survives the merge exactly: register stays the only
    workspace capability with a manifest output alias and artifact traits."""
    manifests = {item.id: item for item in list_capability_manifests()}
    register = get_tool_definition(manifests["workspace_register_artifact"])
    assert register.manifest.outputs[0].name == "workspace-file"
    assert register.manifest.outputs[0].mutability == "immutable"
    assert register.io_traits.produces_artifact is True
    assert register.io_traits.max_output_aliases == 1
    assert register.risk_tier == "mutating_local"


def test_only_register_declares_an_output_alias():
    """Review C5: only the register capability declares an output alias.

    A plan step whose product is a workspace file is verified by the
    registered artifact, so ``workspace_register_artifact`` produces an
    artifact under one immutable output policy; every other workspace
    capability keeps zero aliases and no outputs, so a bare write can never
    declare a deliverable.
    """
    manifests = {item.id: item for item in list_capability_manifests()}
    register = get_tool_definition(manifests["workspace_register_artifact"])
    read = get_tool_definition(manifests["workspace_read"])
    write = get_tool_definition(manifests["workspace_write_file"])
    assert register.io_traits.produces_artifact is True
    assert register.io_traits.max_output_aliases == 1
    assert register.manifest.outputs[0].name == "workspace-file"
    assert register.manifest.outputs[0].mutability == "immutable"
    assert read.io_traits.produces_artifact is False
    assert read.io_traits.max_output_aliases == 0
    assert read.manifest.outputs == ()
    assert write.io_traits.produces_artifact is False
    assert write.io_traits.max_output_aliases == 0
    assert write.manifest.outputs == ()


def test_python_execute_is_tiered_as_a_local_mutation():
    """Review C4: the mounted Python capability is a conversation-local mutation.

    The sandbox bind mount gives Python the conversation's read-write
    /workspace tree, so arbitrary code inside that mount is never an ad-hoc
    read-only call: the manifest effect and the definition risk_tier both
    declare ``mutating_local``.
    """
    manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    definition = get_tool_definition(manifest)
    descriptor = definition.to_descriptor()

    assert manifest.effect == "mutating_local"
    assert descriptor.risk_tier == "mutating_local"
    assert descriptor.io_traits.produces_artifact is True


def test_python_execute_declares_local_effect_yet_keeps_the_sandbox_dispatch_surface():
    """Review C4 / plan Task 21: ``effect`` is a security label, not the routing key.

    ``python_execute`` runs arbitrary code against the conversation's RW
    /workspace mount, so it declares ``effect="mutating_local"``. It is still
    served by the gateway's sandbox/dispatch branch, because the branch is
    chosen by ``dispatch_surface`` - derived from the profile requirement the
    call needs - and not by the effect label. The local path cannot publish a
    ``PythonObservation``, stage python output files, or map
    ``PythonToolFailure``; the dispatch branch does all three.
    """
    definition = get_tool_definition_by_id("python_execute")
    descriptor = definition.to_descriptor()

    assert definition.manifest.effect == "mutating_local"
    assert definition.profile_requirement.required is True
    assert definition.dispatch_surface == "dispatch"
    assert descriptor.dispatch_surface == "dispatch"


def test_dispatch_surface_keeps_the_five_workspace_capabilities_on_the_local_path():
    """Behavior is unchanged for the merged workspace family: local effect plus no
    sandbox profile requirement keeps the in-process local publication path.
    """
    manifests = {item.id: item for item in list_capability_manifests()}
    for capability_id in (
        "workspace_read",
        "workspace_fs",
        "workspace_write_file",
        "workspace_edit_file",
        "workspace_register_artifact",
    ):
        definition = get_tool_definition(manifests[capability_id])
        assert definition.manifest.effect in {"read_only_local", "mutating_local"}
        assert definition.profile_requirement.required is False
        assert definition.dispatch_surface == "local", capability_id
        assert definition.to_descriptor().dispatch_surface == "local", capability_id


def test_dispatch_surface_keeps_sandbox_and_external_capabilities_on_dispatch():
    """Every capability the dispatch branch serves today stays there.

    ``sandbox_analysis`` is the proof the discriminator is the profile
    requirement and not the ``sandbox_runtime`` enablement string: it needs the
    sandbox runtime, declares no profile requirement, and reaches the dispatch
    branch through its ``read_only_external`` effect exactly as before.
    """
    for capability_id in (
        "python_execute",
        "sandbox_analysis",
        "download_file",
        "web_fetch",
        "brave_web_search",
        "tavily_web_search",
        "aws_check_connection",
        "aws_read",
        "aws_s3_bucket_storage",
        "aws_s3_bucket_metadata",
    ):
        definition = get_tool_definition_by_id(capability_id)
        assert definition.dispatch_surface == "dispatch", capability_id


def test_dispatch_surface_reproduces_the_effect_rule_for_every_other_capability():
    """Task 21 changes routing for exactly one capability.

    For every capability that declares no sandbox profile, the dispatch surface
    equals what the pre-Task-21 effect rule chose, so nothing else moves branch.
    ``aws_read_catalog`` is the non-workspace capability that proves the local
    path was never a workspace-only path: it is ``read_only_local`` and stays
    served in process.
    """
    moved = []
    for manifest in list_capability_manifests():
        definition = get_tool_definition(manifest)
        served_locally_before = manifest.effect in {"read_only_local", "mutating_local"}
        if (definition.dispatch_surface == "local") is not served_locally_before:
            moved.append(manifest.id)
        if manifest.id == "python_execute":
            assert definition.profile_requirement.required is True
    assert moved == ["python_execute"], moved


def test_mutating_local_effect_without_a_profile_requirement_is_a_local_surface():
    """The surface, not the label, decides the branch.

    A definition that declares ``mutating_local`` and needs no sandbox profile
    keeps the in-process local path; the same effect plus a required profile
    moves to the dispatch branch.
    """
    local_effect = resolve_dispatch_surface(
        "mutating_local", ProfileRequirement(required=False)
    )
    sandboxed = resolve_dispatch_surface("mutating_local", ProfileRequirement(required=True))
    assert local_effect == "local"
    assert sandboxed == "dispatch"
    assert (
        resolve_dispatch_surface("read_only_external", ProfileRequirement(required=False))
        == "dispatch"
    )


def test_python_execute_projects_execution_reports_and_exceptions():
    from src.openship.sandboxes.reports import (
        DiagnosticSummaryV1,
        PythonExecutionReportV1,
        PythonProcessObservationV1,
        PythonToolFailure,
    )

    py_entry = get_tool_definition_by_id("python_execute")
    report = PythonExecutionReportV1(
        operation_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        source_artifact_id=uuid.uuid4(),
        source_digest="a" * 64,
        outcome="python_exception",
        completion_observed=True,
        exit_code=1,
        diagnostics=DiagnosticSummaryV1(
            stderr="Traceback...\nValueError: bad column\n",
            exception_type="ValueError",
            exception_message="bad column",
            source_line=12,
        ),
    )
    projected_report = py_entry.project_failure(report)
    assert projected_report.capability_id == "python_execute"
    assert projected_report.error_code == "python_exception"
    assert projected_report.retryable is True
    assert "ValueError: bad column (line 12)" in projected_report.summary
    assert projected_report.detail["source_line"] == 12

    failure = PythonToolFailure(
        report=report,
        observation=PythonProcessObservationV1(
            completion_observed=True,
            dispatch_possible=True,
            exit_code=1,
            stderr="ValueError: bad column",
        ),
    )
    projected_failure = py_entry.project_failure(failure)
    assert projected_failure == projected_report

    uncertain = PythonExecutionReportV1(
        operation_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        source_artifact_id=uuid.uuid4(),
        source_digest="b" * 64,
        outcome="execution_uncertain",
        completion_observed=False,
        exit_code=None,
        diagnostics=DiagnosticSummaryV1(diagnostics_available=False),
    )
    projected_uncertain = py_entry.project_failure(uncertain)
    assert projected_uncertain.error_code == "execution_uncertain"
    assert projected_uncertain.retryable is False

    generic = py_entry.project_failure(RuntimeError("sandbox offline"))
    assert generic.capability_id == "python_execute"
    assert generic.error_code == "provider_unavailable"
    assert generic.retryable is True


def test_skill_descriptor_placeholder_is_strict_and_validatable():
    skill = SkillDescriptor(
        id="csv_profiler",
        version="1.0.0",
        digest="c" * 64,
        description="Placeholder descriptor.",
    )
    assert SkillDescriptor.model_validate_json(skill.model_dump_json()) == skill
    with pytest.raises(ValidationError):
        SkillDescriptor(id="bad", version="1.0.0", digest="not-a-sha256")
    with pytest.raises(ValidationError):
        SkillDescriptor.model_validate(
            {
                "id": "csv_profiler",
                "version": "1.0.0",
                "digest": "c" * 64,
                "extra": "forbidden",
            }
        )


def test_workspace_register_artifact_definition_avoids_plan_verification_noise():
    manifests = {item.id: item for item in list_capability_manifests()}
    register = get_tool_definition(manifests["workspace_register_artifact"])
    for text in (register.description, register.summary, register.prompt_hints):
        lower = text.lower()
        assert "plan step" not in lower
        assert "output alias" not in lower
        assert "never by the write itself" not in lower
    assert "immutable" in register.description.lower()
    assert "mutable" in register.description.lower()
    assert "text/plain" in register.prompt_hints
