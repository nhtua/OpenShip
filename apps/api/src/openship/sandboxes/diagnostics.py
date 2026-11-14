"""Bounded, fail-closed Rayloc redaction for sandbox diagnostics."""

import asyncio
import secrets
import shutil
from typing import Literal

from .contracts import Contract

_MAX_BYTES = 256 * 1024
_MAX_LINE_BYTES = 64 * 1024
_HEAD_BYTES = 64 * 1024
_TAIL_BYTES = 64 * 1024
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

    def discard(self) -> None:
        """Clear unredacted capture when command collection is interrupted."""
        self._discard()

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
        marker = b"OPENSHIP_RAYLOC_END_" + secrets.token_hex(32).encode("ascii")
        separator = b"" if data.endswith(b"\n") else b"\n"
        payload = data + separator + marker + b"\n"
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

        async def send_input() -> bool:
            delivered = True
            try:
                process.stdin.write(payload)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                delivered = False
            finally:
                process.stdin.close()
                try:
                    await process.stdin.wait_closed()
                except (BrokenPipeError, ConnectionResetError):
                    delivered = False
            return delivered

        async def read_output() -> bytes | None:
            output = bytearray()
            while chunk := await process.stdout.read(8192):
                framing_bytes = len(separator) + len(marker) + 1
                if len(output) + len(chunk) > _MAX_BYTES + framing_bytes:
                    if process.returncode is None:
                        process.kill()
                    return None
                output.extend(chunk)
            return bytes(output)

        writer = asyncio.create_task(send_input())
        reader = asyncio.create_task(read_output())

        async def lifecycle() -> tuple[bool, bytes | None, int]:
            delivered, output = await asyncio.gather(writer, reader)
            return_code = await process.wait()
            return delivered, output, return_code

        try:
            completed = await asyncio.wait_for(lifecycle(), timeout=self._timeout)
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
        delivered, output, return_code = completed
        marker_suffix = marker + b"\n"
        if (
            not delivered
            or output is None
            or return_code not in (0, 1)
            or not output.endswith(marker_suffix)
            or output.count(marker) != 1
        ):
            return None
        output = output[: -len(marker_suffix)]
        if separator:
            if not output.endswith(separator):
                return None
            output = output[: -len(separator)]
        return output, return_code == 1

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
        finally:
            for value in self._raw.values():
                value.clear()
        if any(value is None for value in redacted.values()):
            return SanitizedDiagnostics(diagnostics_available=False)
        stdout, stdout_changed = redacted["stdout"]
        stderr, stderr_changed = redacted["stderr"]
        if len(stdout) + len(stderr) > _MAX_BYTES:
            return SanitizedDiagnostics(diagnostics_available=False)

        def retain_head_tail(data: bytes) -> tuple[bytes, bool]:
            capacity = _HEAD_BYTES + _TAIL_BYTES
            if len(data) <= capacity:
                return data, False
            head_end = _HEAD_BYTES
            while head_end and data[head_end] & 0xC0 == 0x80:
                head_end -= 1
            tail_start = len(data) - _TAIL_BYTES
            while tail_start < len(data) and data[tail_start] & 0xC0 == 0x80:
                tail_start += 1
            return data[:head_end] + data[tail_start:], True

        stdout, stdout_truncated = retain_head_tail(stdout)
        stderr, stderr_truncated = retain_head_tail(stderr)
        try:
            stdout_text = stdout.decode("utf-8")
            stderr_text = stderr.decode("utf-8")
        except UnicodeDecodeError:
            return SanitizedDiagnostics(diagnostics_available=False)
        return SanitizedDiagnostics(
            stdout=stdout_text,
            stderr=stderr_text,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            stdout_redacted=stdout_changed,
            stderr_redacted=stderr_changed,
        )
