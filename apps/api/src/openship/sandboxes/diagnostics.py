"""Bounded, fail-closed Rayloc redaction for sandbox diagnostics."""

import asyncio
import shutil
from typing import Literal

from .contracts import Contract

_MAX_BYTES = 256 * 1024
_MAX_LINE_BYTES = 64 * 1024
_REDACTION_TIMEOUT_SECONDS = 2.0


class SanitizedDiagnostics(Contract):
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_redacted: bool = False
    stderr_redacted: bool = False
    diagnostics_available: bool = True


class DiagnosticCapture:
    """Keep bounded transient input, and retain it only after successful redaction."""

    def __init__(
        self,
        *,
        rayloc_executable: str | None = None,
        redaction_timeout_seconds: float = _REDACTION_TIMEOUT_SECONDS,
    ) -> None:
        self._rayloc = rayloc_executable or shutil.which("rayloc") or "rayloc"
        self._timeout = redaction_timeout_seconds
        self._raw = {"stdout": bytearray(), "stderr": bytearray()}
        self._line_bytes = {"stdout": 0, "stderr": 0}
        self._input_bytes = 0
        self._unavailable = False

    @property
    def input_bytes(self) -> int:
        return self._input_bytes

    def _discard(self) -> None:
        self._unavailable = True
        for value in self._raw.values():
            value.clear()

    def feed(self, stream: Literal["stdout", "stderr"], text: str) -> None:
        data = text.encode("utf-8")
        self._input_bytes += len(data)
        if self._unavailable:
            return
        if self._input_bytes > _MAX_BYTES:
            self._discard()
            return
        line_bytes = self._line_bytes[stream]
        for line in data.split(b"\n")[:-1]:
            if line_bytes + len(line) > _MAX_LINE_BYTES:
                self._discard()
                return
            line_bytes = 0
        last_line = data.rsplit(b"\n", 1)[-1]
        if line_bytes + len(last_line) > _MAX_LINE_BYTES:
            self._discard()
            return
        self._line_bytes[stream] = line_bytes + len(last_line)
        self._raw[stream].extend(data)

    async def _redact(self, data: bytes) -> tuple[bytes, bool] | None:
        try:
            process = await asyncio.create_subprocess_exec(
                self._rayloc,
                "redact",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return None

        async def send_input() -> None:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()
                try:
                    await process.stdin.wait_closed()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        async def read_output() -> bytes | None:
            output = bytearray()
            while chunk := await process.stdout.read(8192):
                if len(output) + len(chunk) > _MAX_BYTES:
                    if process.returncode is None:
                        process.kill()
                    return None
                output.extend(chunk)
            return bytes(output)

        writer = asyncio.create_task(send_input())
        reader = asyncio.create_task(read_output())
        try:
            completed = await asyncio.wait_for(
                asyncio.gather(writer, reader), timeout=self._timeout
            )
            await process.wait()
        except TimeoutError:
            if process.returncode is None:
                process.kill()
                await process.wait()
            writer.cancel()
            reader.cancel()
            await asyncio.gather(writer, reader, return_exceptions=True)
            return None
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
                await process.wait()
            writer.cancel()
            reader.cancel()
            await asyncio.gather(writer, reader, return_exceptions=True)
            raise
        except (OSError, RuntimeError):
            if process.returncode is None:
                process.kill()
                await process.wait()
            writer.cancel()
            reader.cancel()
            await asyncio.gather(writer, reader, return_exceptions=True)
            return None
        output = completed[1]
        if output is None or process.returncode not in (0, 1):
            return None
        return output, process.returncode == 1

    async def finish(self, *, source_name: str) -> SanitizedDiagnostics:
        del source_name  # Script paths are not rewritten by this best-effort redactor.
        if self._unavailable:
            return SanitizedDiagnostics(diagnostics_available=False)
        try:
            redacted = {
                stream: await self._redact(bytes(data))
                for stream, data in self._raw.items()
            }
        except asyncio.CancelledError:
            for value in self._raw.values():
                value.clear()
            raise
        for value in self._raw.values():
            value.clear()
        if any(value is None for value in redacted.values()):
            return SanitizedDiagnostics(diagnostics_available=False)
        stdout, stdout_changed = redacted["stdout"]
        stderr, stderr_changed = redacted["stderr"]
        if len(stdout) + len(stderr) > _MAX_BYTES:
            return SanitizedDiagnostics(diagnostics_available=False)
        return SanitizedDiagnostics(
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            stdout_redacted=stdout_changed,
            stderr_redacted=stderr_changed,
        )
