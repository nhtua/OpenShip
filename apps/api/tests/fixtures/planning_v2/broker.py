"""Task 19G authenticated JetStream broker scope for the planning-v2 lanes.

TEST scaffolding only: it exposes no production entry point. Contract:

* ``open_broker_scope`` validates the auth file (present, regular, mode **0600**)
  and the SERVER (bare local ``nats://127.0.0.1:<port>`` URL - no embedded
  credentials) BEFORE any topology mutation;
* LANE-EXCLUSIVE BOUNDARY (L1): the lane ``nats.conf`` this context writes
  grants the contract create/publish topics (``$JS.API.STREAM.CREATE``/
  ``UPDATE``, ``$JS.API.CONSUMER.(DURABLE.)CREATE`` for every contract stream)
  to EXACTLY ONE principal - the scope's own lane user. Admin and every other
  principal hold INFO/SUBSCRIBE service verbs only (extra ``$JS.*`` verbs
  outside the contract create topics are fine). The fixture PARSES THE CONF IT
  READS and refuses BEFORE any mutation when the boundary is not established
  (credential-free: principal names and counts only), so a create captured
  during the apply window can only be this context's: the boundary, not a
  timestamp heuristic, is what makes in-window ownership decidable;
* readiness then runs THROUGH the maintained contract: ``stream_configs``,
  ``consumer_configs`` and ``ensure_topology`` are used UNCHANGED, and the only
  resources this context may ever clean up are the ones it recorded as
  SUCCESSFULLY CREATED during its own ``ensure_topology(apply=True)``;
* ``BrokerScope.close()`` deletes only those recorded resources (consumers
  before their streams) and closes its own connections. It never deletes an
  existing stream merely because a name matches;
* OWNERSHIP (G1) is decidable only with the durable create-proof: the account
  preflight proves it is EMPTY before the apply, the apply runs inside a wall-
  clock window this context owns, and after the apply each contract resource
  is re-read - it is recorded ONLY if absent in the preflight, its ``created``
  stamp falls inside this context's window and it is still unpopulated. A
  concurrent creator's resource fails the proof and is REFUSED and left IN
  PLACE, never recorded and never deleted;
* the scope's ``repr`` renders names and counts only - role credentials live
  in the 0600 lane file (PATHS in, VALUES never), and nothing here logs a
  credential.
"""

from __future__ import annotations

import json
import os
import re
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

    QA streams or another installation occupy the fixed contract names, a
    foreign stream exists alongside them, or the lane-exclusive publish
    boundary is not established: a test-only broker/account with no foreign
    resources is required. This context refuses BEFORE any mutation and never
    updates, deletes or renames what it found.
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


#: The API request subjects a contract-resource create/update needs: granting
#: PUBLISH of ANY of these to a principal is what lets it create contract
#: resources. Extra grants elsewhere ($JS.API.INFO, deletes, INFO reads) do
#: not make a principal able to create.
_CONTRACT_CREATE_TOPICS = (
    "STREAM.CREATE",
    "STREAM.UPDATE",
    "CONSUMER.CREATE",
    "CONSUMER.DURABLE.CREATE",
)


def _subject_matches(pattern: str, subject: str) -> bool:
    """NATS subject matching: ``*`` matches one token, ``>`` matches the rest."""
    pattern_tokens = pattern.split(".")
    subject_tokens = subject.split(".")
    for index, token in enumerate(pattern_tokens):
        if token == ">":
            return index < len(subject_tokens)
        if index >= len(subject_tokens):
            return False
        if token != "*" and token != subject_tokens[index]:
            return False
    return len(pattern_tokens) == len(subject_tokens)


def _contract_topic_subjects(installation_id) -> tuple[str, ...]:
    """Every API request subject a contract-resource create/update uses."""
    subjects: list[str] = []
    for name in _lane_stream_names(installation_id):
        subjects += [
            f"$JS.API.STREAM.CREATE.{name}",
            f"$JS.API.STREAM.UPDATE.{name}",
        ]
    for stream, name in _lane_consumer_names(installation_id):
        subjects += [
            f"$JS.API.CONSUMER.CREATE.{stream}.{name}",
            f"$JS.API.CONSUMER.DURABLE.CREATE.{stream}.{name}",
        ]
    return tuple(subjects)


def _lane_publish_boundary(
    conf_text: str, contract_subjects: tuple[str, ...]
) -> tuple[str | None, frozenset[str]]:
    """Lane-exclusive boundary: principals that can PUBLISH contract topics.

    Returns the single grant holder (or ``None``) and the FULL set of
    principals whose publish grants reach any contract create/update topic.
    Credential-free: principal names only, never their passwords.
    """
    grants = _dcs_publish_grants(conf_text)
    holders = frozenset(
        principal
        for principal, patterns in grants
        if any(
            _subject_matches(pattern, subject)
            for pattern in patterns
            for subject in contract_subjects
        )
    )
    lane_principal = next(
        (
            principal
            for principal, patterns in grants
            if any(
                _subject_matches(pattern, subject)
                for pattern in patterns
                for subject in contract_subjects
            )
        ),
        None,
    )
    return lane_principal, holders


def _dcs_publish_grants(conf_text: str) -> list[tuple[str, list[str]]]:
    """Principal publish-pattern lists from a lane nats.conf (names only).

    Parses the fixed generated shape: one ``user: "<name>"`` entry per
    principal with a ``permissions: { publish: [...] }`` list. Password
    VALUES are matched only to reach the next field; they are never returned.
    """
    grants: list[tuple[str, list[str]]] = []
    pattern = re.compile(
        r'user:\s*"([^"]+)"'  # principal name
        r".*?publish:\s*\[(.*?)\]",  # its publish pattern list
        re.DOTALL,
    )
    for match in pattern.finditer(conf_text):
        principal = match.group(1)
        items = re.findall(r'"([^"]*)"', match.group(2))
        grants.append((principal, items))
    return grants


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


