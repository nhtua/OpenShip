"""Tests for format-agnostic web_fetch tool, SSRF guardrails, and capability registration."""

from __future__ import annotations

import asyncio
import gzip

import httpx
import pytest
from pydantic import ValidationError

from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import (
    CapabilityIOTraits,
    ToolFailure,
    ToolFailureReportV1,
)
from src.openship.capabilities.definitions import (
    _BUILTIN_IDS,
    get_tool_definition,
    get_tool_definition_by_id,
)
from src.openship.execution.publication import ToolPublicationError
from src.openship.providers.control import InvocationControl
from src.openship.tools.web_fetch import (
    WebFetchArguments,
    WebFetchEnvelope,
    WebFetchObservation,
    web_fetch,
)
from src.openship.tools.web_fetch.tool import (
    MAX_RESPONSE_BYTES,
    WebFetchNetworkBackend,
    _WebFetchRejectedError,
)


class _Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def test_envelope_invariant_requires_matching_observation_or_failure():
    obs = WebFetchObservation(
        url="https://example.com",
        status_code=200,
        title="Example",
        text_snippet="Hello world",
        truncated=False,
    )
    failure = ToolFailure(code="invalid_response", message="Bad response")

    succeeded = WebFetchEnvelope(status="succeeded", observation=obs)
    assert succeeded.failure is None

    failed = WebFetchEnvelope(status="failed", failure=failure)
    assert failed.observation is None

    with pytest.raises(ValidationError):
        WebFetchEnvelope(status="succeeded", observation=None)
    with pytest.raises(ValidationError):
        WebFetchEnvelope(status="succeeded", observation=obs, failure=failure)
    with pytest.raises(ValidationError):
        WebFetchEnvelope(status="failed", failure=None)
    with pytest.raises(ValidationError):
        WebFetchEnvelope(status="failed", observation=obs, failure=failure)


@pytest.mark.asyncio
async def test_html_extraction_strips_script_style_svg_and_preserves_markdown_links():
    long_body = " ".join(f"word{i}" for i in range(2500))
    html = (
        "<html><head>"
        "<title>  Refurbished   Dell\n\tLaptops  </title>"
        "<style>body { color: red; } .hidden { display: none; }</style>"
        "<script>window.evil = 'secret_script_token';</script>"
        "</head><body>"
        "<noscript>Please enable JS noscript_token</noscript>"
        "<svg><text>svg_token</text></svg>"
        "<template><p>template_token</p></template>"
        "<h1>Top   Deals</h1>"
        '<p>See <a href="/item/x1">X1</a> and <a href="https://other.example.com/y2">Y2</a>.</p>'
        f"<p>{long_body}</p>"
        "</body></html>"
    ).encode()

    result = await web_fetch(
        WebFetchArguments(url="https://example.com/deals"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                stream=_Stream(html),
            )
        ),
    )

    assert result.status == "succeeded"
    assert result.failure is None
    assert result.observation is not None
    assert result.observation.url == "https://example.com/deals"
    assert result.observation.status_code == 200
    assert result.observation.title == "Refurbished Dell Laptops"
    assert "secret_script_token" not in result.observation.text_snippet
    assert "display: none" not in result.observation.text_snippet
    assert "noscript_token" not in result.observation.text_snippet
    assert "svg_token" not in result.observation.text_snippet
    assert "template_token" not in result.observation.text_snippet
    assert result.observation.text_snippet.startswith("# Top Deals\n\n")
    assert "[X1](https://example.com/item/x1)" in result.observation.text_snippet
    assert "[Y2](https://other.example.com/y2)" in result.observation.text_snippet
    assert len(result.observation.text_snippet) == 8192
    assert result.observation.truncated is True


@pytest.mark.asyncio
async def test_allows_modern_page_over_512kb_up_to_15mb():
    assert MAX_RESPONSE_BYTES == 15 * 1024 * 1024
    bloat_script = "var x = '" + ("a" * 700_000) + "';"
    html = (
        f"<html><head><title>Large Docs</title><script>{bloat_script}</script></head>"
        '<body><h1>Weather API</h1><p><a href="/en/docs/csv">Download CSV</a></p></body></html>'
    ).encode()
    assert len(html) > 512 * 1024

    result = await web_fetch(
        WebFetchArguments(url="https://example.com/en/docs"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                stream=_Stream(html),
            )
        ),
    )

    assert result.status == "succeeded"
    assert result.observation is not None
    assert result.observation.title == "Large Docs"
    assert "[Download CSV](https://example.com/en/docs/csv)" in result.observation.text_snippet
    assert "aaaa" not in result.observation.text_snippet


@pytest.mark.asyncio
async def test_max_chars_respected_and_not_truncated_when_within_limit():
    html = b"<html><head><title>Short</title></head><body><p>Hello   world!</p></body></html>"
    result = await web_fetch(
        WebFetchArguments(url="http://example.com/page", max_chars=256),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/html"},
                stream=_Stream(html),
            )
        ),
    )

    assert result.status == "succeeded"
    assert result.observation is not None
    assert result.observation.title == "Short"
    assert result.observation.text_snippet == "Hello world!"
    assert result.observation.truncated is False


