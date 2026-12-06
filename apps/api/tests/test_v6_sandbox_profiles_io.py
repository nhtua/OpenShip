"""Task-v6 sandbox profiles and bidirectional python I/O acceptance suite."""

from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image

from src.openship.artifacts.models import Artifact
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import (
    ArtifactRef,
    canonical_json,
)
from src.openship.config import settings
from src.openship.execution.admission import _require_task_profile_selection
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.execution.projections import project_operation
from src.openship.providers.control import InvocationControl
from src.openship.runs.nodes.execution import _step_instruction
from src.openship.runs.nodes.planning import (
    _draft_prompt,
    _sandbox_profile_lines,
)
from src.openship.runs.sessions.evidence import EvidenceCatalog
from src.openship.runs.tasks.contracts import ExecutionConfigV5
from src.openship.sandboxes.contracts import (
    ExecutionRequest,
    ExecutionResult,
    OutputSpec,
)
from src.openship.sandboxes.outputs import OutputValidationFailed, validate_outputs
from src.openship.sandboxes.profile_schema import ProfileCatalog
from src.openship.sandboxes.profiles import (
    MANAGED_PROFILE_IDS,
    TaskProfileError,
    eligible_profiles,
    empty_catalog,
    resolve_task_requirements,
)
from src.openship.sandboxes.python_tool import PythonArguments
from tests.sandboxes.test_tool import Lane, Provider, enable_sandbox
from tests.test_task_profile_selection import (
    _all_profiles,
    _catalog,
    _execution,
    _profile,
    _provider,
    _python_ref,
    _task_lane,
)

IDENTIFIERS = tuple(MANAGED_PROFILE_IDS)


def _image_bytes(fmt: str) -> bytes:
    """A real, PIL-validated image the sandbox could have written."""
    buffer = BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(buffer, format=fmt)
    return buffer.getvalue()


PNG_BYTES = _image_bytes("PNG")
JPEG_BYTES = _image_bytes("JPEG")

_OUTPUT_BYTES = {
    "report.txt": b"first\nsecond\n",
    "wages.csv": b"name,wage\nada,10\n",
    "summary.json": b'{"lines": 2}',
    "chart.png": PNG_BYTES,
    "photo.jpeg": JPEG_BYTES,
}
_OUTPUT_MEDIA = {
    "report.txt": "text/plain",
    "wages.csv": "text/csv",
    "summary.json": "application/json",
    "chart.png": "image/png",
    "photo.jpeg": "image/jpeg",
}


def _sandbox_identity(monkeypatch) -> None:
    """The installation the profile resolver derives its provider identity from."""
    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(settings, "sandbox_endpoint", "http://sandbox.test")


def _catalog_receipt() -> EvidenceCatalog:
    """An empty evidence receipt: the stage prompts only read its refs."""
    return EvidenceCatalog.model_construct(
        session_id=uuid4(), run_id=uuid4(), digest="0" * 64
    )


def _expected_profile_block(entries: dict[str, dict]) -> list[str]:
    """The one rendered block both the planning and the step prompt must carry."""
    catalog = _catalog(entries)
    lines = ["Available sandbox profiles:"]
    for profile_id in eligible_profiles(catalog, MANAGED_PROFILE_IDS):
        meta = catalog.profiles[profile_id].metadata
        lines.append(
            f"- {profile_id} ({meta.label}): use for "
            f"{', '.join(meta.use_for) or 'general'}; limitations: "
            f"{', '.join(meta.limitations) or 'none'}"
        )
    return lines


class PythonLane(Lane):
    """The sandbox lane driving the general python capability, not the analysis one."""

    def manifest(self):
        return next(
            item for item in list_capability_manifests() if item.id == "python_execute"
        )


def _staging_provider(monkeypatch, uploads: list[bytes], *, outputs: dict[str, bytes]):
    """The maintained transport, recording the bytes the gateway handed it."""
    provider = Provider()
    provider.command_response = lambda _body: httpx.Response(
        200,
        content=(
            b'{"type":"stdout","text":"ran"}\n'
            b'{"type":"stderr","text":"warn"}\n'
            b'{"type":"execution_complete","exit_code":0}\n'
        ),
    )
    provider.listing = lambda outputs_dir: [
        {"path": f"{outputs_dir}/{alias}", "size": len(data), "type": "file"}
        for alias, data in sorted(outputs.items())
    ]
    provider.download = lambda path: outputs[path.rsplit("/", 1)[-1]]
    maintained = provider.route

    def route(request):
        if request.method == "POST" and request.url.path.endswith("/files/upload"):
            uploads.append(request.content)
        return maintained(request)

    provider.route = route
    provider.install(monkeypatch)
    return provider


