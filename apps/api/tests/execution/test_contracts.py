import hashlib
import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.capabilities.catalog import (
    list_capability_manifests,
    list_legacy_search_manifests,
    require_phase4_dispatchable,
    resolve_capability,
)
from src.openship.capabilities.contracts import (
    AuthorizationContext,
    CapabilityManifest,
    CapabilityManifestV2,
    CapabilityManifestV3,
    CapabilityRef,
    CapabilitySummary,
    ExecutionConfig,
    ExecutionConfigV3,
    ExecutionConfigV4,
    OutputPolicy,
    ProjectCapabilitySummary,
    ToolInvocationContext,
    canonical_digest,
    decode_capability_manifest,
    decode_execution_config,
)
from src.openship.execution.errors import CapabilityError
from src.openship.tools.aws.contracts import (
    AwsReadArguments,
    AwsReadObservation,
    AwsReadResult,
    AwsS3BucketTargetArguments,
    AwsS3MetadataArgumentsV2,
    AwsS3MetadataObservationV2,
)
from src.openship.tools.search.contracts import SearchArguments, SearchItem


def test_tool_ids_and_connector_kinds_are_independent():
    manifests = {item.id: item for item in list_capability_manifests()}
    legacy = {item.id: item for item in list_legacy_search_manifests()}

    assert set(manifests) == {
        "brave_web_search",
        "tavily_web_search",
        "workspace_read",
        "workspace_fs",
        "workspace_write_file",
        "workspace_edit_file",
        "workspace_register_artifact",
        "aws_check_connection",
        "aws_s3_bucket_storage",
        "aws_s3_bucket_metadata",
        "aws_read_catalog",
        "aws_read",
        "sandbox_analysis",
        "download_file",
        "python_execute",
        "web_fetch",
    }
    analysis = manifests["sandbox_analysis"]
    assert analysis.effect == "read_only_external"
    assert analysis.credential_binding_ref is None
    assert analysis.enablement_requirements == ("operator_enabled", "sandbox_runtime")
    assert len(analysis.outputs) == 1
    assert analysis.outputs[0].mutability == "immutable"
    assert manifests["brave_web_search"].connector_kinds == ("brave",)
    assert manifests["tavily_web_search"].connector_kinds == ("tavily",)
    assert legacy["brave_web_search"].credential_binding_ref == "BRAVE_SEARCH_API_KEY"
    assert legacy["tavily_web_search"].credential_binding_ref == "TAVILY_API_KEY"
    assert manifests["brave_web_search"].id != manifests["tavily_web_search"].id
    assert "provider" not in manifests["brave_web_search"].input_schema["properties"]
    assert "provider" not in manifests["tavily_web_search"].input_schema["properties"]
    # Review S1: the merged read capability declares its four operations and
    # keeps every bound of the capabilities it replaced.
    read = manifests["workspace_read"]
    assert read.effect == "read_only_local"
    assert set(read.operations) == {"list_dir", "read_file", "glob", "grep"}
    assert getattr(read, "credential_binding_ref", None) is None
    assert read.outputs == ()
    assert "conversation_id" not in read.input_schema["properties"]
    for capability_id in (
        "workspace_fs",
        "workspace_write_file",
        "workspace_edit_file",
    ):
        manifest = manifests[capability_id]
        assert manifest.effect == "mutating_local"
        assert getattr(manifest, "credential_binding_ref", None) is None
        assert manifest.outputs == ()
        assert "conversation_id" not in manifest.input_schema["properties"]
    fs = manifests["workspace_fs"]
    assert set(fs.operations) == {"mkdir", "move", "delete"}
    # Review C5: the register capability alone declares one immutable output
    # alias - the deliverable a plan step names - while every other workspace
    # capability stays output-free.
    register = manifests["workspace_register_artifact"]
    assert register.effect == "mutating_local"
    assert register.credential_binding_ref is None
    assert len(register.outputs) == 1
    assert register.outputs[0].name == "workspace-file"
    assert register.outputs[0].mutability == "immutable"
    assert "conversation_id" not in register.input_schema["properties"]

    assert "aws_s3_list_bound_buckets" not in manifests


