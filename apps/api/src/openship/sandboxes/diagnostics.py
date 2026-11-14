"""Bounded streaming sanitization for untrusted sandbox diagnostics."""

import re
from typing import Literal

from .contracts import Contract

_HEAD_BYTES = 64 * 1024
_TAIL_BYTES = 64 * 1024
_SECRET_LABELS = (
    "apikey", "api_key", "api-key", "token", "password", "secret",
    "client_secret", "client-secret", "aws_secret_access_key",
    "secret_access_key", "aws_access_key_id", "client_id", "client-id",
    "access_token", "refresh_token", "id_token", "private_key", "credential",
)
_SECRET_PREFIX = re.compile(
    r"""(?i)^["']?(?:api[_-]?key|token|password|secret|client[_-]?secret|"""
    r"aws_secret_access_key|secret_access_key|aws_access_key_id|client[_-]?id|"
    r"""(?:access|refresh|id)_token|private_key|credential)["']?"""
    r"\s*[:=]\s*"
)
_BEARER_PREFIX = re.compile(r"(?i)^bearer\s+")
_PATHS = (
    "/home/", "/root/", "/tmp/", "/outputs/", "/users/", "/private/",
    "/var/", "/etc/", "/workspace/", "/workspaces/", "/mnt/", "/opt/",
    "/srv/", "/proc/", "/usr/", "/app/", "/build/", "/code/",
)
_SOURCE_NAME = "main.py"


def _control(char: str) -> bool:
    return ord(char) < 32 or ord(char) == 127


def _utf8_length(text: str) -> int:
    total = 0
    for char in text:
        codepoint = ord(char)
        total += (
            1 if codepoint <= 0x7F else
            2 if codepoint <= 0x7FF else
            3 if codepoint <= 0xFFFF else 4
        )
    return total


class SanitizedDiagnostics(Contract):
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_redacted: bool = False
    stderr_redacted: bool = False