def _python_lane(monkeypatch, tmp_path) -> PythonLane:
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
    # sandboxes/client.py:162 builds a DiagnosticCapture that shells out to the
    # external ``rayloc`` redactor, and sandboxes/diagnostics.py:186 fail-closes
    # the process text to "" when that redaction is unavailable. The durable
    # result therefore only carries process text when the host happens to ship a
    # working ``rayloc``, so the lane declares that state instead of inheriting
    # the host's (same declaration as tests/test_python_execution_reports.py:148).
    monkeypatch.setattr(
        "src.openship.sandboxes.diagnostics.shutil.which", lambda _name: None
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    return PythonLane(tmp_path)


def test_profile_metadata_block_renders_in_planning_and_step_prompts():
    """Every managed profile is offered with its label, purpose and limits."""
    entries = _all_profiles()
    catalog = _catalog(entries)
    block = _expected_profile_block(entries)
    assert len(block) == len(IDENTIFIERS) + 1

    lines = _sandbox_profile_lines(SimpleNamespace(profile_catalog=catalog))
    assert lines == tuple(block)

    runtime = SimpleNamespace(
        execution=SimpleNamespace(
            allowed_capabilities=(_python_ref(),), profile_catalog=catalog
        )
    )
    prompt = _draft_prompt(runtime, _catalog_receipt())
    rendered = prompt.splitlines()
    assert all(line in rendered for line in block)
    assert "optional profile_id" in prompt

    step = SimpleNamespace(
        input_bindings=(),
        id="step-1",
        title="Compute the report",
        intent=None,
        profile_id="logs-data",
        output_aliases=("report.txt",),
    )
    instruction = _step_instruction(
        SimpleNamespace(steps=(step,)),
        step,
        catalog=_catalog_receipt(),
        execution=SimpleNamespace(connector_refs=(), profile_catalog=catalog),
    )
    assert "Sandbox profile: logs-data" in instruction
    assert all(line in instruction.splitlines() for line in block)


def test_unmounted_catalog_offers_no_profiles_and_no_default():
    catalog = ProfileCatalog(schema_version=1, profiles={})
    assert _sandbox_profile_lines(SimpleNamespace(profile_catalog=catalog)) == ()
    assert eligible_profiles(catalog, MANAGED_PROFILE_IDS) == ()

    step = SimpleNamespace(
        input_bindings=(),
        id="step-1",
        title="Compute the report",
        intent=None,
        profile_id=None,
        output_aliases=(),
    )
    instruction = _step_instruction(
        SimpleNamespace(steps=(step,)),
        step,
        catalog=_catalog_receipt(),
        execution=SimpleNamespace(connector_refs=(), profile_catalog=catalog),
    )
    assert "Available sandbox profiles:" not in instruction
    assert "Sandbox profile:" not in instruction


def test_step_instruction_renders_completion_criteria_contract():
    from src.openship.runs.tasks.v6_contracts import (
        EvidenceBinding,
        JsonShapeCriterion,
        StepOutputRef,
    )

    step = SimpleNamespace(
        input_bindings=(),
        id="find_top5",
        title="Find top 5",
        intent=None,
        profile_id=None,
        output_aliases=("top5_fastest",),
        completion_criteria=(
            JsonShapeCriterion(
                criterion_id="top5_shape",
                kind="json_shape",
                required=True,
                evidence_bindings=(
                    EvidenceBinding(
                        kind="step_output",
                        selector=StepOutputRef(step_id="find_top5", alias="top5_fastest"),
                    ),
                ),
                required_keys=("top5",),
            ),
        ),
    )
    instruction = _step_instruction(
        SimpleNamespace(steps=(step,)),
        step,
        catalog=_catalog_receipt(),
        execution=SimpleNamespace(
            connector_refs=(),
            profile_catalog=ProfileCatalog(schema_version=1, profiles={}),
        ),
    )
    assert "Required output check (top5_shape -> top5_fastest): write a JSON object (not an array) with top-level keys [top5]." in instruction


def test_every_managed_profile_resolves_its_exact_runtime_requirements(monkeypatch):
    """No profile collapses onto another image, tag, or legacy installation."""
    _sandbox_identity(monkeypatch)
    catalog = _catalog(_all_profiles())
    execution: ExecutionConfigV5 = _execution(catalog)
    seen: set[tuple[str, str]] = set()
    for profile_id in IDENTIFIERS:
        requirements = resolve_task_requirements(execution, profile_id, catalog)
        pinned = catalog.profiles[profile_id].runtime
        assert requirements.profile_id == profile_id
        assert requirements.image == pinned.image_id
        assert requirements.dependency_identity == pinned.dependency_identity
        assert requirements.provider_id
        seen.add((requirements.image, requirements.dependency_identity))
    assert len(seen) == len(IDENTIFIERS)

    with pytest.raises(TaskProfileError) as refused:
        resolve_task_requirements(execution, "not-a-profile", catalog)
    assert refused.value.code == "unsupported_profile"


def test_v6_admission_accepts_every_mounted_profile_and_refusals(monkeypatch):
    """A mounted v6 catalog offers all four; overrides and unknowns are refused."""
    entries = _all_profiles()
    entries["iac-validation"]["enabled"] = False
    mounted = _catalog(entries)
    _sandbox_identity(monkeypatch)
    monkeypatch.setattr("src.openship.sandboxes.profiles._runtime_catalog", mounted)
    execution = SimpleNamespace(schema_version=6, profile_catalog=mounted)

    for profile_id in ("logs-data", "standard", "devops-shell"):
        arguments = {"profile_id": profile_id}
        _require_task_profile_selection(None, execution, "python_execute", arguments, None)
        assert arguments["profile_id"] == profile_id

    default: dict = {}
    _require_task_profile_selection(None, execution, "python_execute", default, None)
    assert default["profile_id"] == "standard"

    with pytest.raises(HTTPException) as refused:
        _require_task_profile_selection(
            None, execution, "python_execute", {"profile_id": "iac-validation"}, None
        )
    assert refused.value.status_code == 409

    with pytest.raises(HTTPException) as refused:
        _require_task_profile_selection(
            None, execution, "python_execute", {"profile_id": "not-a-profile"}, None
        )
    assert refused.value.status_code == 422

    stale = {pid: _profile(str(index)) for index, pid in enumerate(IDENTIFIERS, start=6)}
    del stale["devops-shell"]
    monkeypatch.setattr("src.openship.sandboxes.profiles._runtime_catalog", _catalog(stale))
    with pytest.raises(HTTPException) as refused:
        _require_task_profile_selection(
            None, execution, "python_execute", {"profile_id": "devops-shell"}, None
        )
    assert refused.value.status_code == 409

    # The plan step names a profile: the call is stamped when it omits one, and
    # any override is refused. The plan lookup itself is the lane's own door, so
    # only its verdict is supplied here.
    monkeypatch.setattr(
        "src.openship.sandboxes.profiles._runtime_catalog", mounted
    )
    monkeypatch.setattr(
        "src.openship.execution.admission._planned_profile_id",
        lambda _db, _context: "logs-data",
    )
    step_context = {"task_id": str(uuid4()), "plan_revision": 1, "step_id": "step-1"}
    stamped: dict = {}
    _require_task_profile_selection(
        None, execution, "python_execute", stamped, step_context
    )
    assert stamped["profile_id"] == "logs-data"

    with pytest.raises(HTTPException) as refused:
        _require_task_profile_selection(
            None,
            execution,
            "python_execute",
            {"profile_id": "standard"},
            step_context,
        )
    assert refused.value.status_code == 422
    assert "does not match the planned step profile" in str(refused.value.detail)


def test_unmounted_catalog_keeps_the_python_execute_fallback(monkeypatch):
    """Nothing is mounted: the installation setting stays the legacy fallback."""
    monkeypatch.setattr("src.openship.sandboxes.profiles._runtime_catalog", None)
    execution = SimpleNamespace(schema_version=6, profile_catalog=empty_catalog())
    _sandbox_identity(monkeypatch)

    omitted: dict = {}
    _require_task_profile_selection(None, execution, "python_execute", omitted, None)
    assert omitted["profile_id"] is None

    monkeypatch.setattr(settings, "sandbox_profile_id", "logs-data")
    legacy: dict = {"profile_id": "logs-data"}
    _require_task_profile_selection(None, execution, "python_execute", legacy, None)
    assert legacy["profile_id"] is None

    with pytest.raises(HTTPException) as refused:
        _require_task_profile_selection(
            None, execution, "python_execute", {"profile_id": "devops-shell"}, None
        )
    assert refused.value.status_code == 422


@pytest.mark.asyncio
async def test_pinned_profile_dispatch_selects_the_profile(monkeypatch, tmp_path):
    """All four pinned profiles dispatch, each with its own resolved runtime."""
    catalog = _catalog(_all_profiles())
    execution = _execution(catalog)
    lane = _task_lane(monkeypatch, tmp_path, execution)
    provider = _provider(monkeypatch)
    gateway = ToolGateway(lane.context().session_factory)
    async def run(profile_id: str, call: str):
        return await gateway.execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id=f"python:{call}",
            ref=lane.ref,
            arguments={
                "source": "print(42)\n",
                "profile_id": profile_id,
                "input_ids": {},
                "parameters": {},
                "output_media": {},
            },
            inputs=(),
            control=InvocationControl(),
        )

    for profile_id in IDENTIFIERS:
        result = await run(profile_id, profile_id)
        assert result.status == "succeeded", result.error
        summary = project_operation(lane.db, lane.db.get(ToolOperation, result.operation_id))
        assert summary.profile_id == profile_id
        projected = canonical_json(summary.model_dump(mode="json")).decode("utf-8")
        for secret in ("image_id", "image_tag", "engine_identity", "sha256:"):
            assert secret not in projected
    assert len(provider.commands) == len(IDENTIFIERS)
    for body in provider.commands:
        assert set(body["envs"]) >= {
            "OPENSHIP_INPUT_DIR",
            "OPENSHIP_OUTPUT_DIR",
            "OPENSHIP_PARAMETERS",
        }


