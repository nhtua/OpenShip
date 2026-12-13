from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path

from src.openship.capabilities.contracts import (
    CapabilityManifest,
    CapabilityManifestLike,
    CapabilityManifestV2,
    CapabilityManifestV3,
    CapabilityRef,
    CapabilitySummary,
    OutputPolicy,
    canonical_digest,
)
from src.openship.connectors.aws.read_catalog import load_aws_read_catalog
from src.openship.execution.errors import CapabilityError
from src.openship.providers.credentials import credential_binding_present
from src.openship.tools.aws.contracts import (
    AwsCheckArguments,
    AwsCheckResult,
    AwsS3MetadataArgumentsV2,
    AwsS3MetadataResultV2,
    AwsStorageArgumentsV2,
    AwsStorageResultV2,
)
from src.openship.tools.aws.read import AwsReadArguments, AwsReadResult
from src.openship.tools.aws.read_catalog import (
    AwsReadCatalogArguments,
    AwsReadCatalogResult,
)
from src.openship.tools.search.contracts import SearchArguments, SearchItem
from src.openship.workspace.schemas import (
    WorkspaceEditFileArguments,
    WorkspaceEditFileResult,
    WorkspaceFsArguments,
    WorkspaceFsResult,
    WorkspaceReadArguments,
    WorkspaceReadResult,
    WorkspaceRegisterArtifactArguments,
    WorkspaceRegisterArtifactResult,
    WorkspaceWriteFileArguments,
    WorkspaceWriteFileResult,
)

_SEARCH_SOURCE_FILES = {
    "brave_web_search": (
        "tools/search/contracts.py",
        "tools/search/http.py",
        "tools/search/brave.py",
        "tools/search/naming.py",
        "execution/publication.py",
        "capabilities/definitions.py",
    ),
    "tavily_web_search": (
        "tools/search/contracts.py",
        "tools/search/http.py",
        "tools/search/tavily.py",
        "tools/search/naming.py",
        "execution/publication.py",
        "capabilities/definitions.py",
    ),
}

_WORKSPACE_SOURCE_FILES = (
    "workspace/models.py",
    "workspace/registration.py",
    "workspace/schemas.py",
    "workspace/service.py",
    "workspace/store.py",
    "workspace/tools.py",
)
_AWS_SOURCE_FILES = (
    "capabilities/catalog.py",
    "capabilities/contracts.py",
    "capabilities/definitions.py",
    "execution/gateway.py",
    "execution/publication.py",
    "resources/service.py",
    "runs/service.py",
    "runs/routes.py",
    "runs/schemas.py",
    "runs/agent_graph.py",
    "resources/models.py",
    "connectors/selection.py",
    "tools/aws/contracts.py",
    "tools/aws/checks.py",
    "tools/aws/s3_storage.py",
    "connectors/aws/broker.py",
    "connectors/aws/clients.py",
    "execution/aws_sdk.py",
    "execution/aws_transport.py",
)
_S3_METADATA_SOURCE_FILES = (
    "capabilities/catalog.py",
    "capabilities/contracts.py",
    "capabilities/definitions.py",
    "connectors/aws/broker.py",
    "connectors/aws/clients.py",
    "execution/aws_sdk.py",
    "execution/aws_transport.py",
    "execution/gateway.py",
    "execution/publication.py",
    "resources/models.py",
    "runs/service.py",
    "runs/agent_graph.py",
    "tools/aws/checks.py",
    "tools/aws/contracts.py",
    "tools/aws/s3_metadata.py",
    "tools/aws/s3_storage.py",
)
_AWS_DISCOVERY_SOURCE_FILES = (
    "capabilities/catalog.py",
    "capabilities/contracts.py",
    "capabilities/definitions.py",
    "connectors/aws/read_catalog.py",
    "connectors/aws/broker.py",
    "connectors/aws/clients.py",
    "execution/aws_sdk.py",
    "execution/aws_transport.py",
    "execution/gateway.py",
    "execution/publication.py",
    "resources/models.py",
    "resources/service.py",
    "runs/agent_graph.py",
    "runs/budget.py",
    "runs/dispatch.py",
    "runs/queue.py",
    "runs/schemas.py",
    "runs/service.py",
    "runs/transcript.py",
    "runs/worker.py",
    "tools/aws/contracts.py",
    "tools/aws/read.py",
    "tools/aws/read_catalog.py",
)