async def _owned_cleanup_after_mutated_apply(
    js, installation_id, apply_started, apply_ended
) -> None:
    """Best-effort cleanup AFTER a mutated apply: proven-created names only.

    Re-reads the account and deletes a contract resource ONLY when the broker's
    own ``created`` stamp falls inside this context's apply window, so a partial
    apply leaves nothing stranded while a resource this context never created
    is never touched. Every delete is best-effort: a name already gone, or one
    whose re-read fails, is left alone and never masks the original failure.
    """
    for stream, name in _lane_consumer_names(installation_id):
        try:
            consumer = await js.consumer_info(stream, name)
            if _create_time_proof(consumer.created, apply_started, apply_ended):
                await js.delete_consumer(stream, name)
        except (NotFoundError, NatsJSError, NatsError):
            continue
    for name in _lane_stream_names(installation_id):
        try:
            info = await js.stream_info(name)
            if _create_time_proof(info.created, apply_started, apply_ended):
                await js.delete_stream(name)
        except (NotFoundError, NatsJSError, NatsError):
            continue


@asynccontextmanager
async def open_broker_scope(
    *,
    server_url: str,
    auth_file: Path,
    installation_id,
    conf_file: Path | None = None,
):
    """Open one lane broker scope: validate, preflight, then run the contract.

    Every check - auth file, server URL, lane-exclusive boundary - happens
    BEFORE any topology mutation; only a fresh-or-matching account reaches
    ``ensure_topology(apply=True)``.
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
    for role in ("admin", "restricted", "relay", "runtime", "api", "lane"):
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

    # LANE-EXCLUSIVE BOUNDARY (L1), established from the conf this context's
    # setup wrote - parsed HERE, before any connect and before any mutation.
    # The contract create/publish topics must reach exactly ONE principal: that
    # is what makes in-window ownership decidable (a timestamp heuristic alone
    # is NOT creator identity). Credential-free: principal names and counts
    # only, never a password value.
    conf_path = Path(conf_file) if conf_file is not None else Path(
        os.environ.get("TEST_NATS_SERVER_CONFIG", "")
    )
    if not conf_path.is_file():
        raise BrokerServerNotIsolated(
            f"lane server config {conf_path.name!r} is missing: the lane-exclusive "
            "broker boundary cannot be established, refused before mutation"
        )
    lane_principal, holders = _lane_publish_boundary(
        conf_path.read_text(encoding="utf-8"),
        _contract_topic_subjects(installation_id),
    )
    if len(holders) != 1:
        raise BrokerAccountNotIsolated(
            f"the lane boundary is not established: {len(holders)} principals "
            f"{sorted(holders)!r} can PUBLISH the contract create/update topics - "
            "the lane broker conf must grant the contract topics to exactly one "
            "principal (credential-free: principal names only)"
        )
    lane = auth["lane"]
    if lane["user"] != lane_principal:
        raise BrokerAccountNotIsolated(
            f"the single contract-publish principal {lane_principal!r} is not the "
            "lane principal in the auth file: the scope must run as the one "
            "principal the conf grants the contract topics to"
        )
    client = await nats.connect(
        server_url,
        user=lane["user"],
        password=lane["password"],  # rayloc:ignore
        name="openship-planning-v2-broker-scope",
        connect_timeout=2,
    )
    apply_started = None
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
        claimed_streams = {
            item.name for item in applied.streams if item.status == "ready"
        }
        claimed_consumers = {
            (item.stream, item.name)
            for item in applied.consumers
            if item.status == "ready"
        }
        created: list = []
        unowned: list = []
        for name in contract_streams:
            try:
                info = await js.stream_info(name)
            except NotFoundError:
                if name in claimed_streams:
                    # The report claimed this READY but the account lacks it:
                    # never a silent continue - the claim and the account
                    # disagree, so the scope cannot be handed out. The names
                    # already proven created are cleaned by the teardown below.
                    raise BrokerAccountNotIsolated(
                        f"the applied report claimed {name!r} ready but the account "
                        f"is missing {name}: a claimed-ready create cannot be "
                        "silently ignored (credential-free: names only)"
                    ) from None
                continue  # a failed create BEFORE any ready claim: owns nothing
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
                if (stream, name) in claimed_consumers:
                    raise BrokerAccountNotIsolated(
                        f"the applied report claimed {stream}/{name} ready but the "
                        f"account is missing {stream} consumer {name}: the claim "
                        "and the account disagree (credential-free: names only)"
                    ) from None
                continue  # a failed create BEFORE any ready claim: owns nothing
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
        # A failure AFTER the apply mutated the account - including a create
        # that failed MID-WAY through the contract - deletes on a best-effort
        # basis ONLY the names the broker proves were created inside this
        # window, so a partial apply leaves nothing stranded. A refused
        # preflight mutated NOTHING: it closes its connection and deletes
        # NOTHING, leaving any foreign account exactly as found.
        if apply_started is not None:
            try:
                await _owned_cleanup_after_mutated_apply(
                    js, installation_id, apply_started, datetime.now(UTC)
                )
            except (NatsJSError, NatsError):
                pass
        try:
            await client.close()
        except NatsError:
            pass
        raise
