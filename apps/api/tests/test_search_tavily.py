import uuid

import pytest

from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ExecutionConfig,
    ExecutionLimits,
    ToolInvocationContext,
)
from src.openship.providers.control import InvocationControl
from src.openship.tools.search.contracts import SearchArguments
from src.openship.tools.search.http import TAVILY_SEARCH_ENDPOINT, SearchToolError
from src.openship.tools.search.tavily import search_tavily

SENTINEL_KEY = "tavily-test-secret-sentinel"


def _context(credentials=None, *, limits=None):
    credentials = credentials or {"TAVILY_API_KEY": SENTINEL_KEY}
    requested_bindings = []

    def resolve(binding):
        requested_bindings.append(binding)
        return credentials.get(binding)

    context = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            action="invoke_tool",
            target_id="tavily_web_search",
        ),
        execution=ExecutionConfig(
            graph_kind="tool", graph_version=1, limits=limits or ExecutionLimits()
        ),
        credential_resolver=resolve,
    )
    return context, requested_bindings


class _FakeSearchHttp:
    def __init__(
        self,
        endpoint,
        *,
        max_response_bytes=2 * 1024 * 1024,
        timeout_seconds=30,
        payload=None,
        error=None,
        calls=None,
    ):
        assert endpoint == TAVILY_SEARCH_ENDPOINT
        self.max_response_bytes = max_response_bytes
        self.timeout_seconds = timeout_seconds
        self.payload = payload
        self.error = error
        self.calls = calls if calls is not None else []

    async def post_json(self, *, json_body, headers, control):
        self.calls.append(
            {
                "json_body": json_body,
                "headers": headers,
                "control": control,
                "max_response_bytes": self.max_response_bytes,
                "timeout_seconds": self.timeout_seconds,
            }
        )
        if self.error:
            raise self.error
        return self.payload


@pytest.mark.asyncio
async def test_tavily_populated_payload_with_lone_surrogates_succeeds(monkeypatch):
    monkeypatch.setattr(
        "src.openship.tools.search.tavily.BoundedSearchHttp",
        lambda endpoint, **kwargs: _FakeSearchHttp(
            endpoint,
            **kwargs,
            payload={
                "query": "terraform module",
                "results": [
                    {
                        "title": "Terra\ud800form module",
                        "url": "https://example.com/module",
                        "content": "A <b>useful</b>\udfff result.",
                    },
                ],
            },
        ),
    )
    context, requested_bindings = _context()

    result = await search_tavily(
        SearchArguments(query="terraform module", max_results=1),
        context,
        InvocationControl(),
    )

    assert result.status == "succeeded"
    assert result.observation is not None
    assert result.failure is None
    assert result.observation.items[0].title == "Terra?form module"
    assert result.observation.items[0].snippet == "A useful? result."
    assert result.observation.returned_count == 1
    assert requested_bindings == ["TAVILY_API_KEY"]


@pytest.mark.asyncio
async def test_tavily_empty_success_keeps_failure_unset(monkeypatch):
    monkeypatch.setattr(
        "src.openship.tools.search.tavily.BoundedSearchHttp",
        lambda endpoint, **kwargs: _FakeSearchHttp(
            endpoint, **kwargs, payload={"results": []}
        ),
    )
    context, _ = _context()
    empty = await search_tavily(
        SearchArguments(query="query"), context, InvocationControl()
    )
    assert empty.status == "succeeded"
    assert empty.observation is not None
    assert empty.observation.items == ()
    assert empty.observation.truncated is False
    assert empty.failure is None


@pytest.mark.asyncio
async def test_missing_tavily_key_fails_envelope_before_http(monkeypatch):
    def unexpected_http(_endpoint, **_kwargs):
        raise AssertionError("missing Tavily key must fail before opening HTTP")

    monkeypatch.setattr(
        "src.openship.tools.search.tavily.BoundedSearchHttp", unexpected_http
    )
    context, requested_bindings = _context(
        {"BRAVE_SEARCH_API_KEY": "brave-key-must-not-be-used"}
    )

    result = await search_tavily(
        SearchArguments(query="query"), context, InvocationControl()
    )

    assert result.status == "failed"
    assert result.observation is None
    assert result.failure is not None
    assert result.failure.code == "missing_credentials"
    assert requested_bindings == ["TAVILY_API_KEY"]
    assert "brave-key-must-not-be-used" not in str(result.failure.message)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [{"results": "bad"}, {"results": [{"title": 2, "url": "https://example.com"}]}],
)
async def test_malformed_tavily_payload_fails_envelope_with_invalid_response(monkeypatch, payload):
    monkeypatch.setattr(
        "src.openship.tools.search.tavily.BoundedSearchHttp",
        lambda endpoint, **kwargs: _FakeSearchHttp(endpoint, **kwargs, payload=payload),
    )

    result = await search_tavily(
        SearchArguments(query="query"), _context()[0], InvocationControl()
    )
    assert result.status == "failed"
    assert result.observation is None
    assert result.failure.code == "invalid_response"


@pytest.mark.asyncio
async def test_tavily_transport_error_keeps_code_unchanged(monkeypatch):
    monkeypatch.setattr(
        "src.openship.tools.search.tavily.BoundedSearchHttp",
        lambda endpoint, **kwargs: _FakeSearchHttp(
            endpoint,
            **kwargs,
            error=SearchToolError("authentication_error"),
        ),
    )
    context, _ = _context()
    result = await search_tavily(
        SearchArguments(query="query"), context, InvocationControl()
    )
    assert result.status == "failed"
    assert result.observation is None
    assert result.failure is not None
    assert result.failure.code == "authentication_error"
    assert SENTINEL_KEY not in str(result.failure.message)