# These exact v1 manifests were admitted before managed Connectors. Keep them
# readable for pending graph-v1/chat-v2/tool-v1 work; never derive their old
# implementation digests from replacement code.
_LEGACY_SEARCH_SNAPSHOTS = {
    "brave_web_search": {
        "binding": "BRAVE_SEARCH_API_KEY",
        "implementation_digest": "4308e73db688a745e1af56f8af3d91bf4ce7c8be7444d9de5cc4d8bb82d1a624",
        "manifest_digest": "e311db3b10b71dee9dd8fae79c0bbb2c3ff3d56abeb21aadb431d8ff268cf94d",
    },
    "tavily_web_search": {
        "binding": "TAVILY_API_KEY",
        "implementation_digest": "2fc2c6a964b6ba34123f5d89a0f1a2f555482342ba30bb066cce1f8076d38ae0",
        "manifest_digest": "909e3698378f2334f0b3e108a59f2027bb95eea812dde6840f8f1db24f258680",
    },
}


def _implementation_digest(capability_id: str) -> str:
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    found = False
    for relative in _SEARCH_SOURCE_FILES[capability_id]:
        path = root / relative
        if not path.is_file():
            continue
        found = True
        name = relative.encode("utf-8")
        body = path.read_bytes()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    if not found:
        digest.update(f"pending:{capability_id}:1.0.0".encode("ascii"))
    return digest.hexdigest()


def _search_schemas():
    arguments_schema = SearchArguments.model_json_schema()
    item_schema = SearchItem.model_json_schema()
    outputs = (OutputPolicy(name="{query_slug}.json", mutability="immutable"),)
    output_schema = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": item_schema, "maxItems": 10},
            "truncated": {"type": "boolean"},
        },
        "required": ["items", "truncated"],
        "additionalProperties": False,
    }
    limits = {
        "timeout_seconds": 30,
        "max_results": 10,
        "max_http_response_bytes": 2 * 1024 * 1024,
        "max_observation_bytes": 64 * 1024,
        "max_model_result_bytes": 16 * 1024,
    }
    return arguments_schema, item_schema, output_schema, outputs, limits


def _legacy_search_manifest(capability_id: str) -> CapabilityManifest:
    snapshot = _LEGACY_SEARCH_SNAPSHOTS[capability_id]
    arguments_schema, _item_schema, output_schema, outputs, limits = _search_schemas()
    fields = {
        "schema_version": 1,
        "id": capability_id,
        "version": "1.0.0",
        "implementation_digest": snapshot["implementation_digest"],
        "input_schema": arguments_schema,
        "output_schema": output_schema,
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled", "credential_configured"),
        "limits": limits,
        "outputs": tuple(output.model_dump(mode="json") for output in outputs),
        "execution_kind": "maintained",
        "credential_binding_ref": snapshot["binding"],
    }
    return CapabilityManifest(
        **fields,
        manifest_digest=snapshot["manifest_digest"],
    )


def _search_manifest(capability_id: str, connector_kind: str) -> CapabilityManifestV2:
    arguments_schema, _item_schema, output_schema, outputs, limits = _search_schemas()
    description = (
        "Search the web with Brave."
        if connector_kind == "brave"
        else "Search the web with Tavily."
    )
    fields = {
        "schema_version": 2,
        "id": capability_id,
        "version": "2.0.0",
        "implementation_digest": _implementation_digest(capability_id),
        "description": description,
        "input_schema": arguments_schema,
        "output_schema": output_schema,
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled", "connector_configured"),
        "limits": limits,
        "outputs": tuple(output.model_dump(mode="json") for output in outputs),
        "connector_kinds": (connector_kind,),
        "operations": ("web_search",),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    return CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))


def legacy_credential_binding(capability_id: str) -> str | None:
    snapshot = _LEGACY_SEARCH_SNAPSHOTS.get(capability_id)
    return snapshot["binding"] if snapshot is not None else None


