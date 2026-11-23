"""Task 19G authenticated JetStream broker scope for the planning-v2 lanes.

TEST scaffolding only: it exposes no production entry point. Contract:

* ``open_broker_scope`` PROVISIONS ITS OWN lane broker per context: a fresh
  jetstream store, a fresh ``nats.conf`` whose first line carries a per-run NONCE
  (``# openship-lane-nonce=<token>``) and a per-context unique publish principal
  ``lane_<random hex>`` with fresh random credentials ONLY this context holds
  (0600 auth file; admin and every other principal keep INFO/SUBSCRIBE service
  verbs and NO publish grant on any contract create/update topic). The conf is
  not merely READ: this context wrote it and started the container from exactly
  that file, so the boundary is BOUND to the connected server - read-only
  observation ties them together (the connected URL is the generated container's
  mapped port, and the account starts EMPTY in the generated store);
* NONCE ATTESTATION: the scope refuses BEFORE connecting when the conf it attests
  carries no nonce marker, when its nonce does not match the expected one, or
  when the contract create/update API-request subjects reach anything other than
  EXACTLY ONE publish principal. Only the attested single principal connects.
  Credential-free: principal names, counts and the nonce MARKER only - never the
  nonce token's value, never a password;
* CREDENTIAL EXCLUSIVITY IS THE OWNERSHIP PROOF: only this context holds the
  attested principal's credentials, so no other client on that server can create
  a contract resource at all. The ``created`` stamp is therefore a teardown-window
  SELECTOR (which recorded names to remove when a partial apply leaves work
  behind), never creator identity;
* readiness runs THROUGH the maintained contract: ``stream_configs``,
  ``consumer_configs`` and ``ensure_topology`` are used UNCHANGED, and the only
  resources this context may clean up are ones it recorded as SUCCESSFULLY CREATED
  behind a ``NotFoundError`` pre-read - the create-only rule, because
  ``create_or_update`` is upsert-capable and an upsert of a pre-existing resource
  claims nothing;
* ``BrokerScope.close()`` runs cleanup EXACTLY ONCE, deletes owned consumers
  before their streams, and REFUSES (credential-free report, delete never
  attempted) any stream delete whose re-read still shows an unrecorded consumer
  under it - a stream delete cascades over consumers this context does not own.
  Cleanup is best effort: names it could not remove are REPORTED as possible
  leaks, never claimed absent;
* the scope's ``repr`` renders names and counts only - role credentials live in
  the 0600 lane file (PATHS in, VALUES never), and nothing here logs a credential.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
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

#: Qualified lane server image and the mount layout ``scripts/qualify_jetstream.py``
#: provisions (read-only model): conf at ``/etc/nats/nats.conf``, jetstream store at
#: ``/data``. Credential-free; the image carries no secret.
_LANE_SERVER_IMAGE = "docker.io/library/nats:2.15.1@sha256:023a08c46caa5aff878fb86841187bebfdad9a6e3c552ba5c1a1e18938bbf88a"
_LANE_CONF_MOUNT = "/etc/nats/nats.conf"
_LANE_STORE_MOUNT = "/data"
_LANE_LISTEN_PORT = 4222
_LANE_CONTAINER_PREFIX = "openship-19g-lane-"
#: The container-name pattern ``scripts/qualify_jetstream.py`` uses for a lane
#: run's OWN qualification broker. The fixture's container names never match it,
#: so a lane run's teardown regex can never remove this context's container - and
#: this fixture's teardown can never remove one of those. Credential-free names.
_JETSTREAM_LANE_PATTERN = r"openship-jetstream-qual-[0-9a-f]{12}"
_DEV_NATS_CONTAINER = "openship-dev-nats-1"
_LANE_NONCE_MARKER = "# openship-lane-nonce="
_LANE_PRINCIPAL_PREFIX = "lane_"
_LANE_SERVICE_ROLES = ("admin", "restricted", "relay", "runtime", "api")


class BrokerAccountNotIsolated(RuntimeError):
    """The broker account carries resources outside this context's contract.

    A pre-existing (foreign) broker cannot be sanitized: it may hold resources
    this context was not told about, its accounts may be shared, and deleting
    them would violate isolation for every other consumer of that broker. When
    QA streams or another installation occupy the fixed contract names, a
    foreign stream exists alongside them, a concurrent creator supplied a
    contract resource, a create/update claims a resource that is not there, or
    an unrecorded consumer still sits under a stream this context would delete,
    a test-only broker/account with no foreign resources is required. This
    context refuses BEFORE any further mutation and never updates, deletes or
    renames what it found.
    """


class BrokerAuthFileUnusable(ValueError):
    """The lane auth file is missing, unreadable, or its mode is not 0600."""


class BrokerServerNotIsolated(RuntimeError):
    """The server is not a bare local endpoint or its conf is not attested.

    A lane server whose conf this context did not generate (no nonce marker, a
    nonce that is not the expected one, or a conf whose contract create topics
    reach more than one publish principal) is not this context's broker: the
    boundary is not bound to what it connects, so the scope refuses BEFORE
    connecting. Credential-free: principal names and counts only.
    """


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


def _lane_stream_specs(installation_id) -> tuple[tuple[str, object], ...]:
    return tuple(
        (config.name, config)
        for config in stream_configs(installation_id)
        if config.name is not None
    )


def _lane_consumer_specs(installation_id) -> tuple[tuple[str, object], ...]:
    return tuple(
        (stream, config)
        for stream, config in consumer_configs(installation_id)
        if config.name is not None
    )


def _create_time_proof(created_at, apply_started, apply_ended) -> bool:
    """True only when the broker's own ``created`` stamp is inside THIS window.

    Teardown-window SELECTOR only. Credential exclusivity (one publish principal
    whose credentials only this context holds) is what establishes WHO may create
    a contract resource at all; this stamp only decides which RECORDED names to
    remove when a partial apply leaves work behind. Never creator identity.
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
#: PUBLISH of ANY of these to a principal is what lets it create that contract
#: resource. The maintained doors publish the SUFFIXED form
#: (``nats/js/manager.py`` sends ``$JS.API.STREAM.CREATE.<name>`` and, for
#: consumers, ``$JS.API.CONSUMER.DURABLE.CREATE.<stream>.<config.name>.<config.filter_subject>``),
#: so a grant covering only the unsuffixed form is NOT a create grant.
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
    """Every API request subject a contract-resource create/update publishes.

    BOTH shapes are included: the plain subject the door uses and the
    filter-subject-suffixed form (``add_consumer`` publishes
    ``...CREATE.<stream>.<name>.<filter_subject>``), so a principal able to
    publish EITHER form of a contract topic counts as able to create it.
    """
    subjects: list[str] = []
    for stream, _config in _lane_stream_specs(installation_id):
        for verb in _CONTRACT_CREATE_TOPICS[:2]:
            subjects.append(f"$JS.API.{verb}.{stream}")
    for stream, config in _lane_consumer_specs(installation_id):
        for verb in _CONTRACT_CREATE_TOPICS[2:]:
            subjects.append(f"$JS.API.{verb}.{stream}.{config.name}")
            if config.filter_subject is not None:
                # the maintained door publishes the SUFFIXED form
                # (``topology.py`` sends CONSUMER.CREATE.<stream>.<name>.<filter_subject>)
                subjects.append(
                    f"$JS.API.{verb}.{stream}.{config.name}.{config.filter_subject}"
                )
    return tuple(subjects)


