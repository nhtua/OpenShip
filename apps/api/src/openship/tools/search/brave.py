"""Maintained Brave web-search implementation, independent of Tavily."""

from __future__ import annotations

from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import unquote

from pydantic import ValidationError

from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef, ToolFailure
from src.openship.connectors.credentials.broker import ConnectorCredentialError
from src.openship.providers.errors import ProviderError
from src.openship.tools.search.contracts import (
    SearchArguments,
    SearchEnvelope,
    SearchItem,
    SearchObservation,
)
from src.openship.tools.search.http import (
    BRAVE_SEARCH_ENDPOINT,
    BoundedSearchHttp,
    SearchToolError,
)

_CREDENTIAL_BINDING = "BRAVE_SEARCH_API_KEY"


class _TextOnly(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_text(value: str) -> str:
    value = value.encode("utf-8", "replace").decode("utf-8")
    parser = _TextOnly()
    parser.feed(value)
    parser.close()
    return " ".join("".join(parser.parts).split())


def _failure(code: str) -> SearchEnvelope:
    return SearchEnvelope(
        status="failed",
        observation=None,
        failure=ToolFailure(code=code, message=f"web search failed: {code}"),
    )


def _truncate_utf8(value: str, maximum: int) -> tuple[str, bool]:
    raw = value.encode("utf-8")
    if len(raw) <= maximum:
        return value, False
    return raw[:maximum].decode("utf-8", "ignore"), True


def _reference(context) -> CapabilityRef:
    pinned = getattr(context.execution, "allowed_capabilities", ())
    for reference in pinned:
        if reference.id == "brave_web_search":
            return reference
    manifest = next(
        item for item in list_capability_manifests() if item.id == "brave_web_search"
    )
    return CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )


async def search_brave(
    arguments: SearchArguments,
    context,
    control,
) -> SearchEnvelope:
    """Issue one Brave web search and return a bounded normalized envelope."""
    try:
        credential = context.credential_resolver(_CREDENTIAL_BINDING)
    except ConnectorCredentialError as refused:
        return _failure(refused.code)
    except Exception:  # noqa: BLE001 - resolver failures may contain secret/config details.
        return _failure("missing_credentials")
    if (
        not isinstance(credential, str)
        or not credential
        or credential != credential.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in credential)
    ):
        return _failure("missing_credentials")

    request = BoundedSearchHttp(
        BRAVE_SEARCH_ENDPOINT,
        max_response_bytes=min(
            context.execution.limits.max_http_response_bytes,
            2 * 1024 * 1024,
        ),
        timeout_seconds=context.execution.limits.operation_timeout_seconds,
    )
    try:
        payload = await request.get_json(
            params={
                "q": arguments.query,
                "count": arguments.max_results,
                "text_decorations": "false",
                "result_filter": "web",
            },
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": credential,
            },
            control=control,
        )
    except SearchToolError as exc:
        return _failure(exc.code)
    except ProviderError as exc:
        if exc.code == "cancelled":
            return _failure("cancelled")
        return _failure("provider_unavailable")
    except Exception:  # noqa: BLE001 - only fixed, provider-safe failures may cross this boundary.
        return _failure("provider_unavailable")

    web = payload.get("web")
    if web is None:
        source_results = []
    elif isinstance(web, dict) and isinstance(web.get("results"), list):
        source_results = web["results"]
    else:
        return _failure("invalid_response")

    truncated = len(source_results) > arguments.max_results
    items = []
    for rank, raw in enumerate(source_results[: arguments.max_results], start=1):
        if not isinstance(raw, dict):
            return _failure("invalid_response")
        title = raw.get("title")
        url = raw.get("url")
        snippet = raw.get("description", "")
        if snippet is None:
            snippet = ""
        if not isinstance(title, str) or not isinstance(url, str) or not isinstance(snippet, str):
            return _failure("invalid_response")

        title = _plain_text(title)
        snippet = _plain_text(snippet)
        if credential in title or credential in snippet or credential in unquote(url):
            truncated = True
            continue
        try:
            url_bytes = url.encode("utf-8", "strict")
        except UnicodeEncodeError:
            return _failure("invalid_response")
        if len(url_bytes) > 2048:
            truncated = True
            continue
        title, title_truncated = _truncate_utf8(title, 512)
        snippet, snippet_truncated = _truncate_utf8(snippet, 2048)
        truncated = truncated or title_truncated or snippet_truncated
        if not title:
            truncated = True
            continue
        try:
            item = SearchItem(title=title, url=url, snippet=snippet, rank=rank)
        except ValidationError:
            truncated = True
            continue
        items.append(item)

    manifest_ref = _reference(context)
    try:
        return SearchEnvelope(
            status="succeeded",
            observation=SearchObservation(
                schema_version=1,
                tool=manifest_ref,
                query=arguments.query,
                observed_at=datetime.now(UTC),
                requested_count=arguments.max_results,
                returned_count=len(items),
                items=tuple(items),
                truncated=truncated,
                provider_metadata={},
            ),
            failure=None,
        )
    except ValidationError as exc:
        if any(
            "normalized observation exceeds the byte limit" in error["msg"]
            for error in exc.errors()
        ):
            return _failure("output_limit_exceeded")
        return _failure("invalid_response")