def test_manifest_digest_covers_implementation_schema_and_limits():
    manifest = next(
        item for item in list_capability_manifests() if item.id == "brave_web_search"
    )
    unsigned = manifest.model_dump(mode="json", exclude={"manifest_digest"})
    expected = hashlib.sha256(
        json.dumps(
            unsigned,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()

    assert manifest.manifest_digest == expected
    changed_schema = {**unsigned, "input_schema": {"type": "string"}}
    changed_limits = {**unsigned, "limits": {**unsigned["limits"], "max_results": 9}}
    assert (
        hashlib.sha256(
            json.dumps(
                changed_schema,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        != manifest.manifest_digest
    )
    assert (
        hashlib.sha256(
            json.dumps(
                changed_limits,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        != manifest.manifest_digest
    )


def test_changed_disabled_unknown_capability_refused():
    manifest = next(
        item for item in list_capability_manifests() if item.id == "brave_web_search"
    )
    ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )

    assert resolve_capability(ref, enabled_ids=frozenset({manifest.id})) == manifest
    with pytest.raises(CapabilityError) as disabled:
        resolve_capability(ref, enabled_ids=frozenset())
    assert disabled.value.code == "disabled"
    with pytest.raises(CapabilityError) as changed:
        resolve_capability(
            ref.model_copy(update={"manifest_digest": "0" * 64}),
            enabled_ids=frozenset({manifest.id}),
        )
    assert changed.value.code == "changed"
    with pytest.raises(CapabilityError) as unknown:
        resolve_capability(
            ref.model_copy(update={"id": "arbitrary_tool"}),
            enabled_ids=frozenset({"arbitrary_tool"}),
        )
    assert unknown.value.code == "unknown"


def test_mutable_output_policy_not_dispatchable_in_phase4():
    manifest = next(
        item for item in list_legacy_search_manifests() if item.id == "brave_web_search"
    )
    unsigned = manifest.model_dump(mode="json", exclude={"manifest_digest"})
    unsigned["outputs"] = ({"name": "search-results.json", "mutability": "mutable"},)
    unsigned["enablement_requirements"] = tuple(unsigned["enablement_requirements"])
    unsigned["manifest_digest"] = hashlib.sha256(
        json.dumps(
            unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    mutable = CapabilityManifest.model_validate(unsigned)

    with pytest.raises(CapabilityError) as mutable_error:
        require_phase4_dispatchable(mutable)
    assert mutable_error.value.code == "mutable_output"
    assert (
        OutputPolicy(name="search-results.json", mutability="mutable").mutability
        == "mutable"
    )


def test_search_arguments_and_items_enforce_utf8_bounds():
    assert (
        SearchArguments(query="terraform state", max_results=5).query
        == "terraform state"
    )
    with pytest.raises(ValidationError):
        SearchArguments(query="é" * 1025)
    with pytest.raises(ValidationError):
        SearchArguments(query="one " * 76)
    with pytest.raises(ValidationError):
        SearchArguments(query="valid", endpoint="https://attacker.invalid")
    with pytest.raises(ValidationError):
        SearchItem(title="é" * 257, url="https://example.com", snippet="ok", rank=1)


def test_execution_v4_does_not_accept_resource_binding_references():
    connector_id = "d2c54ef2-fcd7-47fa-8719-64259b4d910e"
    payload = {
        "schema_version": 4,
        "graph_kind": "chat",
        "graph_version": 4,
        "connector_refs": [
            {
                "id": connector_id,
                "kind": "aws",
                "configuration_revision": 1,
                "visibility": "project",
                "credential_version_id": "0e64e8a3-c38f-45bb-91a8-d1eb48495b66",
            }
        ],
        "aws_read_catalog_digest": "a" * 64,
    }
    decoded = decode_execution_config(payload)
    assert isinstance(decoded, ExecutionConfigV4)
    assert decoded.aws_read_catalog_digest == "a" * 64
    with pytest.raises(ValidationError):
        decode_execution_config(
            {**payload, "resource_binding_refs": [{"id": connector_id}]}
        )

    # Existing versioned payloads keep their original decoder identities.
    assert isinstance(
        decode_execution_config(
            {"schema_version": 3, "graph_kind": "chat", "graph_version": 1}
        ),
        ExecutionConfigV3,
    )


def test_manifest_v3_pins_generic_aws_operation_set_to_catalog_digest():
    unsigned = {
        "schema_version": 3,
        "id": "aws_read",
        "version": "1.0.0",
        "implementation_digest": "b" * 64,
        "manifest_digest": "0" * 64,
        "description": "Read supported AWS metadata.",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled",),
        "limits": {"max_tool_calls": 1},
        "outputs": (),
        "connector_kinds": ("aws",),
        "operations": ("s3.list_buckets",),
        "target_kinds": (),
        "execution_kind": "maintained",
        "aws_read_catalog_digest": "c" * 64,
    }
    unsigned["manifest_digest"] = canonical_digest(
        {key: value for key, value in unsigned.items() if key != "manifest_digest"}
    )
    decoded = decode_capability_manifest(unsigned)
    assert isinstance(decoded, CapabilityManifestV3)
    assert decoded.aws_read_catalog_digest == "c" * 64

    unrestricted = {**unsigned, "operations": ()}
    unrestricted["manifest_digest"] = canonical_digest(
        {key: value for key, value in unrestricted.items() if key != "manifest_digest"}
    )
    with pytest.raises(ValidationError):
        decode_capability_manifest(unrestricted)
    missing_catalog = {
        key: value
        for key, value in unsigned.items()
        if key != "aws_read_catalog_digest"
    }
    missing_catalog["manifest_digest"] = canonical_digest(
        {
            key: value
            for key, value in missing_catalog.items()
            if key != "manifest_digest"
        }
    )
    with pytest.raises(ValidationError):
        decode_capability_manifest(missing_catalog)


def test_aws_read_contracts_bind_targets_to_connector_and_bound_evidence():
    from uuid import UUID

    connector = UUID("d2c54ef2-fcd7-47fa-8719-64259b4d910e")
    tool = CapabilityRef(
        id="aws_read",
        version="1.0.0",
        manifest_digest="a" * 64,
    )
    arguments = AwsReadArguments(
        connector_id=connector,
        service="s3",
        operation="list_objects_v2",
        region="us-east-1",
        parameters={"Bucket": "example-bucket"},
        page_size=10,
    )
    assert arguments.page_size == 10
    with pytest.raises(ValidationError):
        AwsReadArguments(
            connector_id=connector,
            service="s3",
            operation="list_objects_v2",
            parameters={},
            page_size=51,
        )

    observation = AwsReadObservation(
        tool=tool,
        operation_id=UUID("bb60f797-4f22-4c53-b1d6-68d8462efcd8"),
        project_id=UUID("0e64e8a3-c38f-45bb-91a8-d1eb48495b66"),
        connector_id=connector,
        connector_revision=1,
        catalog_digest="c" * 64,
        account_id="123456789012",
        service="s3",
        operation="list_objects_v2",
        region="us-east-1",
        target={"bucket": "example-bucket"},
        retrieved_at=datetime(2026, 10, 23, 12, tzinfo=UTC),
        request_count=2,
        data={"contents": []},
        outcome="measured",
        coverage={"truncated": False},
    )
    assert observation.schema_version == 2
    assert observation.target["bucket"] == "example-bucket"
    result = AwsReadResult(
        tool=tool,
        operation_id=UUID("bb60f797-4f22-4c53-b1d6-68d8462efcd8"),
        connector_id=connector,
        connector_revision=1,
        catalog_digest="c" * 64,
        account_id="123456789012",
        service="s3",
        operation="list_objects_v2",
        region="us-east-1",
        retrieved_at=datetime(2026, 10, 23, 12, tzinfo=UTC),
        outcome="measured",
        preview={"contents": []},
        preview_truncated=False,
        artifact=ArtifactRef(
            id=UUID("30ac38ab-f757-4d8e-b490-8d765859fca9"),
            sha256="e" * 64,
            size_bytes=9,
            media_type="application/json",
        ),
    )
    assert result.artifact.size_bytes == 9
    assert "resource_binding_id" not in result.model_dump()

    direct_target = AwsS3BucketTargetArguments(
        connector_id=connector,
        bucket_name="example-bucket",
        expected_owner="123456789012",
    )
    assert direct_target.bucket_name == "example-bucket"
    with pytest.raises(ValidationError):
        AwsS3BucketTargetArguments(
            connector_id=connector,
            bucket_name="example-bucket",
            resource_binding_id="d2c54ef2-fcd7-47fa-8719-64259b4d910e",
        )
    metadata = AwsS3MetadataObservationV2(
        tool=CapabilityRef(
            id="aws_s3_bucket_metadata",
            version="2.0.0",
            manifest_digest="d" * 64,
        ),
        operation_id=UUID("bb60f797-4f22-4c53-b1d6-68d8462efcd8"),
        project_id=UUID("0e64e8a3-c38f-45bb-91a8-d1eb48495b66"),
        connector_id=connector,
        connector_revision=1,
        catalog_digest="f" * 64,
        account_id="123456789012",
        service="s3",
        operation="get_bucket_versioning",
        region="us-east-1",
        bucket_name="example-bucket",
        target={"bucket_name": "example-bucket"},
        versioning_status="enabled",
        mfa_delete_status="not_reported",
        request_count=3,
        retrieved_at=datetime(2026, 10, 23, 12, tzinfo=UTC),
    )
    assert metadata.schema_version == 2
    assert "resource_id" not in metadata.model_dump()
    assert "resource_binding_id" not in metadata.model_dump()

    direct_arguments = AwsS3MetadataArgumentsV2(
        connector_id=connector,
        bucket_name="example-bucket",
        region="us-east-1",
    )
    assert direct_arguments.region == "us-east-1"


def test_mutating_local_effect_is_accepted_across_manifest_and_summary_contracts():
    v1_unsigned = {
        "schema_version": 1,
        "id": "workspace_write_file",
        "version": "1.0.0",
        "implementation_digest": "a" * 64,
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "effect": "mutating_local",
        "enablement_requirements": ("conversation_workspace",),
        "limits": {"max_model_result_bytes": 1024},
        "outputs": (),
        "execution_kind": "maintained",
        "credential_binding_ref": None,
    }
    v1 = CapabilityManifest(
        **v1_unsigned, manifest_digest=canonical_digest(v1_unsigned)
    )
    assert v1.effect == "mutating_local"

    v2_unsigned = {
        "schema_version": 2,
        "id": "workspace_write_file",
        "version": "1.0.0",
        "implementation_digest": "a" * 64,
        "description": "Write a file in the conversation workspace.",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "effect": "mutating_local",
        "enablement_requirements": ("conversation_workspace",),
        "limits": {"max_model_result_bytes": 1024},
        "outputs": (),
        "connector_kinds": (),
        "operations": (),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    v2 = CapabilityManifestV2(
        **v2_unsigned, manifest_digest=canonical_digest(v2_unsigned)
    )
    assert isinstance(
        decode_capability_manifest(v2.model_dump(mode="json")), CapabilityManifestV2
    )

    v3_unsigned = {**v2_unsigned, "schema_version": 3, "aws_read_catalog_digest": None}
    v3 = CapabilityManifestV3(
        **v3_unsigned, manifest_digest=canonical_digest(v3_unsigned)
    )
    assert v3.effect == "mutating_local"

    summary = CapabilitySummary(
        id="workspace_write_file",
        version="1.0.0",
        manifest_digest=v2.manifest_digest,
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        effect="mutating_local",
        enabled=True,
        available=True,
    )
    project_summary = ProjectCapabilitySummary(
        id="workspace_write_file",
        version="1.0.0",
        manifest_digest=v2.manifest_digest,
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        effect="mutating_local",
        permitted=True,
    )
    assert summary.effect == "mutating_local"
    assert project_summary.effect == "mutating_local"


def _v2_external_fields(**overrides):
    fields = {
        "schema_version": 2,
        "id": "bound_connector_tool",
        "version": "1.0.0",
        "implementation_digest": "a" * 64,
        "description": "Read from a connector-bound external service.",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled",),
        "limits": {"timeout_seconds": 5},
        "outputs": (),
        "connector_kinds": (),
        "operations": (),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    fields.update(overrides)
    return fields


def test_external_v2_capability_without_a_connector_kind_is_refused():
    """Review C4 / plan Task 21: the connector-kind door stays exactly as written.

    An external v2 capability with no connector kind has nothing to authorize
    against, so the validator refuses it. Task 21 only moves ``python_execute``
    off the ``read_only_external`` side of this rule; it does not widen it.
    """
    unsigned = _v2_external_fields()
    with pytest.raises(ValidationError) as refused:
        CapabilityManifestV2(**unsigned, manifest_digest=canonical_digest(unsigned))
    assert "external v2 capabilities require a connector kind" in str(refused.value)


def test_external_v2_capability_with_a_connector_kind_is_accepted():
    unsigned = _v2_external_fields(connector_kinds=("brave",))
    manifest = CapabilityManifestV2(
        **unsigned, manifest_digest=canonical_digest(unsigned)
    )
    assert manifest.effect == "read_only_external"
    assert manifest.connector_kinds == ("brave",)


def test_local_effect_v2_capability_without_a_connector_kind_is_accepted():
    """The connector door keys on ``read_only_external`` only.

    A ``mutating_local`` capability with no connector kind is a local mutation
    with no external dependency to bind: it validates. This is the side
    ``python_execute`` moves onto in Task 21.
    """
    unsigned = _v2_external_fields(id="workspace_local_tool", effect="mutating_local")
    manifest = CapabilityManifestV2(
        **unsigned, manifest_digest=canonical_digest(unsigned)
    )
    assert manifest.effect == "mutating_local"
    assert manifest.connector_kinds == ()


def test_python_execute_manifest_digest_moves_by_recomputation():
    """Review C4 / plan Task 21: no pinned literal digest for python_execute.

    The shipped digest is the canonical digest over the manifest's own fields,
    so declaring ``mutating_local`` moves the digest by recomputation. A copy
    that flips the label while keeping the old digest is refused: ``effect`` is
    inside the digest, so a stale pin cannot survive the relabel.
    """
    shipped = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    # Python-mode dump: the manifest's tuple fields must stay tuples, because
    # the shipped digest is taken over the Python values the catalog built.
    fields = shipped.model_dump(exclude={"manifest_digest"})
    assert (
        CapabilityManifest(**fields, manifest_digest=canonical_digest(fields))
    ).manifest_digest == shipped.manifest_digest

    relabelled = {**fields, "effect": "read_only_external"}
    relabelled_digest = canonical_digest(relabelled)
    assert relabelled_digest != shipped.manifest_digest
    assert (
        CapabilityManifest(**relabelled, manifest_digest=relabelled_digest).effect
        == "read_only_external"
    )

    with pytest.raises(ValidationError) as refused:
        CapabilityManifest(**relabelled, manifest_digest=shipped.manifest_digest)
    assert "manifest_digest does not match the canonical manifest" in str(refused.value)


def test_tool_invocation_context_preserves_args_and_accepts_workspace_store():
    from uuid import uuid4

    auth = AuthorizationContext(
        principal_id=uuid4(),
        project_id=uuid4(),
        conversation_id=uuid4(),
        action="execute_tool",
        target_id="run-1",
    )
    execution = ExecutionConfig(graph_kind="chat", graph_version=2)
    sentinel_workspace = object()

    legacy = ToolInvocationContext(auth, execution, lambda _name: None)
    assert legacy.workspace_store is None

    by_kw = ToolInvocationContext(
        authorization=auth,
        execution=execution,
        credential_resolver=lambda _name: None,
        workspace_store=sentinel_workspace,
    )
    assert by_kw.workspace_store is sentinel_workspace

    by_pos = ToolInvocationContext(
        auth,
        execution,
        lambda _name: None,
        None,
        None,
        None,
        None,
        None,
        None,
        sentinel_workspace,
    )
    assert by_pos.workspace_store is sentinel_workspace