def _lane_publish_grants(conf_text: str) -> list[tuple[str, list[str]]]:
    """Principal publish-pattern lists from a lane nats.conf (names only).

    Parses the fixed generated shape: one ``user: "<name>"`` entry per
    principal with a ``permissions: { publish: [...] }`` list. Password VALUES
    are matched only to reach the next field; they are never returned.
    """
    grants: list[tuple[str, list[str]]] = []
    pattern = re.compile(
        r'user:\s*"([^"]+)"\s*\n\s*password:\s*"[^"]*"\s*\n'
        r"\s*permissions:\s*\{\s*publish:\s*\[(.*?)\]",
        re.DOTALL,
    )
    for match in pattern.finditer(conf_text):
        principal, raw = match.group(1), match.group(2)
        grants.append((principal, re.findall(r'"([^"]*)"', raw)))
    return grants


def _lane_nonce(conf_text: str) -> str | None:
    """The conf's per-run nonce (the value is compared, never logged here)."""
    for line in conf_text.splitlines():
        if line.startswith(_LANE_NONCE_MARKER):
            return line[len(_LANE_NONCE_MARKER) :].strip() or None
    return None


def _lane_publish_boundary(
    conf_text: str, contract_subjects: tuple[str, ...]
) -> tuple[str | None, frozenset[str]]:
    """Lane-exclusive boundary: principals that can PUBLISH contract topics.

    Returns the single grant holder (or ``None``) and the FULL set of principals
    whose publish grants reach any contract create/update topic. Credential-free:
    principal names only, never their passwords.
    """
    grants = _lane_publish_grants(conf_text)
    holders = frozenset(
        principal
        for principal, patterns in grants
        if any(
            _subject_matches(pattern, subject)
            for pattern in patterns
            for subject in contract_subjects
        )
    )
    ordered = [principal for principal, _ in grants if principal in holders]
    return (ordered[0] if ordered else None), holders


