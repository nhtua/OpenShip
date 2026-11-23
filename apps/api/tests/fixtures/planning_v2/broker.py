"""Task 19G authenticated JetStream broker scope for the planning-v2 lanes.

TEST scaffolding only: it exposes no production entry point. Contract:

* ``open_broker_scope`` validates the auth file (present, regular, mode **0600**)
  and the SERVER (bare local ``nats://127.0.0.1:<port>`` URL - no embedded
  credentials) and the ACCOUNT (every existing stream/consumer must belong to
  this installation's maintained contract; a drifted or foreign resource means
  QA or another installation occupies the account -> FAIL and request a
  separately supplied test broker; this context never updates or deletes one)
  BEFORE any topology mutation;
* readiness then runs THROUGH the maintained contract: ``stream_configs``,
  ``consumer_configs`` and ``ensure_topology`` are used UNCHANGED, and the only
  resources this context may ever clean up are the ones it recorded as
  SUCCESSFULLY CREATED during its own ``ensure_topology(apply=True)``;
* ``BrokerScope.close()`` deletes only those recorded resources (consumers
  before their streams) and closes its own connections. It never deletes an
  existing stream merely because a name matches;
* the scope's ``repr`` renders names and counts only - role credentials live
  in the 0600 lane file (PATHS in, VALUES never), and nothing here logs a
  credential.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import nats
from nats.errors import Error as NatsError
from nats.js.errors import Error as NatsJSError

from src.openship.messaging.topology import (
    consumer_configs,
    ensure_topology,
    stream_configs,
)


class BrokerAccountNotIsolated(RuntimeError):
    """The broker account already carries resources outside this installation.

    QA streams or another installation occupy the fixed contract names (or a
    foreign stream exists alongside them): a test-only broker/account with no
    foreign resources is required. This context refuses BEFORE any mutation
    and never updates, deletes or renames what it found.
    """


class BrokerAuthFileUnusable(ValueError):
    """The lane auth file is missing, unreadable, or its mode is not 0600."""


class BrokerServerNotIsolated(RuntimeError):
    """The server URL is not a bare local broker endpoint (credential-free)."""


def _lane_stream_names(installation_id) -> tuple[str, ...]:
    return tuple(
        config.name
        for config in stream_configs(installation_id)
        if config.name is not None
    )


def _lane_consumer_names(installation_id) -> tuple[tuple[str, str], ...]:
    return tuple(
        (stream, config.name)
        for stream, config in consumer_configs(installation_id)
        if config.name is not None
    )


async def _account_streams(js) -> tuple[str, ...]:
    names = []
    for info in await js.streams_info():
        names.append(str(info.config.name))
    return tuple(names)


async def _account_consumers(js, streams: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    pairs = []
    for stream in streams:
        for info in await js.consumers_info(stream):
            pairs.append((stream, str(info.name)))
    return tuple(pairs)


class BrokerScope:
    """Context-managed broker account handle for one lane scope."""

    def __init__(self, client, js, installation_id, auth_file, created):
        self.client = client
        self.js = js
        self.installation_id = installation_id
        self.auth_file = auth_file  # PATH only: values live in the 0600 file
        self.created = tuple(created)  # resources THIS context created

    def __repr__(self) -> str:
        # credential-free rendering: names and counts only, never a value.
        created = ",".join(
            f"{pair[0]}/{pair[1]}" if len(pair) == 2 else str(pair[0])
            for pair in self.created
        )
        return f"<BrokerScope installation={self.installation_id.hex} created={created}>"

    async def close(self):
        # OWNED cleanup only: exactly what THIS context recorded as created.
        # A pre-existing contract stream is never deleted because its name
        # matches - cleanup is keyed by the recorded create, not by NAME.
        for stream, name in (item for item in self.created if len(item) == 2):
            try:
                await self.js.delete_consumer(stream, name)
            except (NatsJSError, NatsError):
                pass  # cascade or concurrent cleanup: it is already gone
        for (item,) in (pair for pair in self.created if len(pair) == 1):
            try:
                await self.js.delete_stream(item)
            except (NatsJSError, NatsError):
                pass
        try:
            await self.client.close()
        except NatsError:
            pass


@asynccontextmanager
async def open_broker_scope(
    *,
    server_url: str,
    auth_file: Path,
    installation_id,
):
    """Open one lane broker scope: validate, preflight, then run the contract.

    Every check happens BEFORE any topology mutation; only a fresh-or-matching
    account reaches ``ensure_topology(apply=True)``.
    """
    path = Path(auth_file)
    if not path.is_file():
        raise BrokerAuthFileUnusable(
            f"lane auth file {path.name!r} is missing (paths only, never values)"
        )
    mode = path.stat().st_mode & 0o777
    if mode != 0o600:
        raise BrokerAuthFileUnusable(
            f"lane auth file {path.name!r} must carry mode 0600 (found {mode:o})"
        )
    auth = json.loads(path.read_text(encoding="utf-8"))
    for role in ("admin", "restricted", "relay", "runtime", "api"):
        entry = auth.get(role)
        if not isinstance(entry, dict) or not {"user", "password"} <= set(entry):
            raise BrokerAuthFileUnusable(
                f"lane auth file {path.name!r} lacks the {role!r} role map"
            )

    # SERVER isolation: a bare single local endpoint; embedded user:pass,
    # paths, multiple hosts or a foreign host are refused BEFORE connecting.
    scheme, separator, rest = server_url.partition("://")
    if (
        separator != "://"
        or scheme not in {"nats"}
        or not rest
        or any(marker in rest for marker in ("@", ",", "/"))
    ):
        raise BrokerServerNotIsolated(
            "the lane broker URL must be a bare local nats://127.0.0.1:<port> endpoint"
        )
    host, _, port = rest.partition(":")
    if host != "127.0.0.1" or not port.isdigit():
        raise BrokerServerNotIsolated(
            "the lane broker must be served on 127.0.0.1 with a numeric port"
        )

    admin = auth["admin"]
    client = await nats.connect(
        server_url,
        user=admin["user"],
        password=admin["password"],  # rayloc:ignore
        name="openship-planning-v2-broker-scope",
        connect_timeout=2,
    )
    try:
        js = client.jetstream(timeout=5)
        contract_streams = _lane_stream_names(installation_id)
        contract_consumers = _lane_consumer_names(installation_id)

        # ACCOUNT isolation preflight - READ-ONLY enumeration, before anything
        # mutates: every existing resource must belong to this installation's
        # contract, and the contract resources that exist must match its
        # configs (fixed names with foreign subjects are NOT enough).
        existing_streams = await _account_streams(js)
        foreign_streams = [
            name for name in existing_streams if name not in contract_streams
        ]
        if foreign_streams:
            raise BrokerAccountNotIsolated(
                "the account carries foreign streams "
                f"{sorted(foreign_streams)!r}: a separately supplied test broker "
                "is required (no name reuse across installations)"
            )
        existing_consumers = await _account_consumers(js, existing_streams)
        foreign_consumers = [
            pair for pair in existing_consumers if pair not in contract_consumers
        ]
        if foreign_consumers:
            raise BrokerAccountNotIsolated(
                "the account carries foreign consumers "
                f"{sorted(map(str, foreign_consumers))!r}: test-broker isolation "
                "not established"
            )
        report = await ensure_topology(
            apply=False, js=js, installation_id=installation_id
        )
        drifted = [item.name for item in report.streams if item.status == "drift"]
        drifted += [
            f"{item.stream}.{item.name}"
            for item in report.consumers
            if item.status == "drift"
        ]
        if drifted:
            raise BrokerAccountNotIsolated(
                f"contract resources drifted {drifted!r}: the account is occupied "
                "by another installation; request a separate test broker"
            )

        # Readiness THROUGH the maintained contract; this is the ONLY mutation.
        applied = await ensure_topology(
            apply=True, js=js, installation_id=installation_id
        )
        if not applied.ready:
            not_ready = [
                item.name
                for item in (*applied.streams, *applied.consumers)
                if item.status != "ready"
            ]
            raise BrokerAccountNotIsolated(
                f"broker topology not ready {not_ready!r} after the contract apply"
            )
        created = [
            (name,)
            for name in contract_streams
            if name not in existing_streams
        ]
        created += [
            pair
            for pair in contract_consumers
            if pair not in existing_consumers
        ]
        scope = BrokerScope(client, js, installation_id, path, created)
        try:
            yield scope
        finally:
            await scope.close()
    except BaseException:
        # a refused preflight or a setup failure closes only the connection:
        # it deletes NOTHING, since no create was recorded by this context.
        try:
            await client.close()
        except NatsError:
            pass
        raise