@pytest.mark.asyncio
async def test_invalid_utf8_bytes_decoded_with_replacement_without_failing():
    payload = b"<html><head><title>Enc</title></head><body>Hello \xff\xfe world</body></html>"
    result = await web_fetch(
        WebFetchArguments(url="https://example.com/bad-enc"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                stream=_Stream(payload),
            )
        ),
    )

    assert result.status == "succeeded"
    assert result.observation is not None
    assert "Hello" in result.observation.text_snippet
    assert "\ufffd" in result.observation.text_snippet
    assert "world" in result.observation.text_snippet


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file",
        "https://user:pass@example.com/secret",
        "https://user@example.com/secret",
        "https://example.com/page#fragment",
        "https://example.com:8080/admin",
        "http://example.com:22/",
        "https:///missing-host",
        "https://127.0.0.1/admin",
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal",
        "https://172.16.0.5/internal",
        "https://192.168.1.1/router",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://224.0.0.1/",
        "http://localhost/admin",
    ],
)
@pytest.mark.asyncio
async def test_rejects_disallowed_urls_and_non_global_ips_without_connecting(bad_url: str):
    contacted: list[str] = []

    def fail_transport(url: httpx.URL):
        contacted.append(str(url))
        pytest.fail(f"transport should never be created for {url}")

    result = await web_fetch(
        WebFetchArguments(url=bad_url),
        resolver=_public_resolver,
        transport_factory=fail_transport,
    )

    assert contacted == []
    assert result.status == "failed"
    assert result.observation is None
    assert result.failure is not None
    assert result.failure.code in {"invalid_response", "provider_unavailable"}


@pytest.mark.asyncio
async def test_rejects_redirect_to_private_ip_without_contacting_it():
    contacted: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        contacted.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    result = await web_fetch(
        WebFetchArguments(url="https://example.com/start"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(respond),
    )

    assert contacted == ["https://example.com/start"]
    assert result.status == "failed"
    assert result.observation is None
    assert result.failure is not None
    assert result.failure.code == "provider_unavailable"


@pytest.mark.asyncio
async def test_allows_up_to_three_redirects_and_rejects_fourth():
    contacted: list[str] = []

    def respond_three(request: httpx.Request) -> httpx.Response:
        contacted.append(request.url.path)
        hop = len(contacted)
        if hop <= 3:
            return httpx.Response(301, headers={"location": f"/hop-{hop}"})
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            stream=_Stream(b"<title>Final</title><p>Landed</p>"),
        )

    ok = await web_fetch(
        WebFetchArguments(url="https://example.com/start"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(respond_three),
    )
    assert ok.status == "succeeded"
    assert ok.observation is not None
    assert ok.observation.url == "https://example.com/hop-3"
    assert ok.observation.title == "Final"
    assert contacted == ["/start", "/hop-1", "/hop-2", "/hop-3"]

    contacted.clear()

    def respond_four(request: httpx.Request) -> httpx.Response:
        contacted.append(request.url.path)
        return httpx.Response(308, headers={"location": f"/hop-{len(contacted)}"})

    too_many = await web_fetch(
        WebFetchArguments(url="https://example.com/start"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(respond_four),
    )
    assert too_many.status == "failed"
    assert too_many.failure is not None
    assert too_many.failure.code == "invalid_response"
    assert contacted == ["/start", "/hop-1", "/hop-2", "/hop-3"]


@pytest.mark.asyncio
async def test_dns_rebind_and_mixed_private_dns_are_rejected_before_connecting():
    contacted: list[str] = []

    def fail_transport(url: httpx.URL):
        contacted.append(str(url))
        pytest.fail("must not connect when DNS returns non-global IP")

    mixed = await web_fetch(
        WebFetchArguments(url="https://rebind.example.com/"),
        resolver=lambda _host, _port: ["93.184.216.34", "10.0.0.5"],
        transport_factory=fail_transport,
    )
    assert mixed.status == "failed"
    assert mixed.failure is not None
    assert mixed.failure.code == "provider_unavailable"
    assert contacted == []

    # Simulate DNS rebinding across a redirect: hop 1 resolves public, hop 2 rebinds to 127.0.0.1.
    calls = 0

    def rebinding_resolver(_host: str, _port: int) -> list[str]:
        nonlocal calls
        calls += 1
        return ["93.184.216.34"] if calls == 1 else ["127.0.0.1"]

    hop_urls: list[str] = []

    def respond_redirect(request: httpx.Request) -> httpx.Response:
        hop_urls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://rebind.example.com/internal"})

    rebound = await web_fetch(
        WebFetchArguments(url="https://rebind.example.com/start"),
        resolver=rebinding_resolver,
        transport_factory=lambda _url: httpx.MockTransport(respond_redirect),
    )
    assert hop_urls == ["https://rebind.example.com/start"]
    assert rebound.status == "failed"
    assert rebound.failure is not None
    assert rebound.failure.code == "provider_unavailable"


@pytest.mark.asyncio
async def test_network_backend_pins_resolved_ip_for_ports_80_and_443():
    connected: list[tuple[str, int]] = []

    class FakeBackend:
        async def connect_tcp(self, host: str, port: int, **kwargs):
            connected.append((host, port))
            return object()

    for port in (80, 443):
        backend = WebFetchNetworkBackend(
            "example.com",
            backend=FakeBackend(),
            resolver=lambda _h, _p: ["93.184.216.34"],
        )
        await backend.connect_tcp("example.com", port)

    assert connected == [("93.184.216.34", 80), ("93.184.216.34", 443)]

    backend = WebFetchNetworkBackend(
        "example.com",
        backend=FakeBackend(),
        resolver=lambda _h, _p: ["93.184.216.34"],
    )
    with pytest.raises(_WebFetchRejectedError):
        await backend.connect_tcp("example.com", 8080)


@pytest.mark.asyncio
async def test_rejects_body_over_max_bytes_stream_and_content_length_and_gzip_bomb():
    oversized = b"a" * (MAX_RESPONSE_BYTES + 1)
    stream_res = await web_fetch(
        WebFetchArguments(url="https://example.com/huge"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/html"},
                stream=_Stream(oversized),
            )
        ),
    )
    assert stream_res.status == "failed"
    assert stream_res.observation is None
    assert stream_res.failure is not None
    assert stream_res.failure.code == "output_limit_exceeded"

    header_res = await web_fetch(
        WebFetchArguments(url="https://example.com/huge-header"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-length": str(MAX_RESPONSE_BYTES + 100)},
                stream=_Stream(b"small"),
            )
        ),
    )
    assert header_res.status == "failed"
    assert header_res.failure is not None
    assert header_res.failure.code == "output_limit_exceeded"

    bomb = gzip.compress(b"z" * (MAX_RESPONSE_BYTES + 1))
    assert len(bomb) < MAX_RESPONSE_BYTES
    bomb_res = await web_fetch(
        WebFetchArguments(url="https://example.com/gzip-bomb"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-encoding": "gzip", "content-type": "text/plain"},
                stream=_Stream(bomb),
            )
        ),
    )
    assert bomb_res.status == "failed"
    assert bomb_res.failure is not None
    assert bomb_res.failure.code == "output_limit_exceeded"