def _lane_principal_name() -> str:
    """Fresh per-context publish principal NAME (credential-free)."""
    return f"{_LANE_PRINCIPAL_PREFIX}{secrets.token_hex(4)}"


def _lane_service_grants() -> list[str]:
    """INFO/SUBSCRIBE-side service verbs: NO publish grant on a create topic."""
    return [
        "$JS.API.INFO",
        "$JS.API.STREAM.LIST",
        "$JS.API.STREAM.INFO.>",
        "$JS.API.CONSUMER.LIST.>",
        "$JS.API.CONSUMER.INFO.>",
        "$JS.API.STREAM.MSG.GET.>",
        "$JS.API.CONSUMER.MSG.NEXT.>",
        "$JS.ACK.>",
        "openship.>",
    ]


def _lane_create_grants(
    hex_id: str, *, installation_id=None, omit_create_for: str | None = None
) -> list[str]:
    """Every grant the single contract-publish principal needs to run the contract.

    ``omit_create_for`` exists for the induced-failure pin: the principal keeps
    every contract grant EXCEPT that one stream's create/update, so the
    maintained door refuses mid-apply and the fixture's teardown must not strand
    what landed before it.
    """
    wildcarded = [
        grant
        for grant in (
            "$JS.API.STREAM.CREATE.>",
            "$JS.API.STREAM.UPDATE.>",
            "$JS.API.STREAM.DELETE.>",
            "$JS.API.STREAM.PURGE.>",
            "$JS.API.STREAM.INFO.>",
            "$JS.API.STREAM.LIST",
            "$JS.API.STREAM.MSG.GET.>",
            "$JS.API.STREAM.MSG.DELETE.>",
            "$JS.API.CONSUMER.CREATE.>",
            "$JS.API.CONSUMER.DURABLE.CREATE.>",
            "$JS.API.CONSUMER.DELETE.>",
            "$JS.API.CONSUMER.PAUSE.>",
            "$JS.API.CONSUMER.INFO.>",
            "$JS.API.CONSUMER.LIST.>",
            f"openship.{hex_id}.v1.>",
            "openship.>",
            "$JS.ACK.>",
            "$JS.API.CONSUMER.MSG.NEXT.>",
        )
        if grant not in {"$JS.API.STREAM.CREATE.>", "$JS.API.STREAM.UPDATE.>"}
        or omit_create_for is None
    ]
    if omit_create_for is not None and installation_id is not None:
        for name in _lane_stream_names(installation_id):
            if name == omit_create_for:
                continue
            wildcarded += [f"$JS.API.STREAM.CREATE.{name}", f"$JS.API.STREAM.UPDATE.{name}"]
    return wildcarded


def _lane_user_block(entry: dict, pubs: list[str], subs: list[str]) -> str:
    publish = ", ".join(f'"{pattern}"' for pattern in pubs)
    subscribe = ", ".join(f'"{pattern}"' for pattern in subs)
    return (
        f'    {{\n      user: "{entry["user"]}"\n'
        f'      password: "{entry["password"]}"\n'
        f"      permissions: {{ publish: [{publish}], subscribe: [{subscribe}] }}\n"
        f"    }}\n"
    )


def _render_lane_conf(
    auth: dict, *, nonce: str, hex_id: str, lane_grants: list[str]
) -> str:
    """The lane ``nats.conf`` THIS context generates, nonce marker first.

    Exactly one principal (the fresh lane principal in ``auth['lane']``) holds
    the contract create grants; every other role keeps service verbs only. The
    nonce token is written into the conf but never logged by this module.
    """
    users = [
        _lane_user_block(auth[role], _lane_service_grants(), [">"])
        for role in _LANE_SERVICE_ROLES
    ]
    users.append(_lane_user_block(auth["lane"], lane_grants, [">"]))
    return (
        f"{_LANE_NONCE_MARKER}{nonce}\n"
        "listen: 0.0.0.0:4222\n"
        "jetstream {\n"
        f'  store_dir: "{_LANE_STORE_MOUNT}"\n'
        "  max_mem_store: 67108864\n"
        "  max_file_store: 2147483648\n"
        "  sync_interval: 100ms\n"
        "}\n"
        "authorization {\n"
        "  users: [\n"
        f"{''.join(users)}  ]\n"
        "}\n"
    )