def list_legacy_search_manifests() -> tuple[CapabilityManifest, ...]:
    return tuple(
        _legacy_search_manifest(capability_id)
        for capability_id in _LEGACY_SEARCH_SNAPSHOTS
    )


def _local_implementation_digest() -> str:
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for relative in _WORKSPACE_SOURCE_FILES:
        path = root / relative
        name = relative.encode("utf-8")
        body = path.read_bytes()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


_SANDBOX_SOURCE_FILES = (
    "sandboxes/client.py",
    "sandboxes/contracts.py",
    "sandboxes/outputs.py",
    "sandboxes/sessions.py",
    "sandboxes/tool.py",
)


def _sandbox_implementation_digest() -> str:
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for relative in _SANDBOX_SOURCE_FILES:
        path = root / relative
        name = relative.encode("utf-8")
        body = path.read_bytes()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


def _aws_implementation_digest() -> str:
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for relative in _AWS_SOURCE_FILES:
        path = root / relative
        body = path.read_bytes()
        name = relative.encode("utf-8")
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


def _s3_metadata_implementation_digest() -> str:
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for relative in _S3_METADATA_SOURCE_FILES:
        path = root / relative
        name = relative.encode("utf-8")
        body = path.read_bytes()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


def _s3_metadata_manifest() -> CapabilityManifestV2:
    description = (
        "Read the versioning and MFA Delete states for one S3 bucket allowed by the "
        "project's AWS role. "
        "The normalized observation is retained as immutable evidence."
    )
    fields = {
        "schema_version": 2,
        "id": "aws_s3_bucket_metadata",
        "version": "2.0.0",
        "implementation_digest": _s3_metadata_implementation_digest(),
        "description": description,
        "input_schema": AwsS3MetadataArgumentsV2.model_json_schema(),
        "output_schema": AwsS3MetadataResultV2.model_json_schema(),
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled", "connector_configured"),
        "limits": {
            "timeout_seconds": 30,
            "max_requests": 8,
            "max_http_response_bytes": 2 * 1024 * 1024,
            "max_observation_bytes": 64 * 1024,
            "max_model_result_bytes": 16 * 1024,
        },
        "outputs": (
            OutputPolicy(name="s3-bucket-metadata.json", mutability="immutable").model_dump(
                mode="json"
            ),
        ),
        "connector_kinds": ("aws",),
        "operations": (
            "get_caller_identity",
            "get_bucket_location",
            "get_bucket_versioning",
        ),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    return CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))


def _aws_discovery_manifests() -> tuple[CapabilityManifestV3, ...]:
    root = Path(__file__).resolve().parents[1]
    implementation_digest = hashlib.sha256()
    for relative in _AWS_DISCOVERY_SOURCE_FILES:
        path = root / relative
        name = relative.encode("utf-8")
        body = path.read_bytes()
        implementation_digest.update(len(name).to_bytes(4, "big"))
        implementation_digest.update(name)
        implementation_digest.update(len(body).to_bytes(8, "big"))
        implementation_digest.update(body)

    catalog = load_aws_read_catalog()
    supported_operations = tuple(
        f"{item.service}.{item.operation}"
        for item in catalog.operations
        if item.supported
    )
    declarations = (
        (
            "aws_read_catalog",
            (
                "Discover the safe AWS read operations available in this installation. "
                "Call with a service and operation to inspect its parameter schema before reading."
            ),
            AwsReadCatalogArguments,
            AwsReadCatalogResult,
            "read_only_local",
            (),
            {"max_page_size": 50, "max_model_result_bytes": 16 * 1024},
        ),
        (
            "aws_read",
            (
                "Perform one bounded, read-only AWS SDK operation from the pinned catalog. "
                "Use catalog discovery first, pass only the selected operation's parameters, "
                "and explain access-denied errors as missing permissions on the project's AWS role."
            ),
            AwsReadArguments,
            AwsReadResult,
            "read_only_external",
            (OutputPolicy(name="aws-read-observation.json", mutability="immutable"),),
            {
                "timeout_seconds": 30,
                "max_requests": 8,
                "max_page_size": 50,
                "max_http_response_bytes": 2 * 1024 * 1024,
                "max_observation_bytes": 64 * 1024,
                "max_model_result_bytes": 16 * 1024,
            },
        ),
    )
    manifests = []
    for capability_id, description, arguments, result, effect, outputs, limits in declarations:
        fields = {
            "schema_version": 3,
            "id": capability_id,
            "version": "1.0.0",
            "implementation_digest": implementation_digest.hexdigest(),
            "description": description,
            "input_schema": arguments.model_json_schema(),
            "output_schema": result.model_json_schema(),
            "effect": effect,
            "enablement_requirements": ("operator_enabled", "connector_configured"),
            "limits": limits,
            "outputs": tuple(output.model_dump(mode="json") for output in outputs),
            "connector_kinds": ("aws",),
            "operations": supported_operations,
            "target_kinds": (),
            "execution_kind": "maintained",
            "aws_read_catalog_digest": catalog.digest,
        }
        manifests.append(
            CapabilityManifestV3(**fields, manifest_digest=canonical_digest(fields))
        )
    return tuple(manifests)


