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
* OWNERSHIP (G1) is decidable only with a durable create-proof, never a name
  difference: the account preflight proves it is EMPTY before the apply, the
  apply runs inside a wall-clock window this context owns, and after the apply
  each contract resource is re-read - it is recorded ONLY if absent in the
  preflight, its ``created`` stamp falls inside this context's window and it
  is still unpopulated. A concurrent creator's resource fails the proof and is
  REFUSED and left IN PLACE, never recorded and never deleted;
* the scope's ``repr`` renders names and counts only - role credentials live
  in the 0600 lane file (PATHS in, VALUES never), and nothing here logs a
  credential.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import nats
from nats.errors import Error as NatsError
from nats.js.errors import Error as NatsJSError
from nats.js.errors import NotFoundError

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


def _create_time_proof(created_at, apply_started, apply_ended) -> bool:
    """True only when the broker's own stamp falls inside THIS window.

    The lane broker's ``created`` field is a UTC datetime with microsecond
    precision from the same host clock, so a resource supplied by a
    concurrent creator BEFORE the apply window opens fails this test -
    ownership is a durable attribute, never a name match.
    """
    if created_at is None:
        return False
    stamp = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    return (
        apply_started - timedelta(milliseconds=100)
        <= stamp
        <= apply_ended + timedelta(milliseconds=500)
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
        # contract (fixed names with foreign subjects are NOT enough).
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
        # G1: EMPTY-before-apply. Ownership of created resources is decidable
        # ONLY on a fresh account: any pre-existing resource - even under a
        # CONTRACT name - is not this context's to create or clean up, so the
        # context refuses before any mutation. A name-only match is never
        # sufficient.
        if existing_streams or existing_consumers:
            raise BrokerAccountNotIsolated(
                "the account is not empty before the contract apply: found "
                f"streams {sorted(existing_streams)!r}, consumers "
                f"{sorted(map(str, existing_consumers))!r}; created-resource "
                "ownership is decidable only on an empty lane account "
                "(EMPTY-before-apply + this context's create-proof window), "
                "never by name difference"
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

        # Readiness THROUGH the maintained contract; this is the ONLY mutation,
        # bracketed by THIS context's own wall-clock window.
        apply_started = datetime.now(UTC)
        applied = await ensure_topology(
            apply=True, js=js, installation_id=installation_id
        )
        apply_ended = datetime.now(UTC)
        if not applied.ready:
            not_ready = [
                item.name
                for item in (*applied.streams, *applied.consumers)
                if item.status != "ready"
            ]
            raise BrokerAccountNotIsolated(
                f"broker topology not ready {not_ready!r} after the contract apply"
            )

        # OWNERSHIP by durable create-proof, never name difference: re-read
        # the account and record a resource ONLY when the broker's own
        # attributes prove THIS context created it inside the apply window
        # (absent in the preflight, created_at inside the window, unpopulated).
        created: list = []
        unowned: list = []
        for name in contract_streams:
            try:
                info = await js.stream_info(name)
            except NotFoundError:
                continue  # the create failed: NOT recorded, owns nothing
            if (
                _create_time_proof(info.created, apply_started, apply_ended)
                and (info.state.messages or 0) == 0
            ):
                created.append((name,))
            else:
                unowned.append(name)
        for stream, name in contract_consumers:
            try:
                consumer = await js.consumer_info(stream, name)
            except NotFoundError:
                continue  # the create failed: NOT recorded, owns nothing
            backlog_free = (
                (consumer.num_ack_pending or 0) == 0
                and (consumer.num_pending or 0) == 0
                and (consumer.num_redelivered or 0) == 0
                and (consumer.delivered is None or consumer.delivered.consumer_seq == 0)
            )
            if (
                _create_time_proof(consumer.created, apply_started, apply_ended)
                and backlog_free
            ):
                created.append((stream, name))
            else:
                unowned.append(f"{stream}/{name}")
        if unowned:
            # A concurrent creator supplied these: attributes do not match
            # this context's window/creation, so ownership is UNVERIFIED -
            # refuse, leave them IN PLACE, and record no cleanup for them.
            raise BrokerAccountNotIsolated(
                "concurrent creators supplied "
                f"{sorted(unowned)!r} during the apply: durable create proof "
                "failed (created_at outside this context's apply window or "
                "already populated); left in place, NOT recorded - this "
                "context owns no cleanup for resources it did not create"
            )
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