def _lane_user_blocks_with_extra_publishers(
    auth: dict, hex_id: str, lane_grants: list[str], extra_publishers: tuple[str, ...]
) -> str:
    """Conf user blocks; ``extra_publishers`` exists only for the refusal pins."""
    users = [
        _lane_user_block(auth[role], _lane_service_grants(), [">"])
        for role in _LANE_SERVICE_ROLES
    ]
    users.append(_lane_user_block(auth["lane"], lane_grants, [">"]))
    for usurper in extra_publishers:
        users.append(_lane_user_block(auth[usurper], _lane_create_grants(hex_id), [">"]))
    return "".join(users)


def _lane_host_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _generate_lane_broker(
    *,
    installation_id,
    extra_publishers: tuple[str, ...] = (),
    omit_create_for: str | None = None,
) -> dict:
    """Write THIS context's conf+auth (no server yet): nonce, fresh principal.

    Fresh store dir (0700), 0600 conf and auth files, a fresh nonce marker and a
    fresh lane principal with fresh random credentials. Nothing is printed. The
    server is launched only AFTER the conf passes attestation, so a refusal
    never starts or touches a broker. Credential-free. ``extra_publishers`` and
    ``omit_create_for`` exist for the refusal/induced-failure pins: they inject a
    second full-grant principal or deny ONE contract stream's create grant.
    """
    lane_dir = Path(tempfile.mkdtemp(prefix="openship-19g-lane-"))
    lane_dir.chmod(0o700)
    store_dir = lane_dir / "store"
    store_dir.mkdir(mode=0o700)
    conf_dir = lane_dir / "conf"
    conf_dir.mkdir(mode=0o700)
    config_file = conf_dir / "nats.conf"
    auth_file = lane_dir / "auth.json"
    nonce = secrets.token_hex(8)
    lane_principal = _lane_principal_name()
    hex_id = uuid.uuid4().hex
    port = _lane_host_port()
    auth = {role: {"user": role, "password": secrets.token_hex(16)} for role in _LANE_SERVICE_ROLES}
    auth["lane"] = {"user": lane_principal, "password": secrets.token_hex(16)}
    for index, usurper in enumerate(extra_publishers):
        name = f"usurper{index}"
        auth[name] = {"user": name, "password": secrets.token_hex(16)}
    blocks = _lane_user_blocks_with_extra_publishers(
        auth,
        hex_id,
        _lane_create_grants(hex_id, installation_id=installation_id, omit_create_for=omit_create_for),
        tuple(f"usurper{i}" for i in range(len(extra_publishers))),
    )
    config = (
        f"{_LANE_NONCE_MARKER}{nonce}\n"
        "listen: 0.0.0.0:4222\n"
        "jetstream {\n"
        f'  store_dir: "{_LANE_STORE_MOUNT}"\n'
        "  max_mem_store: 67108864\n"
        "  max_file_store: 2147483648\n"
        "  sync_interval: 100ms\n"
        "}\n"
        "authorization {\n"
        "  users: [\n"
        f"{blocks}  ]\n"
        "}\n"
    )
    config_file.write_text(config, encoding="utf-8")
    config_file.chmod(0o600)
    auth_file.write_text(json.dumps(auth), encoding="utf-8")
    auth_file.chmod(0o600)
    return {
        "url": f"nats://127.0.0.1:{port}",
        "auth_file": auth_file,
        "conf_file": config_file,
        "store_dir": store_dir,
        "lane_dir": lane_dir,
        "container": None,
        "port": port,
        "nonce": nonce,
        "lane_principal": lane_principal,
        "hex_id": hex_id,
        "auth": auth,
        "launched": False,
    }


