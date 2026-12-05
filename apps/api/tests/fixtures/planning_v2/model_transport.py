# Task 19E fixture: a strict, static model transport and the local scenario
# scripts it answers from. Pre-generated response JSON only: no live model
# traffic, no refresh during setup or execution. The transport stands in for
# the SDK at its outermost edge and records the bounded request facts;
# everything else a case runs through it is the maintained adapter, runner
# and graph. Exhaustion never repeats the last response, and an unexpected
# request never consumes a scripted entry.  # rayloc:ignore
from __future__ import annotations

import json
from pathlib import Path

from tests.providers.conftest import (
    _Stream,
    error_fixture,
    make_adapter,
    provider_stream,
    sdk_tool_chunk,
)

#: Bounded facts kept per request in the transport's log: never raw bodies.
_FACT_CHARS = 512

#: The read-only view ``seen`` hands back: nested mutation is refused, so the
#: recorded evidence cannot be restaged through the entry it was handed out.
from types import MappingProxyType as _MappingView


def _frozen(value: object):
    """Deep-normalize a recorded fact into immutable structures.

    A request's own dict (a dict-valued ``tool_choice``, the only structured
    fact the adapter hands the transport) must never stay aliased inside the
    recorded evidence: a caller could otherwise restage what the transport saw
    by mutating the object it passed in. Dicts become read-only proxies over
    recursively frozen values, sequences become tuples, scalars stay as they
    are; nothing here returns the caller's object.
    """
    if isinstance(value, dict):
        return _MappingView({str(key): _frozen(item) for key, item in value.items()})
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(_frozen(item) for item in value)
    if isinstance(value, (str, bytes, int, float, bool, type(None))):
        return value
    return str(value)


def _request_facts(kwargs: dict) -> dict:
    messages = kwargs.get("messages") or []
    contents = [
        str(item.get("content") or "")[:_FACT_CHARS]
        for item in messages
        if isinstance(item, dict)
    ]
    tools = tuple(
        str(tool.get("function", {}).get("name") or "")
        for tool in kwargs.get("tools") or ()
        if isinstance(tool, dict)
    )
    return {
        "model": str(kwargs.get("model") or ""),
        "roles": tuple(str(item.get("role") or "") for item in messages if isinstance(item, dict)),
        "contents": tuple(contents),
        "tools": tools,
        "tool_choice": kwargs.get("tool_choice"),
    }


def _seen_facts(request: int, facts: dict) -> dict:
    """Bounded identity only - counts, lengths and ids; never a body.

    Every value is deep-frozen, so nothing in a recorded entry aliases the
    request the transport was handed: the evidence cannot be restaged through
    either the entry or the caller's own objects.
    """
    return {
        "request": request,
        "model": facts["model"],
        "roles": facts["roles"],
        "content_lengths": tuple(len(content) for content in facts["contents"]),
        "tools": facts["tools"],
        "tool_choice": _frozen(facts["tool_choice"]),
    }