def _aws_manifests():
    implementation_digest = _aws_implementation_digest()
    declarations = (
        (
            "aws_check_connection",
            "Check the configured AWS role identity. This explicit readiness check is not selected by a model.",
            AwsCheckArguments,
            AwsCheckResult,
            ("get_caller_identity",),
            (),
            {
                "timeout_seconds": 30,
                "max_requests": 8,
                "max_http_response_bytes": 2 * 1024 * 1024,
                "max_model_result_bytes": 16 * 1024,
            },
        ),
        (
            "aws_s3_bucket_storage",
            "Read daily CloudWatch storage metrics for one S3 bucket allowed by the project's AWS role and retain the exact normalized observation.",
            AwsStorageArgumentsV2,
            AwsStorageResultV2,
            ("get_caller_identity", "get_bucket_location", "get_metric_data"),
            (OutputPolicy(name="s3-bucket-storage.json", mutability="immutable"),),
            {
                "timeout_seconds": 30,
                "max_requests": 8,
                "max_metric_queries": 64,
                "max_datapoints": 1024,
                "max_http_response_bytes": 2 * 1024 * 1024,
                "max_observation_bytes": 64 * 1024,
                "max_model_result_bytes": 16 * 1024,
            },
        ),
    )
    manifests = []
    for (
        capability_id,
        description,
        arguments,
        result,
        operations,
        outputs,
        limits,
    ) in declarations:
        output_schema = result.model_json_schema()
        fields = {
            "schema_version": 2,
            "id": capability_id,
            "version": "2.0.0",
            "implementation_digest": implementation_digest,
            "description": description,
            "input_schema": arguments.model_json_schema(),
            "output_schema": output_schema,
            "effect": "read_only_external",
            "enablement_requirements": ("operator_enabled", "connector_configured"),
            "limits": limits,
            "outputs": tuple(output.model_dump(mode="json") for output in outputs),
            "connector_kinds": ("aws",),
            "operations": operations,
            "target_kinds": (),
            "execution_kind": "maintained",
        }
        manifests.append(
            CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))
        )
    return tuple(manifests)