def _launch_lane_broker(handle: dict) -> dict:
    """Start ONLY this generated lane server, from the attested conf."""
    port = handle["port"]
    container = f"{_LANE_CONTAINER_PREFIX}{secrets.token_hex(6)}"
    launched = subprocess.run(
        [
            "podman",
            "run",
            "--detach",
            "--rm",
            "--name",
            container,
            "--publish",
            f"127.0.0.1:{port}:{_LANE_LISTEN_PORT}",
            "--volume",
            f"{handle['conf_file']}:{_LANE_CONF_MOUNT}:ro",
            "--volume",
            f"{handle['store_dir']}:{_LANE_STORE_MOUNT}",
            _LANE_SERVER_IMAGE,
            "-c",
            _LANE_CONF_MOUNT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if launched.returncode != 0:
        raise BrokerServerNotIsolated(
            f"lane broker launch failed (container {container!r}): this context cannot "
            "bind the lane-exclusive boundary to a server it started"
        )
    handle["container"] = container
    handle["port"] = port
    handle["url"] = f"nats://127.0.0.1:{port}"
    handle["launched"] = True
    return handle


def _teardown_lane_broker(handle: dict) -> None:
    """Remove ONLY this context's container and store; a dev broker stays."""
    if handle.get("container") is not None:
        subprocess.run(
            ["podman", "stop", "--time", "5", handle["container"]],
            check=False,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["podman", "rm", handle["container"]],
            check=False,
            capture_output=True,
            text=True,
        )
    shutil.rmtree(handle["lane_dir"], ignore_errors=True)


def _credential_free_error_label(exc: BaseException) -> str:
    """Credential-free summary of a broker error (class + authz class only).

    NATS surfaces an authz-denied publish as an error whose text carries the
    offending SUBJECT (a name, never a credential); this reduces it to the
    exception class plus the authorization class so nothing else is reported.
    """
    text = str(exc).lower()
    authz = "permissions violation" if "permissions violation" in text else "no-authorization-message"
    return f"{type(exc).__name__}/{authz}"


async def _lane_refusal_callback(target: list[str]):
    """Error callback that records credential-free refusal classes (M2)."""

    async def _note(exc: BaseException) -> None:
        target.append(_credential_free_error_label(exc))

    return _note


async def _lane_client(url: str, entry: dict, error_cb=None):
    client = await nats.connect(
        url,
        user=entry["user"],
        password=entry["password"],  # rayloc:ignore
        name="openship-planning-v2-broker-scope",
        connect_timeout=2,
        error_cb=error_cb,
    )
    return client


async def _wait_for_lane_server(url: str, entry: dict) -> None:
    """Readiness probe (credential-free): retry until the server answers."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            client = await _lane_client(url, entry)
        except (
            nats.errors.ProtocolError,
            nats.errors.NoServersError,
            nats.errors.ConnectionDrainingError,
            OSError,
        ):
            await asyncio.sleep(0.2)
            continue
        await client.close()
        return
    raise BrokerServerNotIsolated(
        f"lane broker at {url!r} never answered: this context cannot bind its "
        "boundary to a server it started"
    )


async def _owned_cleanup(
    js, created: list[tuple[str, ...]], *, label: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Run owned cleanup ONCE, best effort, consumers before their streams.

    Deletes ONLY recorded owned entries. Before deleting a stream it re-reads
    the account: a stream with ANY consumer under it that this context did not
    record is a CASCADE REFUSAL - the delete is never attempted and the name is
    reported credential-free. Returns ``(removed, refused_or_failed)``: the
    second tuple is a possible-leak report, never a claim that nothing is
    stranded.
    """
    removed: list[str] = []
    reported: list[str] = []
    owned_consumers = {(item[0], item[1]) for item in created if len(item) == 3}
    owned_streams = {item[0] for item in created if len(item) == 1}
    for stream, name, _owner in sorted(
        (item[0], item[1], str(item[2])) for item in created if len(item) == 3
    ):
        try:
            await js.delete_consumer(stream, name)
            removed.append(f"{stream}/{name}")
        except (NatsJSError, NatsError):
            reported.append(f"{stream}/{name}")
    for stream in sorted(owned_streams):
        try:
            residents = await _account_consumers(js, (stream,))
        except (NatsJSError, NatsError):
            reported.append(f"{stream}?")
            continue
        unowned = [pair for pair in residents if pair not in owned_consumers]
        if unowned:
            # CASCADE REFUSAL: the delete would remove consumers this context
            # does not own, so it is never attempted and it is REPORTED.
            reported.append(
                f"{stream}<unrecorded:{sorted(pair[1] for pair in unowned)!r}>"
            )
            continue
        try:
            await js.delete_stream(stream)
            removed.append(stream)
        except (NatsJSError, NatsError):
            reported.append(stream)
    return (tuple(removed), tuple(reported))


class BrokerScope:
    """One lane broker scope plus the credential-free cleanup report."""

    def __init__(
        self,
        client,
        js,
        installation_id,
        created: list[tuple[str, ...]],
        *,
        auth_file: Path | None = None,
        lane_handle: dict | None = None,
        refusals: list[str] | None = None,
    ):
        self.client = client
        self.js = js
        self.installation_id = installation_id
        self.created = created
        self.auth_file = auth_file
        self.lane_handle = lane_handle
        self.refusals = list(refusals) if refusals is not None else []
        self.cleanup_report: tuple[tuple[str, ...], tuple[str, ...]] = ()
        self.cleanup_done = False

    def repr(self) -> str:  # noqa: DEF001 - instance formatter
        created = sorted(
            ("/".join(item) if len(item) > 1 else item[0]) for item in self.created
        )
        return f"<BrokerScope installation={self.installation_id.hex} created={created}>"

    async def close(self):
        """Owned cleanup EXACTLY once; later calls are a no-op (M4)."""
        if self.cleanup_done:
            return
        self.cleanup_done = True
        self.cleanup_report = await _owned_cleanup(self.js, self.created, label="scope")
        if self.lane_handle is not None:
            _teardown_lane_broker(self.lane_handle)
        try:
            await self.client.close()
        except NatsError:
            pass


async def _cleanup_after_mutated_apply(
    js, installation_id, apply_started: datetime, label: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Best-effort teardown after a failure that FOLLOWED a mutating apply.

    Credential exclusivity is what makes this sound: only this context holds the
    attested single publish principal's credentials, so a contract resource that
    exists on this server and whose ``created`` stamp falls inside this context's
    apply window came from THIS context - the stamp is the teardown-window
    SELECTOR, never an identity guess. Enumerates the account, deletes in-window
    resources (consumers before their streams, with the cascade refusal) and
    REPORTS what it could not remove; resources outside the window are never
    touched. Credential-free: names and counts only.
    """
    now = datetime.now(UTC)
    in_window_streams: list[str] = []
    in_window_consumers: set[tuple[str, str]] = set()
    residents: dict[str, list[tuple[str, ...]]] = {}
    for name in await _account_streams(js):
        try:
            info = await js.stream_info(name)
        except (NotFoundError, NatsJSError, NatsError):
            continue
        consumers = []
        for consumer in await js.consumers_info(name):
            consumers.append(
                (
                    str(name),
                    str(consumer.name),
                    consumer.created,
                )
            )
        residents[str(name)] = consumers
        if _create_time_proof(info.created, apply_started, now):
            in_window_streams.append(str(name))
        for stream, consumer_name, created in consumers:
            if _create_time_proof(created, apply_started, now):
                in_window_consumers.add((stream, consumer_name))

    removed: list[str] = []
    reported: list[str] = []
    for stream, name in sorted(in_window_consumers):
        try:
            await js.delete_consumer(stream, name)
            removed.append(f"{stream}/{name}")
        except (NatsJSError, NatsError):
            reported.append(f"{stream}/{name}")
    for stream in sorted(in_window_streams):
        unowned = [
            consumer
            for consumer in residents.get(stream, [])
            if (consumer[0], consumer[1]) not in in_window_consumers
        ]
        if unowned:
            # CASCADE REFUSAL: the delete would remove consumers this context
            # did not create, so it is never attempted and it is REPORTED.
            reported.append(
                f"{stream}<unrecorded:{sorted(consumer[1] for consumer in unowned)!r}>"
            )
            continue
        try:
            await js.delete_stream(stream)
            removed.append(stream)
        except (NatsJSError, NatsError):
            reported.append(stream)
    return (tuple(removed), tuple(reported))


async def _record_owned_create(
    js, kind: str, config, *, stream: str | None = None, window_start: datetime
) -> tuple[bool, tuple[str, ...] | None, str | None]:
    """CREATE-ONLY ownership helper shared by the fixture and the tests (M3).

    Records ONLY when: the immediately-preceding ``stream_info``/``consumer_info``
    re-read raised ``NotFoundError`` (the target was absent, so the door's create
    is a real create and not an upsert), the ``add_*`` call succeeded, and the
    broker's own ``created`` stamp is inside this context's window. An upsert on
    a pre-existing resource records NOTHING and says so credential-free.
    Returns ``(ok, entry, reason)``.
    """
    name = config.name
    try:
        if kind == "stream":
            await js.stream_info(name)
        else:
            await js.consumer_info(stream, name)
    except NotFoundError:
        pass
    else:
        return (
            False,
            None,
            "pre-existing: a create door here is an upsert and claims no ownership",
        )
    if kind == "stream":
        info = await js.add_stream(config=config)
    else:
        info = await js.add_consumer(stream, config=config)
    if not _create_time_proof(info.created, window_start, datetime.now(UTC)):
        return (False, None, "created stamp outside this context's window")
    entry = (name,) if kind == "stream" else (stream, name, "lane")
    return (True, entry, None)


@asynccontextmanager
async def open_broker_scope(
    *,
    installation_id,
    expected_nonce: str | None = None,
    server_url: str | None = None,
    auth_file: Path | None = None,
    conf_file: Path | None = None,
    extra_publishers: tuple[str, ...] = (),
    omit_create_for: str | None = None,
):
    """Open one lane broker scope: provision, attest, preflight, then the contract.

    Every check - auth file, server URL, NONCE ATTESTATION, lane-exclusive
    boundary - runs BEFORE any connect and before any topology mutation. With no
    explicit ``server_url``/``auth_file``/``conf_file`` this context generates its
    OWN lane conf (fresh nonce, fresh single publish principal) and starts the
    server only AFTER that conf is attested, so the boundary is bound to the
    server it connects to.
    """
    handle = None
    if server_url is None and auth_file is None and conf_file is None:
        handle = _generate_lane_broker(
            installation_id=installation_id,
            extra_publishers=extra_publishers,
            omit_create_for=omit_create_for,
        )
        server_url, auth_file, conf_file = (
            handle["url"] or "",
            handle["auth_file"],
            handle["conf_file"],
        )
        expected_nonce = handle["nonce"]

    path = Path(auth_file)
    if not path.is_file():
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerAuthFileUnusable(
            f"lane auth file {path.name!r} is missing (paths only, never values)"
        )
    mode = path.stat().st_mode & 0o777
    if mode != 0o600:
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerAuthFileUnusable(
            f"lane auth file {path.name!r} must carry mode 0600 (found {mode:o})"
        )
    auth = json.loads(path.read_text(encoding="utf-8"))
    for role in (*_LANE_SERVICE_ROLES, "lane"):
        entry = auth.get(role)
        if not isinstance(entry, dict) or not {"user", "password"} <= set(entry):
            if handle is not None:
                _teardown_lane_broker(handle)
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
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerServerNotIsolated(
            "the lane broker URL must be a bare local nats://127.0.0.1:<port> endpoint"
        )
    host, _, port = rest.partition(":")
    if host != "127.0.0.1" or not port.isdigit():
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerServerNotIsolated(
            "the lane broker must be served on 127.0.0.1 with a numeric port"
        )

    # NONCE ATTESTATION + LANE-EXCLUSIVE BOUNDARY on the conf THIS context
    # generated - the file is not merely read: the container was started from it,
    # so the boundary is bound to the connected server. Credential-free:
    # principal names, counts and the nonce MARKER, never the token value.
    attested_conf = Path(conf_file)
    if not attested_conf.is_file():
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerServerNotIsolated(
            f"lane server config {attested_conf.name!r} is missing: the lane boundary "
            "cannot be attested, refused before connecting"
        )
    conf_text = attested_conf.read_text(encoding="utf-8")
    nonce = _lane_nonce(conf_text)
    if expected_nonce is None or nonce is None or nonce != expected_nonce:
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerServerNotIsolated(
            "the lane conf is not attested as this context's: the nonce marker is "
            "absent or does not match the expected per-run nonce - a conf this "
            "context did not generate cannot bind the boundary to the connected "
            "server (credential-free: marker presence only)"
        )
    lane_principal, holders = _lane_publish_boundary(
        conf_text, _contract_topic_subjects(installation_id)
    )
    if len(holders) != 1:
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerAccountNotIsolated(
            f"the lane boundary is not established: {len(holders)} principals "
            f"{sorted(holders)!r} can PUBLISH the contract create/update topics - the "
            "lane conf must grant those topics to exactly one principal whose "
            "credentials this context holds (credential-free: principal names only)"
        )
    lane = auth["lane"]
    if lane["user"] != lane_principal:
        if handle is not None:
            _teardown_lane_broker(handle)
        raise BrokerAccountNotIsolated(
            f"the single contract-publish principal {lane_principal!r} is not the lane "
            "principal in the auth file: the scope must connect as the one principal "
            "the attested conf grants the contract topics to"
        )
    refusals: list[str] = []
    if handle is not None:
        # the conf passed attestation, so THIS context may start its server
        _launch_lane_broker(handle)
        server_url = handle["url"]
    await _wait_for_lane_server(server_url, lane)
    client = await _lane_client(server_url, lane, error_cb=await _lane_refusal_callback(refusals))
    js = client.jetstream(timeout=5)
    apply_started = None
    scope = None
    created: list[tuple[str, ...]] = []
    try:
        contract_streams = _lane_stream_names(installation_id)
        contract_consumers = _lane_consumer_names(installation_id)

        # ACCOUNT isolation preflight - READ-ONLY enumeration, before anything
        # mutates: every existing resource must belong to this installation's
        # contract (fixed names with foreign subjects are NOT enough).
        existing_streams = await _account_streams(js)
        foreign_streams = [name for name in existing_streams if name not in contract_streams]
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
        if existing_streams or existing_consumers:
            # G1 EMPTY-before-apply: ownership of what the apply lands is only
            # decidable on an account that was EMPTY first, so a pre-existing
            # resource - EVEN under a contract name - is not this context's to
            # create or clean up. A name match is never sufficient.
            raise BrokerAccountNotIsolated(
                "the account is not empty before the contract apply: found "
                f"streams {sorted(existing_streams)!r}, consumers "
                f"{sorted(map(str, existing_consumers))!r}; created-resource "
                "ownership is decidable only on an empty lane account "
                "(EMPTY-before-apply + the create-only rule), never by name"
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
        claimed_streams = {
            item.name for item in applied.streams if item.status == "ready"
        }
        claimed_consumers = {
            (item.stream, item.name)
            for item in applied.consumers
            if item.status == "ready"
        }
        created: list[tuple[str, ...]] = []
        unowned: list[str] = []
        for name in contract_streams:
            try:
                info = await js.stream_info(name)
            except NotFoundError:
                if name in claimed_streams:
                    # The report claimed this READY but the account lacks it:
                    # never a silent continue - the claim and the account
                    # disagree, so the scope cannot be handed out.
                    raise BrokerAccountNotIsolated(
                        f"the applied report claimed {name!r} ready but the account "
                        f"is missing {name}: a claimed-ready create cannot be "
                        "silently ignored (credential-free: names only)"
                    ) from None
                continue  # a failed create BEFORE any ready claim: owns nothing
            if (
                _create_time_proof(info.created, apply_started, datetime.now(UTC))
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
                _create_time_proof(consumer.created, apply_started, datetime.now(UTC))
                and backlog_free
            ):
                created.append((stream, name, "lane"))
            else:
                unowned.append(f"{stream}/{name}")
        if unowned:
            # A concurrent creator supplied these: the create-only rule failed,
            # so ownership is UNVERIFIED - refuse, leave them IN PLACE, and
            # record no cleanup for them.
            raise BrokerAccountNotIsolated(
                "concurrent creators supplied "
                f"{sorted(unowned)!r} during the apply: the create-only rule "
                "failed (the resource was not absent before its create or is "
                "already populated); left in place, NOT recorded - this "
                "context owns no cleanup for resources it did not create"
            )
        scope = BrokerScope(
            client,
            js,
            installation_id,
            created,
            auth_file=path,
            lane_handle=handle,
            refusals=refusals,
        )
        try:
            yield scope
        finally:
            await scope.close()
    except BaseException:
        # A failure AFTER the apply mutated the account tears down on a best-effort
        # basis: only resources whose ``created`` stamp falls inside THIS context's
        # apply window (credential exclusivity: only this context holds the attested
        # principal's credentials, so an in-window create is this context's),
        # consumers first with the cascade refusal, and REPORTS anything it could
        # not remove - it never claims nothing is stranded. A refused preflight
        # mutated NOTHING: it deletes nothing and leaves any foreign account exactly
        # as found. cleanup_done guards the ONE pass (M4): a body exception raised
        # after scope.close() already ran never re-triggers this teardown.
        if apply_started is not None and not (scope is not None and scope.cleanup_done):
            try:
                report = await _cleanup_after_mutated_apply(
                    js, installation_id, apply_started, "apply"
                )
            except (NatsJSError, NatsError):
                report = ((), ())
            if scope is not None:
                scope.cleanup_report = report
            elif handle is not None:
                handle["leak_report"] = report
        if handle is not None:
            _teardown_lane_broker(handle)
        try:
            await client.close()
        except NatsError:
            pass
        raise


#: Public step the selection module uses to provision a lane broker BEFORE
#: opening a scope on it (a test must seed the account first). The server is
#: launched here, but attestation still happens inside ``open_broker_scope``
#: BEFORE the connect, so a bad conf never reaches a server. Credential-free.
launch_lane_broker = _launch_lane_broker
teardown_lane_broker = _teardown_lane_broker


def lane_role_credentials(handle: dict, role: str) -> dict:
    """Role map for a test's OWN setup/reading connection (credential-free).

    ``lane`` is the single contract-publish principal the conf attests; every
    other role keeps service verbs only, so a non-publish role is how the
    boundary pins attempt a create that the SERVER must refuse.
    """
    return handle["auth"][role]


async def owned_create_stream(js, config, *, window_start: datetime):
    """Create-only record for a STREAM at a test's own call site (M3)."""
    ok, entry, _reason = await _record_owned_create(
        js, "stream", config, window_start=window_start
    )
    return (entry if ok else None, _reason)


async def owned_create_consumer(js, stream: str, config, *, window_start: datetime):
    """Create-only record for a CONSUMER at a test's own call site (M3)."""
    ok, entry, _reason = await _record_owned_create(
        js, "consumer", config, stream=stream, window_start=window_start
    )
    return (entry if ok else None, _reason)