class StrictScriptTransport:
    """A scripted transport for the SDK-shaped fixture clients.

    Each request is checked against the next entry's ``expects`` facts BEFORE
    any response is consumed: a wrong stage, a missing fact or an exhausted
    script raises a bounded local ``AssertionError`` and never repeats the
    last response, so no path - normal, retry, restart - falls back anywhere.
    ``requests`` and ``seen`` are read-only accessors; ``seen`` records only
    counts, lengths and bounded identity - never a message body.
    """

    def __init__(self, responses, *, record_path: Path | None = None):
        self._responses = tuple(responses)
        self._consumed = 0
        self._requests = 0
        self._seen: list[dict] = []
        self.closed = False
        self.record_path = record_path

    async def create(self, **kwargs):
        self._requests += 1
        facts = _request_facts(kwargs)
        self._seen.append(_seen_facts(self._requests, facts))
        self._record(facts)
        if self._consumed >= len(self._responses):
            raise AssertionError(
                "exhausted static script: the request beyond the script's "
                f"{len(self._responses)} entries gets no scripted answer "
                f"(request {self.requests})"
            )
        entry = self._responses[self._consumed]
        self._check_expects(entry, facts)
        self._consumed += 1
        answer = entry.get("answer", {})
        if answer.get("raises") is not None:
            raise error_fixture("openai", str(answer["raises"]))
        return _Stream(self._chunks(answer), self)

    def _check_expects(self, entry: dict, facts: dict) -> None:
        expects = entry.get("expects") or {}
        number = self._consumed + 1
        tools_include = tuple(expects.get("tools_include") or ())
        missing_tools = [name for name in tools_include if name not in facts["tools"]]
        if missing_tools:
            raise AssertionError(
                f"static script response {number} expects tools {missing_tools} "
                "in the request this stage made"
            )
        tool_choice = expects.get("tool_choice")
        if tool_choice is not None and facts["tool_choice"] != tool_choice:
            raise AssertionError(
                f"static script response {number} expects tool_choice "
                f"{tool_choice!r}, the request asked {facts['tool_choice']!r}"
            )
        for needle in expects.get("contains") or ():
            if not any(needle in content for content in facts["contents"]):
                raise AssertionError(
                    f"static script response {number} expects {needle!r} "
                    "in the request's message contents"
                )
        model_expected = expects.get("model")
        if model_expected is not None and facts["model"] != model_expected:
            raise AssertionError(
                f"static script response {number} expects model "
                f"{model_expected!r}, the request asked {facts['model']!r}"
            )

    def _chunks(self, answer: dict) -> list:
        if answer.get("parts") is not None:
            from tests.providers.conftest import sdk_chunk

            return [sdk_chunk(content=part) for part in answer["parts"]]
        if answer.get("text") is not None:
            return list(provider_stream("openai", text=(str(answer["text"]),)))
        if answer.get("tool_call") is not None:
            call = answer["tool_call"]
            fragments = [
                {
                    "index": 0,
                    "id": str(call.get("id") or "call-static-1"),
                    "type": "function",
                    "name": str(call["name"]),
                    "arguments": json.dumps(call.get("arguments") or {}),
                }
            ]
            return [sdk_tool_chunk(fragments=fragments, finish_reason="tool_calls")]
        raise AssertionError("static script entry carries no answer")

    def _record(self, facts: dict) -> None:
        if self.record_path is None:
            return
        line = json.dumps(
            {
                "request": self._requests,
                "model": facts["model"],
                "roles": facts["roles"],
                "tools": facts["tools"],
                "tool_choice": facts["tool_choice"],
                "content_lengths": [len(content) for content in facts["contents"]],
            },
            separators=(",", ":"),
        )
        with self.record_path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")

    def aclose(self) -> None:
        self.closed = True

    @property
    def requests(self) -> int:
        return self._requests

    @property
    def seen(self) -> tuple:
        # non-aliasing: each entry is a read-only view, so a caller cannot
        # restage the recorded evidence by mutating what it was handed back
        return tuple(_MappingView(entry) for entry in self._seen)

    @property
    def script_consumed(self) -> int:
        return self._consumed

    @property
    def script_length(self) -> int:
        return len(self._responses)


def load_script(scenario: str) -> tuple[dict, ...]:
    """One scenario's pre-generated response entries, read from local files."""
    script_path = Path(__file__).parent / "responses" / f"{scenario}.json"
    if not script_path.is_file():
        raise AssertionError(f"no static script scenario {scenario!r} on disk")
    with script_path.open(encoding="utf-8") as script:
        entries = json.load(script)
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise AssertionError("static script scenario must be a list of entries")
    return tuple(entries)


def install_static_model(monkeypatch, transport, *, poison_factory_calls: list | None = None):
    """The maintained adapter, with only its external transport replaced.

    The registry factory builds the real adapter class over the scripted
    transport; the real SDK client factory stays untouched unless a case asks
    to poison it. With ``poison_factory_calls`` the maintained adapter's
    client-factory door (``OpenAIAdapter.build_client``) records the attempt
    and RAISES, so a real-provider fallback can never silently pass: tests
    prove the list stays empty on every path they exercise.
    """
    from src.openship.providers.openai import OpenAIAdapter
    from src.openship.providers.registry import _adapter_factories

    monkeypatch.setitem(
        _adapter_factories,
        "openai",
        lambda _profile: make_adapter("openai", transport),
    )
    if poison_factory_calls is None:
        return

    def poison_build_client(adapter_self, config):
        poison_factory_calls.append("build_client")
        raise AssertionError(
            "the real SDK client factory must never build in a Task 19 lane"
        )

    monkeypatch.setattr(OpenAIAdapter, "build_client", poison_build_client)