class DiagnosticCapture:
    """Sanitize incrementally; retain only sanitized bounded head and tail."""

    def __init__(self) -> None:
        self._head = {"stdout": "", "stderr": ""}
        self._head_closed = {"stdout": False, "stderr": False}
        self._tail = {"stdout": "", "stderr": ""}
        self._truncated = {"stdout": False, "stderr": False}
        self._redacted = {"stdout": False, "stderr": False}
        self._pending = {"stdout": "", "stderr": ""}
        self._secret = {"stdout": False, "stderr": False}
        self._secret_quote = {"stdout": "", "stderr": ""}
        self._secret_quote_escape = {"stdout": False, "stderr": False}
        self._secret_escape = {"stdout": False, "stderr": False}
        self._secret_value_started = {"stdout": False, "stderr": False}
        self._path = {"stdout": False, "stderr": False}
        self._path_component_match = {"stdout": 0, "stderr": 0}
        self._path_has_source = {"stdout": False, "stderr": False}
        self._path_line = {"stdout": None, "stderr": None}
        self._path_line_invalid = {"stdout": False, "stderr": False}
        self._escape = {"stdout": "", "stderr": ""}
        self.input_bytes = 0

    @staticmethod
    def _candidate(value: str) -> bool:
        lower = value.lower()
        labels = (*_SECRET_LABELS, "bearer ")
        if any(label.startswith(lower) for label in labels):
            return True
        if lower.startswith(('"', "'")):
            inner = lower[1:]
            if any(label.startswith(inner) for label in _SECRET_LABELS):
                return True
            for label in _SECRET_LABELS:
                if inner.startswith(label):
                    suffix = inner[len(label):]
                    if suffix in ("", '"', "'") or (
                        suffix.startswith(("\"", "'")) and suffix[1:].isspace()
                    ):
                        return True
        for label in _SECRET_LABELS:
            if lower.startswith(label):
                suffix = lower[len(label):]
                if re.fullmatch(r"\s*[:=]?\s*", suffix):
                    return True
        if lower.startswith("bearer"):
            return len(lower) <= 8 and re.fullmatch(r"bearer\s*", lower) is not None
        if len(value) == 1 and value.isalpha():
            return True
        if len(value) == 2 and value[0].isalpha() and value[1] == ":":
            return True
        if len(value) == 3 and re.fullmatch(r"[a-zA-Z]:[/\\]", value):
            return True
        return any(path.startswith(lower) for path in _PATHS)

    def _append(self, stream: str, text: str) -> None:
        if not text:
            return
        data = text.encode("utf-8")
        head = self._head[stream]
        room = (
            0 if self._head_closed[stream]
            else max(0, _HEAD_BYTES - len(head.encode("utf-8")))
        )
        head_part = data[:room].decode("utf-8", errors="ignore")
        self._head[stream] = head + head_part
        rest = data[len(head_part.encode("utf-8")):]
        if rest:
            self._head_closed[stream] = True
            prior_tail = self._tail[stream].encode("utf-8")
            combined_tail = prior_tail + rest
            if len(combined_tail) > _TAIL_BYTES:
                self._truncated[stream] = True
            tail = combined_tail[-_TAIL_BYTES:]
            decoded_tail = tail.decode("utf-8", errors="ignore")
            if len(decoded_tail.encode("utf-8")) < min(len(combined_tail), _TAIL_BYTES):
                self._truncated[stream] = True
            self._tail[stream] = decoded_tail

    def _emit_path(self, stream: str, out: list[str], source_name: str) -> None:
        line = self._path_line[stream]
        has_source = (
            self._path_has_source[stream]
            or self._path_component_match[stream] == len(_SOURCE_NAME)
        )
        if has_source and (
            line is None or (line and not self._path_line_invalid[stream])
        ):
            out.append(f"<SOURCE_LINE:{line or ''}>")
        else:
            out.append("<host-path>")
        self._path[stream] = False
        self._path_component_match[stream] = 0
        self._path_has_source[stream] = False
        self._path_line[stream] = None
        self._path_line_invalid[stream] = False

    def _consume_char(
        self, stream: str, char: str, out: list[str], source_name: str
    ) -> None:
        escape = self._escape[stream]
        if escape:
            self._redacted[stream] = True
            if escape == "esc":
                self._escape[stream] = "csi" if char == "[" else "osc" if char == "]" else ""
            elif escape == "csi":
                if "@" <= char <= "~":
                    self._escape[stream] = ""
            elif escape == "osc":
                if char == "\x07":
                    self._escape[stream] = ""
                elif char == "\x1b":
                    self._escape[stream] = "osc-esc"
            elif escape == "osc-esc":
                self._escape[stream] = "" if char == "\\" else "osc"
            return
        if char == "\x1b":
            self._escape[stream] = "esc"
            self._redacted[stream] = True
            return

        if self._secret[stream]:
            if self._secret_quote[stream]:
                if char == "\\":
                    self._secret_quote_escape[stream] = not self._secret_quote_escape[stream]
                    return
                escaped = self._secret_quote_escape[stream]
                self._secret_quote_escape[stream] = False
                if char == self._secret_quote[stream] and not escaped:
                    self._secret_quote[stream] = ""
                    self._secret[stream] = False
                    self._secret_value_started[stream] = False
                return
            if char in ("'", '"', "`"):
                self._secret_quote[stream] = char
                self._secret_value_started[stream] = True
                return
            if self._secret_escape[stream]:
                self._secret_escape[stream] = False
                return
            if char == "\\":
                self._secret_escape[stream] = True
                return
            if not self._secret_value_started[stream] and char.isspace():
                return
            self._secret_value_started[stream] = True
            if char.isspace() or char in ",;":
                self._secret[stream] = False
                self._secret_value_started[stream] = False
                self._consume_char(stream, char, out, source_name)
            return
        if self._path[stream]:
            if _control(char) or char in "\"'),":
                self._emit_path(stream, out, source_name)
                self._consume_char(stream, char, out, source_name)
            else:
                if self._path_line[stream] is not None:
                    if char.isdigit() and len(self._path_line[stream]) < 10:
                        self._path_line[stream] += char
                    else:
                        self._path_line_invalid[stream] = True
                elif char == ":" and self._path_component_match[stream] == len(_SOURCE_NAME):
                    self._path_has_source[stream] = True
                    self._path_line[stream] = ""
                elif char in "/\\":
                    self._path_has_source[stream] = False
                    self._path_component_match[stream] = 0
                elif self._path_component_match[stream] >= 0:
                    index = self._path_component_match[stream]
                    if index < len(_SOURCE_NAME) and char.lower() == _SOURCE_NAME[index]:
                        self._path_component_match[stream] += 1
                    else:
                        self._path_component_match[stream] = -1
            return
        if _control(char) and char not in "\n\r\t":
            self._redacted[stream] = True
            return

        pending = self._pending[stream] + char
        lowered = pending.lower()
        secret_prefix = _SECRET_PREFIX.match(pending) or _BEARER_PREFIX.match(pending)
        if secret_prefix:
            label = secret_prefix.group()
            out.extend((label, "[REDACTED]"))
            self._pending[stream] = ""
            self._secret[stream] = True
            self._secret_value_started[stream] = False
            self._redacted[stream] = True
            return
        path_prefix = next((path for path in _PATHS if lowered.endswith(path)), None)
        windows_prefix = re.search(r"[a-zA-Z]:[/\\]$", pending)
        if path_prefix or windows_prefix:
            prefix_length = len(path_prefix) if path_prefix else len(windows_prefix.group())
            remainder = pending[:-prefix_length]
            out.extend(remainder)
            self._pending[stream] = ""
            self._path[stream] = True
            self._path_component_match[stream] = 0
            self._path_has_source[stream] = False
            self._path_line[stream] = None
            self._path_line_invalid[stream] = False
            self._redacted[stream] = True
            return

        # Keep only prefixes that can still become a secret label/path. Any
        # other characters are now known safe and can be emitted immediately.
        for label in _SECRET_LABELS:
            if lowered.startswith(label):
                suffix = pending[len(label):]
                if suffix and suffix.isspace():
                    pending = pending[:len(label)]
                    lowered = pending.lower()
                break
            quoted_label = next(
                (quote + label for quote in ('"', "'") if lowered.startswith(quote + label)),
                None,
            )
            if quoted_label:
                suffix = pending[len(quoted_label):]
                if suffix and suffix.isspace():
                    pending = pending[:len(quoted_label)]
                    lowered = pending.lower()
                break
        if lowered.startswith("bearer") and lowered[6:].isspace():
            pending = pending[:6] + " "
            lowered = pending.lower()
        while pending and not self._candidate(pending):
            out.append(pending[0])
            pending = pending[1:]
        self._pending[stream] = pending

    def feed(self, stream: Literal["stdout", "stderr"], text: str) -> None:
        self.input_bytes += _utf8_length(text)
        out: list[str] = []
        for char in text:
            self._consume_char(stream, char, out, "")
            if len(out) >= 4096:
                self._append(stream, "".join(out))
                out.clear()
        self._append(stream, "".join(out))

    def finish(self, *, source_name: str) -> SanitizedDiagnostics:
        for stream in ("stdout", "stderr"):
            out: list[str] = []
            pending = self._pending[stream]
            self._pending[stream] = ""
            if pending:
                if any(path.startswith(pending.lower()) for path in _PATHS):
                    out.append("<host-path>")
                    self._redacted[stream] = True
                else:
                    out.append(pending)
            if self._path[stream]:
                self._emit_path(stream, out, source_name)
            # Incomplete escape sequences and unterminated secret values are
            # discarded rather than copied into retained diagnostics.
            if self._secret[stream]:
                self._truncated[stream] = True
                self._secret[stream] = False
                self._secret_quote[stream] = ""
                self._secret_quote_escape[stream] = False
                self._secret_escape[stream] = False
            self._append(stream, "".join(out))
        bounded_source_name = source_name[:32]
        stdout = re.sub(
                r"<SOURCE_LINE:(\d*)>", lambda m: bounded_source_name + (
                    f":{m.group(1)}" if m.group(1) else ""
                ),
                self._head["stdout"] + self._tail["stdout"],
            )
        stderr = re.sub(
                r"<SOURCE_LINE:(\d*)>", lambda m: bounded_source_name + (
                    f":{m.group(1)}" if m.group(1) else ""
                ),
                self._head["stderr"] + self._tail["stderr"],
            )
        stdout_bytes = stdout.encode("utf-8")
        stderr_bytes = stderr.encode("utf-8")
        if len(stdout_bytes) > _HEAD_BYTES + _TAIL_BYTES:
            stdout = stdout_bytes[:_HEAD_BYTES + _TAIL_BYTES].decode("utf-8", "ignore")
            self._truncated["stdout"] = True
        if len(stderr_bytes) > _HEAD_BYTES + _TAIL_BYTES:
            stderr = stderr_bytes[:_HEAD_BYTES + _TAIL_BYTES].decode("utf-8", "ignore")
            self._truncated["stderr"] = True
        return SanitizedDiagnostics(
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=self._truncated["stdout"],
            stderr_truncated=self._truncated["stderr"],
            stdout_redacted=self._redacted["stdout"],
            stderr_redacted=self._redacted["stderr"],
        )