@pytest.mark.asyncio
async def test_cancellation_and_http_error_return_failed_envelopes():
    stopped = asyncio.Event()
    stopped.set()
    cancelled = await web_fetch(
        WebFetchArguments(url="https://example.com/cancel"),
        control=InvocationControl(stop=stopped.is_set),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: pytest.fail("cancelled request must not hit transport")
        ),
    )
    assert cancelled.status == "failed"
    assert cancelled.failure is not None
    assert cancelled.failure.code == "cancelled"

    not_found = await web_fetch(
        WebFetchArguments(url="https://example.com/missing"),
        resolver=_public_resolver,
        transport_factory=lambda _url: httpx.MockTransport(
            lambda _req: httpx.Response(404, stream=_Stream(b"Not found"))
        ),
    )
    assert not_found.status == "failed"
    assert not_found.failure is not None
    assert not_found.failure.code == "invalid_response"


def test_web_fetch_registered_in_catalog_and_descriptor():
    assert "web_fetch" in _BUILTIN_IDS
    manifests = {item.id: item for item in list_capability_manifests()}
    assert "web_fetch" in manifests
    manifest = manifests["web_fetch"]
    assert manifest.effect == "read_only_external"
    assert manifest.outputs == ()

    entry = get_tool_definition(manifest)
    assert entry == get_tool_definition_by_id("web_fetch")
    descriptor = entry.to_descriptor()
    assert descriptor.id == "web_fetch"
    assert descriptor.risk_tier == "read_only_external"
    assert descriptor.verification_mode == "execution_outcome"
    assert descriptor.io_traits == CapabilityIOTraits(
        produces_artifact=False,
        requires_prior_read=False,
    )

    obs = WebFetchObservation(
        url="https://example.com",
        status_code=200,
        title="Title",
        text_snippet="Snippet",
        truncated=False,
    )
    validated = entry.validate_handler_result(
        None, WebFetchEnvelope(status="succeeded", observation=obs)
    )
    assert validated == obs

    with pytest.raises(ToolPublicationError) as exc_info:
        entry.validate_handler_result(
            None,
            WebFetchEnvelope(
                status="failed",
                failure=ToolFailure(code="output_limit_exceeded", message="Too big"),
            ),
        )
    assert exc_info.value.code == "output_limit_exceeded"

    report = entry.project_failure(
        WebFetchEnvelope(
            status="failed",
            failure=ToolFailure(code="output_limit_exceeded", message="Too big"),
        )
    )
    assert isinstance(report, ToolFailureReportV1)
    assert report.capability_id == "web_fetch"
    assert report.error_code == "output_limit_exceeded"
    assert report.retryable is False