def _workspace_manifests() -> tuple[CapabilityManifestLike, ...]:
    implementation_digest = _local_implementation_digest()
    # Review S1: the ten workspace capabilities collapsed to five. The four
    # read operations declare one manifest (``workspace_read``) and the three
    # filesystem operations another (``workspace_fs``); both merged manifests
    # are schema version 2 so they can fill ``operations``. Their limits are
    # the UNION of the merged operations' limits - every named key kept at
    # the value any merged operation declared - so no cap was loosened.
    declarations = (
        (
            "workspace_read",
            "Read or search this conversation's workspace: list directories, read bounded numbered file lines, glob patterns, and grep text files.",
            "read_only_local",
            ("list_dir", "read_file", "glob", "grep"),
            WorkspaceReadArguments,
            WorkspaceReadResult,
            {
                "max_page_size": 500,
                "default_read_bytes": 12 * 1024,
                "max_read_bytes": 16 * 1024,
                "max_results": 500,
                "max_matches": 200,
                "max_model_result_bytes": 16 * 1024,
            },
        ),
        (
            "workspace_fs",
            "Manage directories and entries in this conversation's workspace: create directories, move or rename entries, and delete files or directories.",
            "mutating_local",
            ("mkdir", "move", "delete"),
            WorkspaceFsArguments,
            WorkspaceFsResult,
            {"max_model_result_bytes": 16 * 1024},
        ),
    )
    manifests = []
    for (
        capability_id,
        description,
        effect,
        operations,
        arguments,
        result,
        limits,
    ) in declarations:
        fields = {
            "schema_version": 2,
            "id": capability_id,
            "version": "1.0.0",
            "implementation_digest": implementation_digest,
            "description": description,
            "input_schema": arguments.model_json_schema(),
            "output_schema": result.model_json_schema(),
            "effect": effect,
            "enablement_requirements": ("operator_enabled", "conversation_workspace"),
            "limits": limits,
            "outputs": (),
            "connector_kinds": (),
            "operations": operations,
            "target_kinds": (),
            "execution_kind": "maintained",
        }
        manifests.append(
            CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))
        )
    # The three capabilities that kept their own door stay schema version 1,
    # byte-identical to their pre-merge declarations.
    unchanged = (
        (
            "workspace_write_file",
            "mutating_local",
            WorkspaceWriteFileArguments,
            WorkspaceWriteFileResult,
            {"max_model_result_bytes": 16 * 1024},
        ),
        (
            "workspace_edit_file",
            "mutating_local",
            WorkspaceEditFileArguments,
            WorkspaceEditFileResult,
            {"max_model_result_bytes": 16 * 1024},
        ),
        (
            "workspace_register_artifact",
            "mutating_local",
            WorkspaceRegisterArtifactArguments,
            WorkspaceRegisterArtifactResult,
            {"max_model_result_bytes": 16 * 1024},
        ),
    )
    for capability_id, effect, arguments, result, limits in unchanged:
        # Review C5: only the register capability declares an output alias, so
        # a plan step can name the registered file as its deliverable; every
        # other workspace capability stays output-free and cannot.
        outputs = (
            (
                OutputPolicy(
                    name="workspace-file", mutability="immutable"
                ).model_dump(mode="json"),
            )
            if capability_id == "workspace_register_artifact"
            else ()
        )
        fields = {
            "schema_version": 1,
            "id": capability_id,
            "version": "1.0.0",
            "implementation_digest": implementation_digest,
            "input_schema": arguments.model_json_schema(),
            "output_schema": result.model_json_schema(),
            "effect": effect,
            "enablement_requirements": ("operator_enabled", "conversation_workspace"),
            "limits": limits,
            "outputs": outputs,
            "execution_kind": "maintained",
            "credential_binding_ref": None,
        }
        manifests.append(
            CapabilityManifest(**fields, manifest_digest=canonical_digest(fields))
        )
    return tuple(manifests)


def _sandbox_manifest() -> CapabilityManifest:
    """The credential-free, operator-provisioned sandbox analysis capability."""
    # Late import: the analysis tool resolves installed manifests for dispatch.
    from src.openship.sandboxes.tool import AnalysisArguments, AnalysisResult

    fields = {
        "schema_version": 1,
        "id": "sandbox_analysis",
        "version": "1.0.0",
        "implementation_digest": _sandbox_implementation_digest(),
        "input_schema": AnalysisArguments.model_json_schema(),
        "output_schema": AnalysisResult.model_json_schema(),
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled", "sandbox_runtime"),
        "limits": {
            "timeout_seconds": 30,
            "max_source_bytes": 256 * 1024,
            "max_input_bytes": 8 * 1024 * 1024,
            "max_total_input_bytes": 16 * 1024 * 1024,
            "max_inputs": 8,
            "max_output_bytes": 4 * 1024 * 1024,
            "max_total_output_bytes": 8 * 1024 * 1024,
            "max_outputs": 8,
            "max_model_result_bytes": 16 * 1024,
        },
        "outputs": (
            OutputPolicy(name="sandbox-output", mutability="immutable").model_dump(
                mode="json"
            ),
        ),
        "execution_kind": "maintained",
        "credential_binding_ref": None,
    }
    return CapabilityManifest(
        **fields, manifest_digest=canonical_digest(fields)
    )


