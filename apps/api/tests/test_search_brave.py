import uuid

import pytest

from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ExecutionConfig,
    ExecutionLimits,
    ToolInvocationContext,
)
from src.openship.providers.control import InvocationControl
from src.openship.tools.search.brave import search_brave
from src.openship.tools.search.contracts import SearchArguments

SENTINEL_KEY = "brave-test-secret-sentinel"


def _context(credentials=None, *, limits=None):
    credentials = credentials or {"BRAVE_SEARCH_API_KEY": SENTINEL_KEY}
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
            target_id="brave_web_search",
        ),
        execution=ExecutionConfig(
            graph_kind="tool", graph_version=1, limits=limits or ExecutionLimits()
        ),
        credential_resolver=resolve,
    )
    return context, requested_bindings


class _FakeSearchHttp:
    def __init__(self, endpoint, *, payload=None, error=None, calls=None):
        self.payload = payload
        self.error = error
        self.calls = calls if calls is not None else []

    async def get_json(self, *, params, headers, control):
        self.calls.append({"params": params, "headers": headers, "control": control})
        if self.error:
            raise self.error
        return self.payload


@pytest.mark.asyncio
async def test_brave_populated_payload_with_lone_surrogates_succeeds(monkeypatch):
    monkeypatch.setattr(
        "src.openship.tools.search.brave.BoundedSearchHttp",
        lambda endpoint, **kwargs: _FakeSearchHttp(
            endpoint,
            payload={
                "web": {
                    "results": [
                        {
                            "title": "Brave\ud800search title",
                            "url": "https://example.com/brave",
                            "description": "A <b>useful</b>\udfff description.",
                        }
                    ]
                }
            },
        ),
    )
    context, requested_bindings = _context()

    result = await search_brave(
        SearchArguments(query="brave search", max_results=1),
        context,
        InvocationControl(),
    )

    assert result.status == "succeeded"
    assert result.observation is not None
    assert result.failure is None
    assert result.observation.items[0].title == "Brave?search title"
    assert result.observation.items[0].snippet == "A useful? description."
    assert result.observation.returned_count == 1
    assert requested_bindings == ["BRAVE_SEARCH_API_KEY"]


@pytest.mark.asyncio
async def test_brave_empty_web_section_succeeds_without_failure(monkeypatch):
    monkeypatch.setattr(
        "src.openship.tools.search.brave.BoundedSearchHttp",
        lambda endpoint, **kwargs: _FakeSearchHttp(endpoint, payload={"web": None}),
    )
    context, _ = _context()
    empty = await search_brave(
        SearchArguments(query="query"), context, InvocationControl()
    )
    assert empty.status == "succeeded"
    assert empty.observation is not None
    assert empty.observation.items == ()
    assert empty.failure is None


@pytest.mark.asyncio
async def test_brave_missing_key_fails_envelope_before_http(monkeypatch):
    def unexpected_http(_endpoint, **_kwargs):
        raise AssertionError("missing Brave key must fail before opening HTTP")

    monkeypatch.setattr("src.openship.tools.search.brave.BoundedSearchHttp", unexpected_http)
    context, requested_bindings = _context({"TAVILY_API_KEY": "tavily-key-must-not-be-used"})

    result = await search_brave(
        SearchArguments(query="query"), context, InvocationControl()
    )

    assert result.status == "failed"
    assert result.observation is None
    assert result.failure is not None
    assert result.failure.code == "missing_credentials"
    assert requested_bindings == ["BRAVE_SEARCH_API_KEY"]
    assert "tavily-key-must-not-be-used" not in str(result.failure.message)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [{"web": "bad"}, {"web": {"results": [{"title": 2, "url": "https://example.com"}]}}],
)
async def test_malformed_brave_payload_fails_envelope_with_invalid_response(monkeypatch, payload):
    monkeypatch.setattr(
        "src.openship.tools.search.brave.BoundedSearchHttp",
        lambda endpoint, **kwargs: _FakeSearchHttp(endpoint, payload=payload),
    )

    result = await search_brave(
        SearchArguments(query="query"), _context()[0], InvocationControl()
    )
    assert result.status == "failed"
    assert result.observation is None
    assert result.failure.code == "invalid_response"
