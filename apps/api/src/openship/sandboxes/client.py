"""Authenticated OpenSandbox lifecycle request boundary."""

import asyncio
import hashlib
import json
import posixpath
from datetime import datetime
from typing import Literal
from uuid import uuid4

import httpx

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.capabilities.contracts import canonical_json
from src.openship.config import settings
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import ProviderError

from .contracts import (
    ExecutionRequest,
    ExecutionResult,
    PreparedFiles,
    RuntimeRequirements,
    SandboxHandle,
)
from .diagnostics import DiagnosticCapture, SanitizedDiagnostics
from .outputs import OutputValidationFailed, validate_outputs
from .reports import (
    PythonExecutionReportV1,
    PythonProcessObservationV1,
    bind_python_execution_report,
    observe_python_process,
)


class SandboxUnavailable(Exception):
    """Safe provider failure; never includes credentials or provider bodies."""

    execution_report: PythonExecutionReportV1 | None = None


class SandboxCommandUncertain(SandboxUnavailable):
    """The single command POST may have reached the provider without completion."""

    def __init__(self, message: str, *, observation=None):
        self.process_observation = observation
        self.execution_report: PythonExecutionReportV1 | None = None
        super().__init__(message)


def _bounded_findings(findings) -> tuple[str, ...]:
    iterator = iter(findings)
    retained = []
    for _ in range(8):
        try:
            retained.append(next(iterator))
        except StopIteration:
            return tuple(retained)
    try:
        next(iterator)
    except StopIteration:
        return tuple(retained)
    return (*retained[:7], "additional output findings omitted")


def _error_frame_exit_code(event: dict[str, object]) -> int | None:
    """Extract a non-zero exit code from a terminal OpenSandbox error frame."""
    payload = event.get("error")
    if not isinstance(payload, dict):
        return None
    raw_code = payload.get("exit_code")
    if type(raw_code) is int and raw_code != 0:
        return raw_code
    if payload.get("ename") == "CommandExecError":
        evalue = payload.get("evalue")
        if isinstance(evalue, str) and evalue.isdigit() and int(evalue) != 0:
            return int(evalue)
    return None


class OpenSandboxClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        http: httpx.AsyncClient,
        owns_http: bool = False,
    ):
        parsed = httpx.URL(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo:
            raise ValueError("invalid OpenSandbox endpoint")
        if not api_key.strip():
            raise ValueError("OpenSandbox key required")
        self.base_url = str(parsed).rstrip("/")
        self._headers = {"OPEN-SANDBOX-API-KEY": api_key, "Accept-Encoding": "identity"}
        self._http = http
        self._owns_http = owns_http
        self._command_uncertain = False
        self._last_process_observation: PythonProcessObservationV1 | None = None

    @property
    def command_uncertain(self) -> bool:
        return self._command_uncertain

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def create(self, requirements: RuntimeRequirements) -> SandboxHandle:
        body: dict[str, object] = {
            "image": {"uri": requirements.image},
            "entrypoint": ["/bin/sleep", "infinity"],
            "timeout": 1800,
            "resourceLimits": {"cpu": requirements.cpu, "memory": requirements.memory},
        }
        host_root = settings.workspace_host_root.strip()
        if requirements.workspace_conversation_id is not None and host_root:
            body["volumes"] = [
                {
                    "name": "workspace",
                    "host": {
                        "path": posixpath.join(host_root.rstrip("/") or "/", "workspaces")
                    },
                    "subPath": str(requirements.workspace_conversation_id),
                    "mountPath": "/workspace",
                    "readOnly": False,
                }
            ]
        try:
            response = await self._http.post(
                f"{self.base_url}/v1/sandboxes", json=body, headers=self._headers,
                # A cold create (execd-cache build plus container start) measured ~37 s
                # on the dev gateway; a 30 s window turned healthy creates into
                # ``provider_unavailable`` and the model stopped calling the sandbox.
                follow_redirects=False, timeout=60,
            )
            response.raise_for_status()
            data = response.json()
            if data["status"]["state"] != "Running":
                raise ValueError("sandbox not running")
            expires = datetime.fromisoformat(data["expiresAt"])
            if expires.tzinfo is None:
                raise ValueError("missing timezone")
            if expires <= datetime.now(expires.tzinfo):
                raise ValueError("sandbox already expired")
            return SandboxHandle(provider_id=requirements.provider_id, sandbox_id=data["id"],
                                 requirements_key=requirements.key, expires_at=expires)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise SandboxUnavailable("sandbox create interrupted") from None

    async def inspect(self, handle: SandboxHandle) -> SandboxHandle | None:
        try:
            response = await self._http.get(
                f"{self.base_url}/v1/sandboxes/{handle.sandbox_id}",
                headers=self._headers, follow_redirects=False, timeout=30,
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            data = response.json()
            if data["id"] != handle.sandbox_id or data["status"]["state"] != "Running":
                raise ValueError("sandbox not running")
            expires = datetime.fromisoformat(data["expiresAt"])
            if expires.tzinfo is None:
                raise ValueError("missing timezone")
            if expires <= datetime.now(expires.tzinfo):
                return None
            return handle.model_copy(update={"expires_at": expires})
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise SandboxUnavailable("sandbox inspection unavailable") from None

    async def execute(
        self, handle: SandboxHandle, request: ExecutionRequest,
        files: PreparedFiles, control: InvocationControl,
        *, diagnostics_mode: Literal["legacy", "typed"] = "legacy",
    ) -> ExecutionResult:
        """Execute once; legacy callers keep the historical oversized-log rule.

        Typed-report callers explicitly opt into clipping. V1-v5 tools continue
        using the default until the separately gated v6 consumer is enabled.
        """
        control.raise_if_stopped()
        self._last_process_observation = None
        task = asyncio.create_task(
            self._execute(handle, request, files, control, diagnostics_mode=diagnostics_mode)
        )
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=min(0.1, control.remaining_seconds()))
                control.raise_if_stopped()
                if control.remaining_seconds() <= 0:
                    raise SandboxUnavailable("sandbox invocation deadline exceeded")
                if done:
                    try:
                        result = task.result()
                    except SandboxUnavailable as failure:
                        observation = getattr(failure, "process_observation", None)
                        if observation is None:
                            observation = PythonProcessObservationV1(
                                completion_observed=False, exit_code=None,
                                dispatch_possible=self.command_uncertain,
                            )
                        failure.execution_report = bind_python_execution_report(
                            request, observation,
                        )
                        raise
                    observation = observe_python_process(result)
                    report = bind_python_execution_report(request, observation)
                    result = result.model_copy(update={
                        "execution_report": report.model_dump(mode="json"),
                    })
                    if diagnostics_mode == "legacy" and any(
                        item.startswith("invalid:") for item in result.output_findings
                    ):
                        raise OutputValidationFailed(
                            "declared sandbox output failed validation"
                        )
                    if diagnostics_mode == "legacy" and (
                        result.exit_code != 0
                        or result.infrastructure_error is not None
                        or result.output_findings
                    ):
                        message = "sandbox command failed"
                        if result.infrastructure_error:
                            message = result.infrastructure_error
                        elif any(item.startswith("oversized:") for item in result.output_findings):
                            message = "sandbox output exceeded limit"
                        failure = SandboxUnavailable(message)
                        failure.execution_report = report
                        raise failure
                    return result
        except BaseException as failure:
            if not task.done():
                task.cancel()
            result = await asyncio.gather(task, return_exceptions=True)
            if result and isinstance(result[0], BaseException):
                report = getattr(result[0], "execution_report", None)
                if report is None and self._last_process_observation is not None:
                    observation = self._last_process_observation.model_copy(update={
                        "infrastructure_error": "output evidence unavailable",
                    })
                    # Typed-carrier invariant: raised failures always carry a
                    # PythonExecutionReportV1 model, never a dumped dict.
                    report = bind_python_execution_report(request, observation)
                if report is not None:
                    try:
                        failure.execution_report = report
                    except (AttributeError, TypeError):
                        pass
            if result and isinstance(result[0], SandboxCommandUncertain):
                self._command_uncertain = True
            raise
        finally:
            if not task.done():
                task.cancel()
                result = await asyncio.gather(task, return_exceptions=True)
                if result and isinstance(result[0], SandboxCommandUncertain):
                    self._command_uncertain = True

    async def _execute(
        self, handle: SandboxHandle, request: ExecutionRequest,
        files: PreparedFiles, control: InvocationControl,
        *, diagnostics_mode: Literal["legacy", "typed"],
    ) -> ExecutionResult:
        control.raise_if_stopped()

        def matches(data: bytes, ref: ArtifactRef) -> bool:
            return len(data) == ref.size_bytes and hashlib.sha256(data).hexdigest() == ref.sha256

        inputs = files.inputs.copy()
        if (not matches(files.source, request.source)
                or set(inputs) != {item.alias for item in request.inputs}
                or any(not matches(inputs[item.alias], item.artifact) for item in request.inputs)):
            raise SandboxUnavailable("invalid prepared files")
        if handle.provider_id != request.requirements.provider_id or handle.requirements_key != request.requirements.key:
            raise SandboxUnavailable("incompatible sandbox")
        try:
            parameters = canonical_json(request.parameters)
        except (TypeError, ValueError, RecursionError):
            raise SandboxUnavailable("invalid parameters") from None
        if len(parameters) > 16 * 1024:
            raise SandboxUnavailable("parameters exceeded limit")
        base = f"{self.base_url}/v1/sandboxes/{handle.sandbox_id}/proxy/44772"
        directory = f"/outputs/{request.operation_id}-{uuid4()}"
        inputs_dir = f"{directory}/inputs"
        outputs_dir = f"{directory}/outputs"
        source_path = f"{directory}/main.py"
        captured = None
        completion_settled = False
        output_phase = "none"
        try:
            for attempt in range(30):
                control.raise_if_stopped()
                response = await self._http.get(
                    f"{base}/ping", headers=self._headers,
                    timeout=control.request_timeout_seconds(2), follow_redirects=False,
                )
                if response.status_code == 200:
                    break
                if response.status_code not in (502, 503, 504) or attempt == 29:
                    raise SandboxUnavailable("sandbox execution service unavailable")
                await asyncio.sleep(0.1)
            control.raise_if_stopped()
            response = await self._http.post(
                f"{base}/directories", headers=self._headers,
                json={path: {"owner": "openship", "group": "openship", "mode": 700}
                      for path in (directory, inputs_dir, outputs_dir)},
                timeout=control.request_timeout_seconds(30), follow_redirects=False,
            )
            response.raise_for_status()
            uploads = [(source_path, files.source),
                       (f"{directory}/parameters.json", parameters)]
            uploads.extend((f"{inputs_dir}/{name}", content) for name, content in inputs.items())
            for path, content in uploads:
                control.raise_if_stopped()
                metadata = json.dumps({"path": path, "owner": "openship", "group": "openship", "mode": 600})
                response = await self._http.post(
                    f"{base}/files/upload", headers=self._headers,
                    files=[("metadata", ("metadata.json", metadata, "application/json")),
                           ("file", ("input", content, "application/octet-stream"))],
                    timeout=control.request_timeout_seconds(30), follow_redirects=False,
                )
                response.raise_for_status()
            control.raise_if_stopped()
            envs = {
                "OPENSHIP_INPUT_DIR": inputs_dir,
                "OPENSHIP_OUTPUT_DIR": outputs_dir,
                "OPENSHIP_PARAMETERS": f"{directory}/parameters.json",
            }
            cwd = directory
            if request.requirements.workspace_conversation_id is not None:
                envs["OPENSHIP_WORKSPACE_DIR"] = "/workspace"
                cwd = "/workspace"
            body = {
                "argv": ["python", source_path],
                "timeout": 30000,
                "uid": 1000,
                "gid": 1000,
                "cwd": cwd,
                "envs": envs,
            }
            diagnostics = DiagnosticCapture()
            completed = False
            exit_code = None
            error_exit_code: int | None = None
            command_dispatched = False
            output_fetch_started = False
            buffer = b""

            def consume_frame(line: bytes) -> None:
                nonlocal completed, exit_code, error_exit_code
                if not line.strip():
                    return
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise SandboxUnavailable("invalid sandbox command event")
                kind = event.get("type")
                if completed:
                    raise SandboxUnavailable("sandbox event followed completion")
                if kind in ("stdout", "stderr"):
                    text = event["text"]
                    if not isinstance(text, str):
                        raise SandboxUnavailable("invalid sandbox command event")
                    diagnostics.feed(kind, text)
                elif kind == "execution_complete":
                    if type(event.get("exit_code")) is not int:
                        raise SandboxUnavailable("invalid sandbox completion")
                    completed = True
                    exit_code = event["exit_code"]
                elif kind == "error":
                    # execd emits an error frame without execution_complete on non-zero exit;
                    # retain its exit code unless a later execution_complete overrides it.
                    frame_exit_code = _error_frame_exit_code(event)
                    if frame_exit_code is not None:
                        error_exit_code = frame_exit_code
                    return
                if (
                    kind in ("stdout", "stderr")
                    and diagnostics_mode == "legacy"
                    and diagnostics.input_bytes > 256 * 1024
                ):
                    raise SandboxUnavailable("sandbox diagnostics exceeded limit")

            try:
                command_dispatched = True
                async with self._http.stream(
                    "POST", f"{base}/command", headers=self._headers, json=body,
                    timeout=control.request_timeout_seconds(35), follow_redirects=False,
                ) as response:
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise SandboxUnavailable("unsupported sandbox response encoding")
                    async for chunk in response.aiter_bytes():
                        offset = 0
                        while offset < len(chunk):
                            newline = chunk.find(b"\n", offset)
                            if newline < 0:
                                if len(buffer) + len(chunk) - offset > 2 * 1024 * 1024:
                                    raise SandboxUnavailable("sandbox diagnostics exceeded limit")
                                segment = chunk[offset:]
                                buffer += segment
                                break
                            if len(buffer) + newline - offset > 2 * 1024 * 1024:
                                raise SandboxUnavailable("sandbox diagnostics exceeded limit")
                            segment = chunk[offset:newline]
                            consume_frame(buffer + segment)
                            buffer = b""
                            offset = newline + 1
            except asyncio.CancelledError:
                if not completion_settled:
                    diagnostics.discard()
                if command_dispatched and not completion_settled:
                    self._command_uncertain = True
                raise
            except Exception as failure:
                if command_dispatched and not completion_settled:
                    self._command_uncertain = True
                    captured_partial = await diagnostics.finish(source_name="main.py")
                    observation = PythonProcessObservationV1(
                        completion_observed=False, dispatch_possible=True, exit_code=None,
                        stdout=captured_partial.stdout, stderr=captured_partial.stderr,
                        stdout_truncated=captured_partial.stdout_truncated,
                        stderr_truncated=captured_partial.stderr_truncated,
                        stdout_redacted=captured_partial.stdout_redacted,
                        stderr_redacted=captured_partial.stderr_redacted,
                        diagnostics_available=captured_partial.diagnostics_available,
                    )
                    if isinstance(failure, httpx.HTTPError):
                        raise SandboxCommandUncertain(
                            "sandbox command interrupted; completion is uncertain",
                            observation=observation,
                        ) from failure
                    if isinstance(failure, SandboxUnavailable):
                        failure.process_observation = observation
                        raise
                    wrapped = SandboxUnavailable(
                        "sandbox command interrupted; completion is uncertain"
                    )
                    wrapped.process_observation = observation
                    raise wrapped from None
                raise
            if (
                not completed
                and not buffer.strip()
                and diagnostics_mode == "typed"
                and error_exit_code is not None
            ):
                completed = True
                exit_code = error_exit_code
            if buffer.strip() or not completed:
                self._command_uncertain = True
                captured_partial = await diagnostics.finish(source_name="main.py")
                observation = PythonProcessObservationV1(
                    completion_observed=False, dispatch_possible=True, exit_code=None,
                    stdout=captured_partial.stdout, stderr=captured_partial.stderr,
                    stdout_truncated=captured_partial.stdout_truncated,
                    stderr_truncated=captured_partial.stderr_truncated,
                    stdout_redacted=captured_partial.stdout_redacted,
                    stderr_redacted=captured_partial.stderr_redacted,
                    diagnostics_available=captured_partial.diagnostics_available,
                )
                failure = SandboxUnavailable("sandbox command interrupted")
                failure.process_observation = observation
                raise failure
            completion_settled = True
            self._command_uncertain = False
            self._last_process_observation = PythonProcessObservationV1(
                completion_observed=True, dispatch_possible=True, exit_code=exit_code,
                diagnostics_available=False,
            )
            captured = await diagnostics.finish(source_name="main.py")
            self._last_process_observation = PythonProcessObservationV1(
                completion_observed=True, dispatch_possible=True, exit_code=exit_code,
                stdout=captured.stdout, stderr=captured.stderr,
                stdout_truncated=captured.stdout_truncated,
                stderr_truncated=captured.stderr_truncated,
                stdout_redacted=captured.stdout_redacted,
                stderr_redacted=captured.stderr_redacted,
                diagnostics_available=captured.diagnostics_available,
            )
            control.raise_if_stopped()
            if exit_code != 0:
                return ExecutionResult(
                    exit_code=exit_code, stdout=captured.stdout, stderr=captured.stderr,
                    outputs={}, completion_observed=True,
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                )
            output_fetch_started = True
            output_phase = "listing"
            async with self._http.stream(
                "GET", f"{base}/directories/list", headers=self._headers,
                params={"path": outputs_dir, "depth": 1},
                timeout=control.request_timeout_seconds(30), follow_redirects=False,
            ) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise SandboxUnavailable("unsupported sandbox response encoding")
                listing = bytearray()
                async for chunk in response.aiter_bytes():
                    control.raise_if_stopped()
                    listing.extend(chunk)
                    if len(listing) > 128 * 1024:
                        return ExecutionResult(
                            exit_code=0, stdout=captured.stdout, stderr=captured.stderr,
                            outputs={}, completion_observed=True,
                            stdout_truncated=captured.stdout_truncated,
                            stderr_truncated=captured.stderr_truncated,
                            stdout_redacted=captured.stdout_redacted,
                            stderr_redacted=captured.stderr_redacted,
                            diagnostics_available=captured.diagnostics_available,
                            output_findings=("output listing exceeded limit",),
                        )
            entries = json.loads(listing)
            control.raise_if_stopped()
            expected = {f"{outputs_dir}/{spec.alias}": spec.alias for spec in request.outputs}
            if not isinstance(entries, list):
                return ExecutionResult(
                    exit_code=0, stdout=captured.stdout, stderr=captured.stderr,
                    outputs={}, output_findings=("invalid output listing",),
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                )
            listed_paths = {
                entry.get("path") for entry in entries if isinstance(entry, dict)
            }
            findings = []
            for path in sorted(set(expected) - listed_paths):
                findings.append(f"missing:{expected[path]}")
            for path in sorted(listed_paths - set(expected)):
                findings.append("unexpected output file")
            if findings:
                return ExecutionResult(
                    exit_code=0, stdout=captured.stdout, stderr=captured.stderr, outputs={},
                    completion_observed=True, stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    output_findings=_bounded_findings(findings),
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                )
            seen = set()
            sizes = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    return ExecutionResult(
                        exit_code=0, stdout=captured.stdout, stderr=captured.stderr,
                        outputs={}, completion_observed=True,
                        stdout_truncated=captured.stdout_truncated,
                        stderr_truncated=captured.stderr_truncated,
                        stdout_redacted=captured.stdout_redacted,
                        stderr_redacted=captured.stderr_redacted,
                        diagnostics_available=captured.diagnostics_available,
                        output_findings=("invalid output listing",),
                    )
                path = entry.get("path")
                size = entry.get("size")
                if (path not in expected or path in seen or entry.get("type") != "file"
                        or type(size) is not int or size < 0):
                    return ExecutionResult(
                        exit_code=0, stdout=captured.stdout, stderr=captured.stderr,
                        outputs={}, completion_observed=True,
                        stdout_truncated=captured.stdout_truncated,
                        stderr_truncated=captured.stderr_truncated,
                        stdout_redacted=captured.stdout_redacted,
                        stderr_redacted=captured.stderr_redacted,
                        diagnostics_available=captured.diagnostics_available,
                        output_findings=("invalid output listing",),
                    )
                if size > 4 * 1024 * 1024:
                    return ExecutionResult(
                        exit_code=0, stdout=captured.stdout, stderr=captured.stderr,
                        outputs={}, completion_observed=True,
                        stdout_truncated=captured.stdout_truncated,
                        stderr_truncated=captured.stderr_truncated,
                        stdout_redacted=captured.stdout_redacted,
                        stderr_redacted=captured.stderr_redacted,
                        diagnostics_available=captured.diagnostics_available,
                        output_findings=(f"oversized:{expected[path]}",),
                    )
                seen.add(path)
                sizes[path] = size
            outputs = {}
            total = 0
            output_phase = "download"
            for path, alias in expected.items():
                control.raise_if_stopped()
                data = bytearray()
                async with self._http.stream(
                    "GET", f"{base}/files/download", headers=self._headers,
                    params={"path": path}, timeout=control.request_timeout_seconds(30),
                    follow_redirects=False,
                ) as response:
                    response.raise_for_status()
                    if response.status_code != 200:
                        raise SandboxUnavailable("incomplete sandbox output")
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise SandboxUnavailable("unsupported sandbox response encoding")
                    async for chunk in response.aiter_bytes():
                        control.raise_if_stopped()
                        data.extend(chunk)
                        total += len(chunk)
                        if len(data) > 4 * 1024 * 1024 or total > 8 * 1024 * 1024:
                            return ExecutionResult(
                                exit_code=0, stdout=captured.stdout, stderr=captured.stderr,
                                outputs={}, completion_observed=True,
                                stdout_truncated=captured.stdout_truncated,
                                stderr_truncated=captured.stderr_truncated,
                                stdout_redacted=captured.stdout_redacted,
                                stderr_redacted=captured.stderr_redacted,
                                diagnostics_available=captured.diagnostics_available,
                                output_findings=(f"oversized:{alias}",),
                            )
                if len(data) != sizes[path]:
                    raise SandboxUnavailable("incomplete sandbox output")
                outputs[alias] = bytes(data)
            control.raise_if_stopped()
            result = ExecutionResult(
                exit_code=0, stdout=captured.stdout, stderr=captured.stderr, outputs=outputs,
                stdout_truncated=captured.stdout_truncated,
                stderr_truncated=captured.stderr_truncated,
                stdout_redacted=captured.stdout_redacted,
                stderr_redacted=captured.stderr_redacted,
                diagnostics_available=captured.diagnostics_available,
            )
            try:
                validate_outputs(request, result)
            except OutputValidationFailed as failure:
                alias = failure.alias or "*"
                return result.model_copy(update={
                    "outputs": {},
                    "output_findings": (f"invalid:{alias}:{failure.code}",),
                })
            return result
        except (SandboxCommandUncertain, SandboxUnavailable) as failure:
            if completion_settled and output_fetch_started and exit_code is not None:
                captured = captured or SanitizedDiagnostics(diagnostics_available=False)
                message = str(failure)
                safe_error = {
                    "unsupported sandbox response encoding":
                        "unsupported sandbox response encoding",
                    "incomplete sandbox output": "incomplete sandbox output",
                    "sandbox output exceeded limit": "sandbox output exceeded limit",
                }.get(message, "output evidence unavailable")
                return ExecutionResult(
                    exit_code=exit_code, stdout=captured.stdout, stderr=captured.stderr,
                    outputs={}, completion_observed=True,
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                    infrastructure_error=safe_error,
                )
            raise
        except (ValueError, TypeError, KeyError):
            if completion_settled and output_fetch_started and exit_code == 0:
                captured = captured or SanitizedDiagnostics(diagnostics_available=False)
                is_invalid_listing = output_phase == "listing"
                return ExecutionResult(
                    exit_code=0, stdout=captured.stdout, stderr=captured.stderr,
                    outputs={}, completion_observed=True,
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                    output_findings=(("invalid output listing",) if is_invalid_listing else ()),
                    infrastructure_error=(
                        None if is_invalid_listing else "incomplete sandbox output"
                    ),
                )
            raise
        except httpx.HTTPError:
            if completion_settled and output_fetch_started and exit_code is not None:
                captured = captured or SanitizedDiagnostics(diagnostics_available=False)
                return ExecutionResult(
                    exit_code=exit_code, stdout=captured.stdout, stderr=captured.stderr,
                    outputs={}, completion_observed=True,
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                    infrastructure_error="output evidence unavailable",
                )
            raise SandboxUnavailable("sandbox execution interrupted") from None
        except ProviderError as failure:
            # Supervisor cancellation stays cancellation. A valid terminal
            # command frame is not made uncertain just because collection stopped.
            if completion_settled:
                self._command_uncertain = False
                diagnostics_finished = captured is not None
                captured = captured or SanitizedDiagnostics(diagnostics_available=False)
                observation = PythonProcessObservationV1(
                    completion_observed=True, dispatch_possible=True, exit_code=exit_code,
                    stdout=captured.stdout, stderr=captured.stderr,
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                    infrastructure_error=(
                        "output evidence unavailable"
                        if output_fetch_started or diagnostics_finished else None
                    ),
                )
                failure.execution_report = bind_python_execution_report(request, observation)
            raise
        except asyncio.CancelledError as failure:
            if completion_settled:
                self._command_uncertain = False
                diagnostics_finished = captured is not None
                captured = captured or SanitizedDiagnostics(diagnostics_available=False)
                observation = PythonProcessObservationV1(
                    completion_observed=True, dispatch_possible=True, exit_code=exit_code,
                    stdout=captured.stdout, stderr=captured.stderr,
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                    infrastructure_error=(
                        "output evidence unavailable"
                        if output_fetch_started or diagnostics_finished else None
                    ),
                )
                failure.execution_report = bind_python_execution_report(request, observation)
            raise
        except Exception:
            if completion_settled and output_fetch_started and exit_code is not None:
                captured = captured or SanitizedDiagnostics(diagnostics_available=False)
                return ExecutionResult(
                    exit_code=exit_code, stdout=captured.stdout, stderr=captured.stderr,
                    outputs={}, completion_observed=True,
                    stdout_truncated=captured.stdout_truncated,
                    stderr_truncated=captured.stderr_truncated,
                    stdout_redacted=captured.stdout_redacted,
                    stderr_redacted=captured.stderr_redacted,
                    diagnostics_available=captured.diagnostics_available,
                    infrastructure_error="output evidence unavailable",
                )
            raise
