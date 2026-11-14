"""Bounded streaming capture and sanitization for untrusted sandbox output."""

import re
from typing import Literal

from .contracts import Contract

_LIMIT = 256 * 1024
_TOKEN = re.compile(
    r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+|"
    r"((?:api[_-]?key|token|password|secret)\s*[:=]\s*)[^\s,;]+"
)
_PATH = re.compile(r"/(?:home|root|tmp|outputs)/[^\s:]+")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def _sanitize(text: str) -> str:
    text = _ANSI.sub("", text)
    text = _TOKEN.sub(lambda match: (match.group(1) or match.group(2) or "") + "[REDACTED]", text)
    text = _PATH.sub(lambda match: "<sandbox>/" + match.group(0).rsplit("/", 1)[-1], text)
    return "".join(c for c in text if c in "\n\r\t" or (ord(c) >= 32 and ord(c) != 127))


class SanitizedDiagnostics(Contract):
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False


class DiagnosticCapture:
    def __init__(self) -> None:
        self._head = {"stdout": "", "stderr": ""}
        self._tail = {"stdout": "", "stderr": ""}
        self._truncated = {"stdout": False, "stderr": False}
        self._carry = {"stdout": "", "stderr": ""}
        self._redacting = {"stdout": False, "stderr": False}

    def feed(self, stream: Literal["stdout", "stderr"], text: str) -> None:
        # Hold a short suffix so credentials split between provider frames are
        # sanitized as a single value, without retaining an unbounded raw copy.
        text = self._carry[stream] + text
        if self._redacting[stream]:
            boundary = re.search(r"\s", text)
            if boundary is None:
                self._carry[stream] = ""
                return
            text = text[boundary.start():]
            self._redacting[stream] = False
        safe_boundary = max(0, len(text) - 256)
        ready, self._carry[stream] = text[:safe_boundary], text[safe_boundary:]
        if re.search(r"(?i)(?:bearer\s+|(?:api[_-]?key|token|password|secret)\s*[:=]\s*)\S+$", ready):
            self._redacting[stream] = True
        self._append(stream, _sanitize(ready))

    def _append(self, stream: str, text: str) -> None:
        encoded = text.encode("utf-8")
        head = self._head[stream]
        head_room = max(0, 64 * 1024 - len(head.encode("utf-8")))
        head_part = encoded[:head_room].decode("utf-8", errors="ignore")
        self._head[stream] += head_part
        remaining = encoded[len(head_part.encode("utf-8")):]
        if remaining:
            self._truncated[stream] = True
            tail = (self._tail[stream].encode("utf-8") + remaining)[-(64 * 1024):]
            self._tail[stream] = tail.decode("utf-8", errors="ignore")

    def finish(self, *, source_name: str) -> SanitizedDiagnostics:
        for stream in ("stdout", "stderr"):
            tail = _sanitize(self._carry[stream])
            # Normalize provider's generated script path to the retained name.
            tail = re.sub(r"<sandbox>/[^:\s]+/main\.py", source_name, tail)
            self._append(stream, tail)
            self._carry[stream] = ""
        stdout = self._head["stdout"] + self._tail["stdout"]
        stderr = self._head["stderr"] + self._tail["stderr"]
        source_path = re.compile(r"<sandbox>/[^:\s]+/main\.py")
        stdout = source_path.sub(source_name, stdout)
        stderr = source_path.sub(source_name, stderr)
        # If both streams filled their separate 128-KiB allowances, the
        # combined bound is exactly 256 KiB.
        return SanitizedDiagnostics(
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=self._truncated["stdout"],
            stderr_truncated=self._truncated["stderr"],
        )