def _download_manifest() -> CapabilityManifest:
    from src.openship.capabilities.definitions import implementation_digest_for
    from src.openship.tools.download.contracts import DownloadArguments, DownloadResult

    fields = {
        "schema_version": 1, "id": "download_file", "version": "1.0.0",
        "implementation_digest": implementation_digest_for((
            "src/openship/tools/download/contracts.py",
            "src/openship/tools/download/tool.py",
            "src/openship/tools/download/transport.py",
            "src/openship/artifacts/filesystem.py",
            "src/openship/capabilities/contracts.py",
            "src/openship/execution/network.py",
            "src/openship/execution/publication.py",
            "src/openship/execution/gateway.py",
        )),
        "input_schema": DownloadArguments.model_json_schema(),
        "output_schema": DownloadResult.model_json_schema(),
        "effect": "read_only_external", "enablement_requirements": ("operator_enabled",),
        "limits": {"timeout_seconds": 30, "max_model_result_bytes": 16 * 1024},
        "outputs": (OutputPolicy(name="download", mutability="immutable").model_dump(mode="json"),),
        "execution_kind": "maintained", "credential_binding_ref": None,
    }
    return CapabilityManifest(**fields, manifest_digest=canonical_digest(fields))


def _python_manifest() -> CapabilityManifest:
    from src.openship.capabilities.definitions import implementation_digest_for
    from src.openship.sandboxes.python_tool import PythonArguments, PythonResult

    fields = {
        "schema_version": 1, "id": "python_execute", "version": "1.0.0",
        "implementation_digest": implementation_digest_for((
            "src/openship/sandboxes/python_tool.py", "src/openship/sandboxes/client.py",
            "src/openship/sandboxes/contracts.py", "src/openship/sandboxes/tool.py",
            "src/openship/sandboxes/sessions.py", "src/openship/sandboxes/outputs.py",
            "src/openship/sandboxes/profiles.py", "src/openship/sandboxes/profile_schema.py",
            "src/openship/execution/admission.py", "src/openship/execution/gateway.py",
            "src/openship/execution/publication.py", "src/openship/artifacts/filesystem.py",
        )),
        # Review C4 / plan Task 21: the sandbox mounts the conversation's
        # read-write /workspace tree, so this call is a local mutation, never an
        # ad-hoc read-only read. The label is security semantics only; the
        # gateway serves it on the dispatch branch via the definition's
        # dispatch_surface, so relabelling does not move it in process.
        "input_schema": PythonArguments.model_json_schema(),
        "output_schema": PythonResult.model_json_schema(),
        "effect": "mutating_local", "enablement_requirements": ("operator_enabled", "sandbox_runtime"),
        "limits": {"timeout_seconds": 30, "max_model_result_bytes": 256 * 1024},
        "outputs": (OutputPolicy(name="python-output", mutability="immutable").model_dump(mode="json"),),
        "execution_kind": "maintained", "credential_binding_ref": None,
    }
    return CapabilityManifest(**fields, manifest_digest=canonical_digest(fields))


def _web_fetch_manifest() -> CapabilityManifest:
    from src.openship.capabilities.definitions import implementation_digest_for
    from src.openship.tools.web_fetch.contracts import (
        WebFetchArguments,
        WebFetchObservation,
    )

    fields = {
        "schema_version": 1,
        "id": "web_fetch",
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(
            (
                "src/openship/tools/web_fetch/__init__.py",
                "src/openship/tools/web_fetch/contracts.py",
                "src/openship/tools/web_fetch/tool.py",
                "src/openship/capabilities/contracts.py",
                "src/openship/execution/network.py",
                "src/openship/execution/publication.py",
                "src/openship/execution/gateway.py",
            )
        ),
        "input_schema": WebFetchArguments.model_json_schema(),
        "output_schema": WebFetchObservation.model_json_schema(),
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled",),
        "limits": {
            "timeout_seconds": 30,
            "max_http_response_bytes": 512 * 1024,
            "max_model_result_bytes": 64 * 1024,
        },
        "outputs": (),
        "execution_kind": "maintained",
        "credential_binding_ref": None,
    }
    return CapabilityManifest(**fields, manifest_digest=canonical_digest(fields))