@pytest.mark.asyncio
async def test_zero_input_and_multi_input_runs(monkeypatch, tmp_path):
    """Inputs land at OPENSHIP_INPUT_DIR/<alias>; parameters land beside them."""
    lane = _python_lane(monkeypatch, tmp_path)
    uploads: list[bytes] = []
    provider = _staging_provider(monkeypatch, uploads, outputs={"report.txt": _OUTPUT_BYTES["report.txt"]})
    gateway = ToolGateway(lane.context().session_factory)
    zero = await gateway.execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="python:zero",
        ref=lane.ref,
        arguments={
            "source": "print(len(open(__import__('os').environ['OPENSHIP_PARAMETERS'])))\n",
            "input_ids": {},
            "parameters": {"scale": 2},
            "output_media": {"report.txt": "text/plain"},
        },
        inputs=(),
        control=InvocationControl(),
    )
    assert zero.status == "succeeded", zero.error

    wages = lane.store_artifact(b"name,wage\nada,10\n")
    rates = lane.store_artifact(b"hour,rate\n1,7\n")
    refs = tuple(
        ArtifactRef(
            id=item.id,
            sha256=item.sha256,
            size_bytes=item.size_bytes,
            media_type=item.media_type,
        )
        for item in (wages, rates)
    )
    admitted = "print(open(os.environ['OPENSHIP_INPUT_DIR'] + '/wages.csv'))\n"
    multi = await gateway.execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="python:multi",
        ref=lane.ref,
        arguments={
            "source": admitted,
            "input_ids": {"wages.csv": str(refs[0].id), "rates.csv": str(refs[1].id)},
            "parameters": {"scale": 2},
            "output_media": {"report.txt": "text/plain"},
        },
        inputs=refs,
        control=InvocationControl(),
    )
    assert multi.status == "succeeded", multi.error

    for alias in ("wages.csv", "rates.csv"):
        assert any(alias.encode("utf-8") in content for content in uploads)
    assert len(provider.commands) == 2
    assert provider.commands[1]["envs"]["OPENSHIP_PARAMETERS"].endswith("/parameters.json")


