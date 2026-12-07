"""Format-agnostic HTTP/HTTPS web fetch with SSRF/DNS-rebind/redirect/byte-cap guardrails."""

from __future__ import annotations

import asyncio
import codecs
import inspect
import ipaddress
import ssl
import unicodedata
import zlib
from collections.abc import Callable, Iterable, Sequence
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from src.openship.capabilities.contracts import ToolFailure
from src.openship.execution.network import (
    PinnedNetworkBackend,
    host_text,
    resolve_addresses,
)
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import ProviderError
from src.openship.tools.search.http import _HttpcoreResponseStream
from src.openship.tools.web_fetch.contracts import (
    WebFetchArguments,
    WebFetchEnvelope,
    WebFetchObservation,
)

MAX_RESPONSE_BYTES = 512 * 1024
MAX_REDIRECT_HOPS = 3
MAX_TEXT_CHARS = 8192
_CHUNK_BYTES = 64 * 1024
_ALLOWED_PORTS = (80, 443)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_IGNORED_HTML_TAGS = frozenset({"script", "style", "noscript"})
_PLAIN_MEDIA_TYPES = frozenset(
    {"text/plain", "text/markdown", "text/csv", "application/json"}
)
_BLOCK_HTML_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)


class _WebFetchRejectedError(Exception):
    """Internal closed failure mapping to a frozen ToolFailure code."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.safe_message = message
        super().__init__(message)


def _is_public_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if (
        not address.is_global
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or address.is_loopback
        or address.is_link_local
        or address.is_private
    ):
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        return _is_public_address(mapped)
    return True


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _validate_url(value: str) -> httpx.URL:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or "#" in value
        or any(unicodedata.category(char) == "Cc" or char.isspace() for char in value)
    ):
        raise _WebFetchRejectedError(
            "invalid_response", "The requested URL is not valid."
        )
    try:
        split = urlsplit(value)
        _ = split.port
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise _WebFetchRejectedError(
            "invalid_response", "The requested URL is not valid."
        ) from None

    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.userinfo
        or split.username is not None
        or split.password is not None
        or url.fragment
        or url.port not in (None, *_ALLOWED_PORTS)
    ):
        raise _WebFetchRejectedError(
            "provider_unavailable", "The requested URL cannot be fetched safely."
        )

    host = host_text(url.host)
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise _WebFetchRejectedError(
            "provider_unavailable", "The requested URL cannot be fetched safely."
        )
    address = _parse_ip_literal(host)
    if address is not None and not _is_public_address(address):
        raise _WebFetchRejectedError(
            "provider_unavailable", "The requested URL cannot be fetched safely."
        )
    return url


def _default_port(url: httpx.URL) -> int:
    return url.port if url.port is not None else (443 if url.scheme == "https" else 80)


async def _resolve_public_addresses(
    host: str, port: int, resolver: Callable[[str, int], Any]
) -> tuple[str, ...]:
    literal = _parse_ip_literal(host)
    if literal is not None:
        if not _is_public_address(literal):
            raise _WebFetchRejectedError(
                "provider_unavailable", "The requested URL cannot be fetched safely."
            )
        return (str(literal),)
    try:
        resolved = resolver(host, port)
        if inspect.isawaitable(resolved):
            resolved = await resolved
        addresses = list(dict.fromkeys(resolved))
        parsed = [ipaddress.ip_address(address) for address in addresses]
    except (OSError, TypeError, ValueError):
        raise _WebFetchRejectedError(
            "provider_unavailable", "The requested host could not be resolved safely."
        ) from None
    if not parsed or any(not _is_public_address(address) for address in parsed):
        raise _WebFetchRejectedError(
            "provider_unavailable", "The requested URL cannot be fetched safely."
        )
    return tuple(str(address) for address in parsed)


class WebFetchNetworkBackend(PinnedNetworkBackend):
    """Public-address pinning backend supporting HTTP (80) and HTTPS (443)."""

    def __init__(
        self,
        allowed_host: str,
        *,
        allowed_ports: tuple[int, ...] = _ALLOWED_PORTS,
        pinned_addresses: Sequence[str] | None = None,
        backend=None,
        resolver: Callable[[str, int], Any] | None = None,
        policy_error: Callable[[], Exception] | None = None,
    ):
        super().__init__(
            allowed_host,
            backend=backend,
            resolver=resolver,
            policy_error=policy_error
            or (
                lambda: _WebFetchRejectedError(
                    "provider_unavailable",
                    "The requested URL cannot be fetched safely.",
                )
            ),
        )
        self.allowed_ports = tuple(allowed_ports)
        self._pinned_addresses = (
            tuple(pinned_addresses) if pinned_addresses is not None else None
        )

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[tuple] | None = None,
    ):
        if host_text(host) != self.allowed_host or port not in self.allowed_ports:
            self._deny()
        try:
            if self._pinned_addresses is not None:
                addresses = list(dict.fromkeys(self._pinned_addresses))
            else:
                resolved = self._resolver(self.allowed_host, port)
                if inspect.isawaitable(resolved):
                    resolved = await resolved
                addresses = list(dict.fromkeys(resolved))
            parsed = [ipaddress.ip_address(address) for address in addresses]
        except (OSError, TypeError, ValueError):
            self._deny()
        if not parsed or any(not _is_public_address(address) for address in parsed):
            self._deny()

        last_error = None
        for address in parsed:
            try:
                return await self._backend.connect_tcp(
                    str(address),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.TimeoutException, OSError) as exc:
                last_error = exc
        if isinstance(last_error, httpcore.TimeoutException):
            raise httpcore.ConnectTimeout("connection timed out") from None
        raise httpcore.ConnectError("connection failed") from None


class _WebFetchTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        url: httpx.URL,
        *,
        pinned_addresses: Sequence[str] | None = None,
        resolver: Callable[[str, int], Any] | None = None,
    ):
        self.host = host_text(url.host)
        self.scheme = url.scheme
        self.port = url.port
        ssl_context = ssl.create_default_context() if self.scheme == "https" else None
        self.pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=1,
            max_keepalive_connections=0,
            retries=0,
            network_backend=WebFetchNetworkBackend(
                self.host,
                allowed_ports=_ALLOWED_PORTS,
                pinned_addresses=pinned_addresses,
                resolver=resolver,
            ),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if (
            request.method != "GET"
            or host_text(request.url.host) != self.host
            or request.url.scheme != self.scheme
            or request.url.port != self.port
        ):
            raise _WebFetchRejectedError(
                "provider_unavailable", "The requested URL cannot be fetched safely."
            )
        response = await self.pool.handle_async_request(
            httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=request.url.raw_scheme,
                    host=request.url.raw_host,
                    port=request.url.port,
                    target=request.url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            )
        )
        return httpx.Response(
            response.status,
            headers=response.headers,
            stream=_HttpcoreResponseStream(response.stream, request),
            extensions=response.extensions,
            request=request,
        )

    async def aclose(self) -> None:
        await self.pool.aclose()


class _WebFetchHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignored_stack: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._body_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = tag.lower()
        if normalized in _IGNORED_HTML_TAGS:
            self._ignored_stack.append(normalized)
            return
        if self._ignored_stack:
            return
        if normalized == "title":
            self._in_title = True
        elif normalized in _BLOCK_HTML_TAGS:
            self._body_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        if normalized in _IGNORED_HTML_TAGS:
            if normalized in self._ignored_stack:
                while self._ignored_stack:
                    if self._ignored_stack.pop() == normalized:
                        break
            return
        if self._ignored_stack:
            return
        if normalized == "title":
            self._in_title = False
        elif normalized in _BLOCK_HTML_TAGS:
            self._body_parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._ignored_stack:
            return
        if self._in_title:
            self._title_parts.append(data)
        else:
            self._body_parts.append(data)

    def extracted(self) -> tuple[str, str]:
        title = " ".join("".join(self._title_parts).split())
        if len(title) > 512:
            title = title[:512].rstrip()
        text = " ".join("".join(self._body_parts).split())
        return title, text


def _charset_from_content_type(content_type: str) -> str:
    for part in content_type.split(";")[1:]:
        name, sep, val = part.partition("=")
        if sep and name.strip().lower() == "charset":
            candidate = val.strip().strip('"').strip("'")
            if candidate:
                try:
                    codecs.lookup(candidate)
                    return candidate
                except LookupError:
                    return "utf-8"
    return "utf-8"


def _extract_text(
    raw_bytes: bytes, content_type: str, max_chars: int
) -> tuple[str, str, bool]:
    encoding = _charset_from_content_type(content_type)
    decoded = raw_bytes.decode(encoding, errors="replace")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in _PLAIN_MEDIA_TYPES:
        title = ""
        text = " ".join(decoded.split())
    else:
        parser = _WebFetchHTMLParser()
        parser.feed(decoded)
        parser.close()
        title, text = parser.extracted()
    limit = min(max_chars, MAX_TEXT_CHARS)
    truncated = len(text) > limit
    return title, text[:limit], truncated


def _failure(code: str, message: str) -> WebFetchEnvelope:
    return WebFetchEnvelope(
        status="failed",
        observation=None,
        failure=ToolFailure(code=code, message=message),
    )


async def _read_bounded_body(
    response: httpx.Response, control: InvocationControl
) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError:
            raise _WebFetchRejectedError(
                "invalid_response", "The remote response header is invalid."
            ) from None
        if declared < 0:
            raise _WebFetchRejectedError(
                "invalid_response", "The remote response header is invalid."
            )
        if declared > MAX_RESPONSE_BYTES:
            raise _WebFetchRejectedError(
                "output_limit_exceeded",
                "The remote response exceeded the maximum allowed size.",
            )

    content_encoding = response.headers.get("content-encoding", "").strip().lower()
    if content_encoding in ("", "identity"):
        decoder = None
    elif content_encoding == "gzip":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    else:
        raise _WebFetchRejectedError(
            "invalid_response", "The remote response encoding is not supported."
        )

    body = bytearray()
    wire_size = 0
    try:
        async for chunk in response.aiter_raw(chunk_size=_CHUNK_BYTES):
            control.raise_if_stopped()
            wire_size += len(chunk)
            if wire_size > MAX_RESPONSE_BYTES:
                raise _WebFetchRejectedError(
                    "output_limit_exceeded",
                    "The remote response exceeded the maximum allowed size.",
                )
            if decoder is None:
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise _WebFetchRejectedError(
                        "output_limit_exceeded",
                        "The remote response exceeded the maximum allowed size.",
                    )
                body.extend(chunk)
                continue
            pending = chunk
            while pending:
                allowance = MAX_RESPONSE_BYTES - len(body) + 1
                decoded = decoder.decompress(pending, max(1, allowance))
                pending = decoder.unconsumed_tail
                if len(body) + len(decoded) > MAX_RESPONSE_BYTES:
                    raise _WebFetchRejectedError(
                        "output_limit_exceeded",
                        "The remote response exceeded the maximum allowed size.",
                    )
                body.extend(decoded)
        if decoder is not None:
            allowance = MAX_RESPONSE_BYTES - len(body) + 1
            flushed = decoder.flush(max(1, allowance))
            if len(body) + len(flushed) > MAX_RESPONSE_BYTES:
                raise _WebFetchRejectedError(
                    "output_limit_exceeded",
                    "The remote response exceeded the maximum allowed size.",
                )
            body.extend(flushed)
            if not decoder.eof or decoder.unused_data:
                raise _WebFetchRejectedError(
                    "invalid_response", "The remote compressed response is invalid."
                )
    except zlib.error:
        raise _WebFetchRejectedError(
            "invalid_response", "The remote compressed response is invalid."
        ) from None
    except httpx.DecodingError:
        raise _WebFetchRejectedError(
            "invalid_response", "The remote response could not be decoded."
        ) from None
    return bytes(body)


def _check_status_error(status_code: int) -> None:
    if 200 <= status_code < 300:
        return
    if status_code in (408, 504):
        raise _WebFetchRejectedError(
            "provider_timeout", f"Remote host timed out with HTTP {status_code}."
        )
    if status_code >= 500:
        raise _WebFetchRejectedError(
            "provider_unavailable", f"Remote host returned HTTP {status_code}."
        )
    raise _WebFetchRejectedError(
        "invalid_response", f"Remote host returned HTTP {status_code}."
    )


async def web_fetch(
    arguments: WebFetchArguments,
    invocation: Any = None,
    control: InvocationControl | None = None,
    *,
    transport_factory: Callable[[httpx.URL], httpx.AsyncBaseTransport] | None = None,
    resolver: Callable[[str, int], Any] | None = None,
) -> WebFetchEnvelope:
    """Fetch a public HTTP/HTTPS resource with SSRF, redirect, and byte-cap guardrails."""
    active_control = control if control is not None else InvocationControl()
    active_resolver = resolver if resolver is not None else resolve_addresses

    timeout_limit = 30.0
    if invocation is not None and getattr(invocation, "execution", None) is not None:
        limits = getattr(invocation.execution, "limits", None)
        if limits is not None and getattr(limits, "operation_timeout_seconds", None):
            timeout_limit = float(limits.operation_timeout_seconds)

    timeout = active_control.request_timeout_seconds(timeout_limit)
    if timeout <= 0:
        return _failure("provider_timeout", "The web fetch exceeded its time budget.")

    try:
        active_control.raise_if_stopped()
        async with asyncio.timeout(timeout):
            current = _validate_url(arguments.url)
            for hop in range(MAX_REDIRECT_HOPS + 1):
                active_control.raise_if_stopped()
                pinned_ips = await _resolve_public_addresses(
                    host_text(current.host),
                    _default_port(current),
                    active_resolver,
                )
                transport = (
                    transport_factory(current)
                    if transport_factory is not None
                    else _WebFetchTransport(
                        current,
                        pinned_addresses=pinned_ips,
                        resolver=active_resolver,
                    )
                )
                async with (
                    httpx.AsyncClient(
                        transport=transport,
                        trust_env=False,
                        follow_redirects=False,
                        timeout=timeout,
                    ) as client,
                    client.stream(
                        "GET",
                        current,
                        headers={"Accept-Encoding": "identity"},
                    ) as response,
                ):
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if hop == MAX_REDIRECT_HOPS or not location:
                            raise _WebFetchRejectedError(
                                "invalid_response",
                                "The remote host returned too many or invalid redirects.",
                            )
                        current = _validate_url(urljoin(str(current), location))
                        continue
                    _check_status_error(response.status_code)
                    raw_body = await _read_bounded_body(response, active_control)
                    title, snippet, truncated = _extract_text(
                        raw_body,
                        response.headers.get("content-type", ""),
                        arguments.max_chars,
                    )
                    return WebFetchEnvelope(
                        status="succeeded",
                        observation=WebFetchObservation(
                            url=str(current),
                            status_code=response.status_code,
                            title=title,
                            text_snippet=snippet,
                            truncated=truncated,
                        ),
                        failure=None,
                    )
    except ProviderError as exc:
        if exc.code == "cancelled":
            return _failure("cancelled", "The web fetch was cancelled.")
        return _failure("provider_unavailable", "The remote destination is unavailable.")
    except _WebFetchRejectedError as exc:
        return _failure(exc.code, exc.safe_message)
    except (httpx.TimeoutException, TimeoutError):
        return _failure("provider_timeout", "The remote host timed out.")
    except (httpx.HTTPError, httpcore.NetworkError, OSError):
        return _failure("provider_unavailable", "The remote destination is unavailable.")
    return _failure("invalid_response", "The remote host returned too many redirects.")