def list_capability_manifests() -> tuple[CapabilityManifestLike, ...]:
    from src.openship.capabilities.definitions import registered_tool_definitions

    builtins: tuple[CapabilityManifestLike, ...] = (
        _search_manifest("brave_web_search", "brave"),
        _search_manifest("tavily_web_search", "tavily"),
        *_workspace_manifests(),
        *_aws_manifests(),
        *_aws_discovery_manifests(),
        _s3_metadata_manifest(),
        _sandbox_manifest(),
        _download_manifest(),
        _python_manifest(),
        _web_fetch_manifest(),
    )
    registered = tuple(entry.manifest for entry in registered_tool_definitions())
    return (*builtins, *registered)


def list_installed_tool_definitions() -> tuple[CapabilityManifestLike, ...]:
    """List maintained definitions installed by this distribution."""
    return list_capability_manifests()


def list_capabilities(
    *,
    enabled_ids: frozenset[str] | None = None,
    deployment_restricted_ids: frozenset[str] | None = None,
    availability: Mapping[str, bool | tuple[bool, str | None]] | None = None,
    credential_check: Callable[[str], bool] = credential_binding_present,
) -> tuple[CapabilitySummary, ...]:
    """Return a public, secret-free view of installed maintained capabilities."""
    if enabled_ids is None:
        from src.openship.config import settings

        enabled_ids = settings.enabled_tool_ids
    manifests = list_installed_tool_definitions()
    if deployment_restricted_ids is None:
        from src.openship.config import settings

        ceiling = settings.tool_enabled_ceiling
        deployment_restricted_ids = (
            frozenset(item.id for item in manifests) - ceiling
            if ceiling is not None
            else frozenset()
        )
    summaries = []
    for manifest in manifests:
        enabled = manifest.id in enabled_ids
        if not enabled:
            available, reason = (
                (False, "deployment_restricted")
                if manifest.id in deployment_restricted_ids
                else (False, "disabled")
            )
        elif availability is not None:
            observed = availability.get(manifest.id, (False, "runtime_unavailable"))
            if isinstance(observed, tuple):
                available, reason = observed
            else:
                available = observed
                reason = None if available else "runtime_unavailable"
            if not available and reason not in (
                "disabled",
                "missing_credentials",
                "runtime_unavailable",
            ):
                reason = "runtime_unavailable"
        elif (
            getattr(manifest, "credential_binding_ref", None)
            or legacy_credential_binding(manifest.id)
        ) and not credential_check(
            getattr(manifest, "credential_binding_ref", None)
            or legacy_credential_binding(manifest.id)
        ):
            available, reason = False, "missing_credentials"
        else:
            available, reason = True, None
        summaries.append(
            CapabilitySummary(
                id=manifest.id,
                version=manifest.version,
                manifest_digest=manifest.manifest_digest,
                input_schema=manifest.input_schema,
                output_schema=manifest.output_schema,
                effect=manifest.effect,
                enabled=enabled,
                deployment_restricted=manifest.id in deployment_restricted_ids,
                available=available,
                unavailable_reason=reason,
            )
        )
    return tuple(summaries)


def resolve_capability(
    ref: CapabilityRef, enabled_ids: frozenset[str]
) -> CapabilityManifestLike:
    current = next(
        (item for item in list_capability_manifests() if item.id == ref.id), None
    )
    if current is None:
        raise CapabilityError("unknown")
    manifest = current
    if current.version != ref.version or current.manifest_digest != ref.manifest_digest:
        legacy = next(
            (
                item
                for item in list_legacy_search_manifests()
                if item.id == ref.id
                and item.version == ref.version
                and item.manifest_digest == ref.manifest_digest
            ),
            None,
        )
        if legacy is None:
            raise CapabilityError("changed")
        manifest = legacy
    if manifest.id not in enabled_ids:
        raise CapabilityError("disabled")
    require_phase4_dispatchable(manifest)
    return manifest


def require_phase4_dispatchable(manifest: CapabilityManifestLike) -> None:
    if manifest.execution_kind != "maintained":
        raise CapabilityError("unsupported_execution")
    if any(output.mutability != "immutable" for output in manifest.outputs):
        raise CapabilityError("mutable_output")