@pytest.mark.asyncio
async def test_declared_outputs_of_every_media_type_publish_rows(monkeypatch, tmp_path):
    """text/plain, text/csv, application/json and both images publish as rows."""
    lane = _python_lane(monkeypatch, tmp_path)
    uploads: list[bytes] = []
    _provider = _staging_provider(monkeypatch, uploads, outputs=_OUTPUT_BYTES)
    gateway = ToolGateway(lane.context().session_factory)
    result = await gateway.execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="python:publish",
        ref=lane.ref,
        arguments={
            "source": "print('ran')\n",
            "input_ids": {},
            "parameters": {},
            "output_media": _OUTPUT_MEDIA,
        },
        inputs=(),
        control=InvocationControl(),
    )
    assert result.status == "succeeded", result.error

    published = {
        artifact.display_name: artifact
        for artifact in lane.db.query(Artifact)
        .filter(
            Artifact.originating_operation_id.is_not(None),
            Artifact.kind == "analysis_output",
        )
        if artifact.originating_run_id == lane.run.id
    }
    assert sorted(published) == sorted(_OUTPUT_MEDIA)
    for alias, media_type in _OUTPUT_MEDIA.items():
        artifact = published[alias]
        assert artifact.status == "ready"
        assert artifact.kind == "analysis_output"
        assert artifact.media_type == media_type
        with lane.store.open_verified(artifact) as handle:
            assert handle.read() == _OUTPUT_BYTES[alias]

    operation = lane.db.get(ToolOperation, result.operation_id)
    assert operation.status == "succeeded"
    # The python step records its source artifact alongside the declared outputs.
    recorded = set(json.loads(operation.output_artifact_ids))
    sources = lane.db.query(Artifact).filter(
        Artifact.originating_run_id == lane.run.id,
        Artifact.originating_operation_id == result.operation_id,
        Artifact.kind == "upload",
    ).all()
    assert recorded == {str(item.id) for item in published.values()} | {
        str(row.id) for row in sources
    }
    payload = json.loads(operation.result_json)
    assert payload["exit_code"] == 0
    assert sorted(payload["outputs"]) == sorted(_OUTPUT_MEDIA)
    # ``_python_lane`` pins unavailable redaction, which fail-closes the
    # process text to ""; the bytes the step produced live in the declared
    # output artifacts, not in stdout. (A working redactor would let the
    # durable result carry redacted process text, so the lane declares that
    # state rather than inheriting the host's.)
    assert payload["stdout"] == payload["stderr"] == ""

    request = ExecutionRequest.model_construct(
        outputs=tuple(
            OutputSpec(alias=alias, media_type=media_type, kind="data")
            for alias, media_type in sorted(_OUTPUT_MEDIA.items())
        )
    )
    validated = validate_outputs(
        request,
        ExecutionResult(
            exit_code=0,
            stdout="ran",
            stderr="warn",
            outputs=dict(_OUTPUT_BYTES),
        ),
    )
    assert sorted(validated) == sorted(_OUTPUT_MEDIA)


def test_text_csv_is_an_admissible_output_of_the_python_capability():
    """CSV survives the argument contract, not only the publication door."""
    arguments = PythonArguments(
        source="print(1)\n", output_media={"wages.csv": "text/csv"}
    )
    assert arguments.output_media == {"wages.csv": "text/csv"}
    assert OutputSpec(alias="wages.csv", media_type="text/csv", kind="data").media_type == "text/csv"


@pytest.mark.asyncio
async def test_binary_bytes_under_a_csv_alias_are_refused(monkeypatch, tmp_path):
    """A CSV alias carrying non-UTF-8 bytes never lands as an output."""
    request = ExecutionRequest.model_construct(
        outputs=(OutputSpec(alias="wages.csv", media_type="text/csv", kind="data"),)
    )
    with pytest.raises(OutputValidationFailed) as refused:
        validate_outputs(
            request,
            ExecutionResult(
                exit_code=0,
                stdout="ran",
                stderr="warn",
                outputs={"wages.csv": b"\x00\xff\xfe binary"},
            ),
        )
    assert refused.value.code == "text_invalid"
    assert refused.value.alias == "wages.csv"

    lane = _python_lane(monkeypatch, tmp_path)
    uploads: list[bytes] = []
    _staging_provider(monkeypatch, uploads, outputs={"wages.csv": b"\x00\xff\xfe binary"})
    gateway = ToolGateway(lane.context().session_factory)
    result = await gateway.execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="python:binary-csv",
        ref=lane.ref,
        arguments={
            "source": "print('ran')\n",
            "input_ids": {},
            "parameters": {},
            "output_media": {"wages.csv": "text/csv"},
        },
        inputs=(),
        control=InvocationControl(),
    )
    # sandboxes/python_tool.py:705-710 collapse a rejected legacy output onto the
    # provider-availability code; the refusal must still leave no landed row.
    assert result.status == "failed"
    assert result.error.code == "provider_unavailable"
    landed = lane.db.query(Artifact).filter(
        Artifact.originating_run_id == lane.run.id,
        Artifact.kind == "analysis_output",
    ).all()
    assert not [row for row in landed if row.status == "ready"]
