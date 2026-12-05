"""Task 19G authenticated JetStream broker scope for the planning-v2 lanes.

TEST scaffolding only: it exposes no production entry point. Contract:

* CONSTRUCTION-BOUND SERVER: ``provision_lane_broker()`` is the ONLY lane-issuer
  in this fixture. It GENERATES a fresh jetstream store, a fresh ``nats.conf``
  whose first line carries a per-run NONCE (``# openship-lane-nonce=<token>``)
  and a per-context unique publish principal ``lane_<random hex>`` with fresh
  random credentials ONLY this context holds (0600 auth file; admin and every
  other principal keep INFO/SUBSCRIBE service verbs and NO publish grant on any
  contract create/update topic), ATTESTS that conf, then starts the container
  from exactly that file and returns an OPAQUE handle carrying that provenance.
  ``open_broker_scope`` takes NO caller-supplied server knobs: it accepts only
  that fixture-issued handle, and any other server description - a bare url/
  paths/nonce, a handle another context issued, a handle this context already
  tore down - is refused as the named selected failure "no server bound to
  this context" BEFORE any connect;
* OWNERSHIP IS AN IMPLICATION CHAIN, not post-apply inference: a contract
  resource is this context's ONLY when (a) this context CONSTRUCTED the server
  (it generated the conf+credentials+store and launched THAT container), AND
  (b) the read-only preflight proved the account EMPTY before the apply, AND
  (c) the attested conf grants the contract create/update API-request subjects
  to EXACTLY ONE publish principal whose credentials only this context holds -
  so no other connection on that server can publish a contract create at all
  (the non-publish refusal is pinned at the selection module as the SERVER's
  credential-free authorization class). The ``created`` stamp is ONLY a
  teardown-window SELECTOR (which RECORDED names to remove when a partial apply
  leaves work behind), never creator identity;
* NONCE attestation happens INSIDE fixed-message helpers (``_lane_assert_conf_attested``
  and the handle's ``nonce_attests``): the nonce token is compared, never printed,
  and NEVER an ``assert`` operand (pytest rewriting renders operands);
* readiness runs THROUGH the maintained contract: ``stream_configs``,
  ``consumer_configs`` and ``ensure_topology`` are used UNCHANGED. An applied
  report that is NOT ready (drift/missing entries) remains an EXPLICIT failure -
  the scope never yields;
* the ONLY resources cleanup may delete are RECORDED owned entries: the scope
  main path records a contract create ONLY behind the construction chain above
  (the test-side create sites additionally use the create-only rule - absence
  pre-read + success + in-window stamp - because the create door is upsert-
  capable; the MAIN path does not share that helper and its rule is the
  construction chain instead - stated where the pin lives);
* ``BrokerScope.close()`` runs cleanup EXACTLY ONCE, deletes owned consumers
  before their streams, and REFUSES (credential-free report, delete never
  attempted) any stream delete whose re-read shows an unrecorded consumer
  under it - a stream delete cascades over consumers this context does not own.
  The POST-APPLY failure cleanup (``_cleanup_after_mutated_apply``) is RECORDED-
  CREATE-ONLY for BOTH streams AND consumers: only the context's own create-
  attempt set (contract stream names AND contract ``(stream, consumer)`` pairs,
  each proven by its in-window stamp and the still-unpopulated state) may be
  deleted; an in-window consumer whose name this context never attempted stays
  IN PLACE and is REPORTED ``<stream>/<name>:unowned-left-in-place``, and every
  per-name READ failure is REPORTED ``cleanup-read-failed:<name>`` - never a
  silent empty report, never a claim that nothing is stranded;
* the lane HANDLE and the scope's ``repr`` render names, counts and the url
  only - the auth map, the nonce and the paths are private fields, and NO handle
  method hands a credential map back: connect sites (``_lane_client`` inside the
  fixture and ``open_role_client`` for tests) CONSUME the credentials internally
  and return the client (Q3), so a failing assertion renders none. A provisioned
  handle additionally claims ONE scope at a time (``claim_scope``/``release_scope``):
  a second scope while one is active is refused ``BrokerHandleAlreadyInScope``
  BEFORE any connect. The proven credential-free render surfaces are exactly the
  NAMED ones - names-only ``__repr__``/``__str__`` plus the nested synthetic-
  marker render of the HANDLE. Config text, connect-site credential consumption,
  the child lane env and auth-parse/exception paths stay OPEN surfaces for 19H
  verification, and nothing here logs a credential.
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


class BrokerHandleAlreadyInScope(RuntimeError):
    """One handle binds ONE scope at a time (Q3 single-use claim).

    A provisioned handle is claimed IN-SCOPE by the FIRST ``open_broker_scope``
    and released only when that scope closes; a second scope opened WHILE the
    first is active on the same handle would let two contexts share one lane
    server, so their recorded creates could not be told apart - refused BEFORE
    any connect or mutation, credential-free.
    """


class LaneBrokerHandle:
    """OPAQUE handle for one lane broker issued by this fixture (P1/P3).

    pytest renders fixture values verbatim into failure reports, so the auth map,
    the nonce and the paths are NEVER stored in renderable dict fields: they live
    in private attributes reachable only through methods, and :meth:`__repr__`
    renders url + principal NAME + hex only (all credential-free). The handle
    carries this context's PROVENANCE: the ``_provisioned`` flag is set ONLY by
    ``provision_lane_broker()`` - the call that GENERATED this conf+credentials+
    store, ATTESTED the conf, and launched THAT container - so the lane-exclusive
    boundary is bound BY CONSTRUCTION to the server this context started. A bare
    url/paths/nonce description, a handle another context issued, or a handle
    whose generation never ran the provision path can never open a scope: the
    scope refuses it as "no server bound to this context" BEFORE any connect.
    """

    def __init__(
        self,
        *,
        installation_id: uuid.UUID,
        auth: dict[str, dict[str, str]],
        nonce: str,
        lane_principal: str,
        hex_id: str,
        lane_dir: Path,
        store_dir: Path,
        conf_path: Path,
        auth_path: Path,
        port: int,
    ) -> None:
        self._installation_id = installation_id
        self._auth = auth
        self._nonce = nonce
        self._lane_principal = lane_principal
        self._hex_id = hex_id
        self._lane_dir = lane_dir
        self._store_dir = store_dir
        self._conf_path = conf_path
        self._auth_path = auth_path
        self._port = port
        self._container: str | None = None
        self._launched = False
        self._provisioned = False
        self._torn_down = False
        self._scope_claimed = False
        self._leak_report: tuple[tuple[str, ...], ...] = ()

    def __repr__(self) -> str:
        return (
            f"<LaneBrokerHandle url=nats://127.0.0.1:{self._port} "
            f"principal={self._lane_principal} hex={self._hex_id}>"
        )

    __str__ = __repr__

    def url(self) -> str:
        """The bare local endpoint this handle's container maps to (credential-free)."""
        return f"nats://127.0.0.1:{self._port}"

    def port(self) -> int:
        return self._port

    def installation_id(self) -> uuid.UUID:
        return self._installation_id

    def principal_name(self) -> str:
        """The single publish principal NAME this context generated (a name, not a secret)."""
        return self._lane_principal

    def hex_id(self) -> str:
        return self._hex_id

    def conf_path(self) -> Path:
        return self._conf_path

    def auth_path(self) -> Path:
        return self._auth_path

    def store_dir(self) -> Path:
        return self._store_dir

    def lane_dir(self) -> Path:
        return self._lane_dir

    def container_name(self) -> str | None:
        return self._container

    def conf_text(self) -> str:
        return self._conf_path.read_text(encoding="utf-8")

    def launched(self) -> bool:
        return self._launched

    def provisioned(self) -> bool:
        return self._provisioned

    def torn_down(self) -> bool:
        return self._torn_down

    def nonce_attests(self, conf_text: str) -> bool:
        """True when ``conf_text`` carries THIS handle's own nonce marker.

        Credential-free proof: a bool - the token is compared inside this method,
        never an ``assert`` operand and never printed, so pytest rewriting can
        render neither side of the comparison.
        """
        return _lane_nonce(conf_text) == self._nonce

    async def open_role_client(self, role: str, *, name: str, error_cb=None, **connect_kw):
        """Connect as ``role`` consuming the credentials INSIDE (Q3).

        The auth map never leaves this method: the caller receives the CLIENT,
        not a credential map, so no credential-bearing local exists in any test
        and a failing assertion can render none. Credential-free outside: the
        role NAME and the connected client. ``connect_kw`` carries credential-
        free client options (inbox prefix, reconnect policy).
        """
        entry = self._auth[role]
        return await nats.connect(
            f"nats://127.0.0.1:{self._port}",
            user=entry["user"],
            password=entry["password"],  # rayloc:ignore
            name=name,
            connect_timeout=2,
            error_cb=error_cb,
            **connect_kw,
        )

    def claim_scope(self) -> None:
        """Bind this handle to ONE active scope (Q3 single-use claim).

        The FIRST ``open_broker_scope`` on a provisioned handle transitions it
        IN-SCOPE; while the claim is held a second scope on the SAME handle is
        refused as :exc:`BrokerHandleAlreadyInScope` BEFORE any connect or
        mutation - two contexts must never share one lane server, because their
        recorded creates could not be told apart. ``release_scope()`` clears the
        claim when the bound scope closes. Credential-free: a flag.
        """
        if self._scope_claimed:
            raise BrokerHandleAlreadyInScope(
                "no second scope on this context's lane handle: one fixture-"
                "provisioned lane serves ONE context at a time, so a second "
                "open_broker_scope cannot share it (credential-free)"
            )
        self._scope_claimed = True

    def release_scope(self) -> None:
        """Release the single-use claim when the bound scope closes."""
        self._scope_claimed = False

    def leak_report(self) -> tuple[tuple[str, ...], ...]:
        """Cleanup/leak report this context could not attach to a scope.

        Credential-free: names, the ``cleanup-read-failed`` marker, the
        ``unowned-left-in-place`` marker and the ``teardown-failed`` marker.
        """
        return self._leak_report

    def set_leak_report(self, report: tuple[tuple[str, ...], ...]) -> None:
        self._leak_report = report

    def teardown(self) -> None:
        """Remove ONLY this context's container + store, EXACTLY ONCE.

        The ``_torn_down`` guard is SHARED across every caller: a second call is
        a NO-OP. An ATTEMPTED removal is not a PROOF of removal (Q4): if the podman
        stop/rm command exits nonzero the container may still be standing, so the
        leak is REPORTED credential-free (``teardown-failed:<container>`` lands in
        this handle's leak report) - never silently ignored, never claimed gone.
        """
        if self._torn_down:
            return
        self._torn_down = True
        if self._container is not None:
            failures: list[str] = []
            for verb in (
                ["podman", "stop", "--time", "5", self._container],
                ["podman", "rm", self._container],
            ):
                outcome = subprocess.run(
                    verb,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if outcome.returncode != 0:
                    failures.append(f"teardown-failed:{self._container}")
            if failures:
                self._leak_report = ((), tuple(dict.fromkeys(failures)))
        shutil.rmtree(self._lane_dir, ignore_errors=True)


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
) -> LaneBrokerHandle:
    """Issue an UNLAUNCHED, UNPROVISIONED opaque handle: conf+auth+store only.

    Fresh store dir (0700), 0600 conf and auth files, a fresh nonce marker and a
    fresh lane principal with fresh random credentials. Nothing is printed. The
    handle is NOT provisioned here, so it can never open a scope (P1): only
    :func:`provision_lane_broker` attests the conf and launches the server to
    issue a scope-eligible handle. Credential-free. ``extra_publishers`` and
    ``omit_create_for`` exist for the refusal/induced-failure pins: they inject a
    second full-grant principal or deny ONE contract stream's create grant.

    Q4 generation-stage seam: EVERY artifact this call creates (lane dir, store,
    conf dir, conf/auth files) is wrapped in try/finally, so a failure that
    happens MID-generation tears down exactly what was already created - a
    refusal never leaves generated state behind.
    """
    lane_dir: Path | None = None
    try:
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
        return LaneBrokerHandle(
            installation_id=installation_id,
            auth=auth,
            nonce=nonce,
            lane_principal=lane_principal,
            hex_id=hex_id,
            lane_dir=lane_dir,
            store_dir=store_dir,
            conf_path=config_file,
            auth_path=auth_file,
            port=port,
        )
    except BaseException:
        if lane_dir is not None:
            shutil.rmtree(lane_dir, ignore_errors=True)
        raise


def _launch_lane_broker(handle: LaneBrokerHandle) -> None:
    """Start ONLY this generated lane server, from the attested conf."""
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
            f"127.0.0.1:{handle.port()}:{_LANE_LISTEN_PORT}",
            "--volume",
            f"{handle.conf_path()}:{_LANE_CONF_MOUNT}:ro",
            "--volume",
            f"{handle.store_dir()}:{_LANE_STORE_MOUNT}",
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
    handle._container = container
    handle._launched = True


def _lane_assert_conf_attested(handle: LaneBrokerHandle, installation_id) -> str:
    """FIXED credential-free attestation of the conf on the handle's own path.

    Every comparison here (nonce presence/match, boundary shape, principal
    identity) raises a FIXED credential-free MESSAGE: the nonce token, a password
    and a conf body are NEVER an operand, an exception-message operand or a log
    value on this path, so pytest rewriting cannot render them either. Reads the
    conf from the handle's OWN path again, so a conf file swapped in after
    provisioning cannot bind either. Credential-free: principal names and counts
    only. Returns the attested conf text for boundary bookkeeping.
    """
    conf_file = handle.conf_path()
    if not conf_file.is_file():
        raise BrokerServerNotIsolated(
            f"lane server config {conf_file.name!r} is missing: the lane boundary "
            "cannot be attested, refused before connecting"
        )
    conf_text = conf_file.read_text(encoding="utf-8")
    if not handle.nonce_attests(conf_text):
        raise BrokerServerNotIsolated(
            "nonce attestation mismatch: the conf on this handle's own path does not "
            "carry the per-run nonce this context generated - a conf this context did "
            "not generate cannot bind the boundary to the connected server "
            "(credential-free: marker presence only, the token never appears)"
        )
    lane_principal, holders = _lane_publish_boundary(
        conf_text, _contract_topic_subjects(installation_id)
    )
    if len(holders) != 1:
        raise BrokerAccountNotIsolated(
            f"the lane boundary is not established: {len(holders)} principals "
            f"{sorted(holders)!r} can PUBLISH the contract create/update topics - the "
            "lane conf must grant those topics to exactly one principal whose "
            "credentials this context holds (credential-free: principal names only)"
        )
    if handle.principal_name() != lane_principal:
        raise BrokerAccountNotIsolated(
            f"the single contract-publish principal {lane_principal!r} is not the lane "
            "principal this context generated: the scope must connect as the one "
            "principal the attested conf grants the contract topics to"
        )
    return conf_text


async def _wait_for_lane_server(handle: LaneBrokerHandle) -> None:
    """Readiness probe (credential-free): retry until THIS server answers."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            client = await _lane_client(handle, "lane")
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
        f"lane broker at {handle.url()!r} never answered: this context cannot bind "
        "its boundary to a server it started"
    )


async def provision_lane_broker(
    *,
    installation_id,
    extra_publishers: tuple[str, ...] = (),
    omit_create_for: str | None = None,
) -> LaneBrokerHandle:
    """THE ONLY lane issuer: GENERATE -> attest -> launch -> readiness -> handle.

    The chain is the construction basis for the lane-exclusive boundary: this
    call writes the conf+auth+store (nonce + fresh single publish principal),
    ATTESTS the conf BEFORE anything starts, then launches the container from
    exactly that file and waits for readiness. EVERY failure between issue and
    return - attestation, a launch failure, a readiness raise - tears down
    exactly what this context already generated (container, store, conf/auth
    dirs), so a refusal never leaves generated state behind (pin
    ``test_launch_failure_tears_down_generated_state``). The returned handle is
    the ONLY thing ``open_broker_scope`` accepts. Credential-free.
    """
    handle = None
    try:
        handle = _generate_lane_broker(
            installation_id=installation_id,
            extra_publishers=extra_publishers,
            omit_create_for=omit_create_for,
        )
        _lane_assert_conf_attested(handle, installation_id)
        _launch_lane_broker(handle)
        await _wait_for_lane_server(handle)
    except BaseException:
        if handle is not None:
            handle.teardown()
        raise
    handle._provisioned = True
    return handle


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


async def _lane_client(handle: LaneBrokerHandle, role: str, error_cb=None):
    """INTERNAL connect site: the credentials are consumed INSIDE (Q3).

    The auth map is read from the handle's private fields HERE - no caller,
    test or local ever receives a credential map, so none can be rendered by a
    failing assertion. Credential-free outside: the role NAME and the client.
    """
    entry = handle._auth[role]
    return await nats.connect(
        handle.url(),
        user=entry["user"],
        password=entry["password"],  # rayloc:ignore
        name="openship-planning-v2-broker-scope",
        connect_timeout=2,
        error_cb=error_cb,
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
            # READ failure honesty: the stream is NEVER assumed clean and never
            # deleted on a guess - report the fixed credential-free marker PLUS
            # the name at risk, so the leak report can never be silent.
            reported.append(f"cleanup-read-failed:{stream}")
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
    """One lane broker scope plus the credential-free cleanup report.

    ``__repr__`` (the REAL dunder, not a ``repr`` lookalike) renders names and
    counts only: the lane handle it carries is itself opaque, and the auth map,
    the nonce and the paths are reachable only via handle methods.
    """

    def __init__(
        self,
        client,
        js,
        installation_id,
        created: list[tuple[str, ...]],
        *,
        lane_handle: LaneBrokerHandle | None = None,
        refusals: list[str] | None = None,
    ):
        self.client = client
        self.js = js
        self.installation_id = installation_id
        self.created = created
        self.lane_handle = lane_handle
        self.refusals = list(refusals) if refusals is not None else []
        self.cleanup_report: tuple[tuple[str, ...], tuple[str, ...]] = ()
        self.cleanup_done = False

    def __repr__(self) -> str:
        created = sorted(
            ("/".join(item) if len(item) > 1 else item[0]) for item in self.created
        )
        return f"<BrokerScope installation={self.installation_id.hex} created={created}>"

    __str__ = __repr__

    async def close(self):
        """Owned cleanup EXACTLY once; later calls are a no-op (M4 + P1.4).

        Cleanup deletes ONLY the recorded owned entries and reports what it
        could not. It does NOT tear down the lane container: a refusal hands
        the SAME server back to its caller, which may still inspect the account
        it is proving things about, so the caller's finally owns teardown and
        the handle's ``torn_down`` guard makes any repeat a NO-OP - each podman
        verb still happens EXACTLY ONCE.
        """
        if self.cleanup_done:
            return
        self.cleanup_done = True
        self.cleanup_report = await _owned_cleanup(self.js, self.created, label="scope")
        if self.lane_handle is not None:
            self.lane_handle.release_scope()  # Q3: the one scope released
        try:
            await self.client.close()
        except NatsError:
            pass


async def _cleanup_after_mutated_apply(
    js,
    installation_id,
    apply_started: datetime,
    label: str,
    recorded: tuple,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Best-effort teardown after a failure that FOLLOWED a mutating apply (Q1).

    RECORDED-CREATE-ONLY for BOTH streams AND consumers: the ownership set is
    what THIS context RECORDED as its own create (``recorded`` - the create
    proofs its ownership re-reads already gathered). A CONTRACT-named in-window
    stream IN that set is deleted; one NOT in it - supplied by any non-recorded
    path - is NEVER touched: it stays IN PLACE and is REPORTED credential-free
    (``<name>:unowned-left-in-place``). A consumer under a contract stream is
    deletable ONLY when its ``(stream, name)`` pair is recorded here; an in-window
    consumer this context never recorded SURVIVES and is REPORTED
    (``<stream>/<name>:unowned-left-in-place``), and the stream above it has its
    delete REFUSED by the cascade rule (``cascade-refused:<stream>`` - both the
    refusal and every unowned resident are REPORTED, never silently swept, Q1).
    A consumer recorded here but NOT under a stream is never attempted.
    Every per-name READ failure is REPORTED credential-free
    (``cleanup-read-failed:<name>``, Q4) - never a bare ``continue``; only a
    genuine ``NotFoundError`` (absent, a fact) is skipped. Credential-free: names
    and markers only.

    STAGE BASES: the STREAM stage of the failure cleanup is the apply's
    ATTEMPT set - exactly the CONTRACT name set (the maintained apply attempted
    those names; contract names are never foreign, and streams outside the
    contract are not even enumerated). The CONSUMER stage is RECORDED-ONLY: a
    pair this context never recorded is never deleted (Q1's decisive rule), with
    ONE labeled seam - when NO consumer proof was gathered at all (the apply
    itself raised mid-window), the conservative basis is the contract pair set
    the apply attempted. Either way an OFF-contract resource is NEVER touched
    and always REPORTED. Credential-free: names and markers only.
    """
    now = datetime.now(UTC)
    contract_streams = set(_lane_stream_names(installation_id))
    contract_consumers = set(_lane_consumer_names(installation_id))
    recorded_consumers = {(item[0], item[1]) for item in recorded if len(item) >= 2}
    recorded_streams = {item[0] for item in recorded if len(item) == 1}
    # STREAM stage attempt basis: the maintained apply attempted EXACTLY the
    # contract name set (construction chain: this context CONSTRUCTED the
    # server, the preflight proved the account EMPTY, the conf grants contract
    # create topics to exactly one publish principal, Q3 binds one scope per
    # handle) - and the failure cleanup only runs AFTER that attempt started, so
    # the STREAM basis is the contract name set; contract names are never
    # foreign, so this cannot sweep a non-contract stream (non-contract streams
    # are not even enumerated). Consumers stay RECORDED-ONLY (Q1's decisive
    # rule) except the labeled apply-raise seam below.
    recorded_streams |= contract_streams
    if not any(pair for pair in recorded_consumers):
        # apply-raise seam: no consumer proof was ever gathered, so the
        # conservative basis is the contract pair set the apply attempted.
        recorded_consumers |= contract_consumers
    reported: list[str] = []
    residents: dict[str, list[tuple[str, str]]] = {}
    in_window_streams: list[str] = []
    in_window_consumers: set[tuple[str, str]] = set()
    for name in sorted(contract_streams):
        try:
            info = await js.stream_info(name)
        except NotFoundError:
            continue  # absent: nothing this window could have left
        except (NatsJSError, NatsError):
            reported.append(f"cleanup-read-failed:{name}")
            continue
        listed: list[tuple[str, str]] = []
        try:
            consumers = await js.consumers_info(name)
        except (NatsJSError, NatsError):
            reported.append(f"cleanup-read-failed:{name}")
            continue
        for consumer in consumers:
            listed.append((str(name), str(consumer.name)))
            if _create_time_proof(consumer.created, apply_started, now):
                in_window_consumers.add((str(name), str(consumer.name)))
        residents[str(name)] = listed
        if _create_time_proof(info.created, apply_started, now):
            in_window_streams.append(str(name))

    removed: list[str] = []
    for stream, name in sorted(
        pair
        for pair in in_window_consumers
        if pair in recorded_consumers and pair in contract_consumers
    ):
        try:
            await js.delete_consumer(stream, name)
            removed.append(f"{stream}/{name}")
        except (NotFoundError, NatsJSError, NatsError):
            reported.append(f"{stream}/{name}")
    for stream in sorted(in_window_streams):
        unowned = [pair for pair in residents.get(stream, []) if pair not in recorded_consumers]
        if unowned:
            reported.append(f"cascade-refused:{stream}")
            reported.extend(f"{pair[0]}/{pair[1]}:unowned-left-in-place" for pair in unowned)
            continue
        if stream not in recorded_streams:
            reported.append(f"{stream}:unowned-left-in-place")
            continue
        try:
            await js.delete_stream(stream)
            removed.append(stream)
        except (NotFoundError, NatsJSError, NatsError):
            reported.append(stream)
    return (tuple(removed), tuple(reported))


async def _record_owned_create(
    js, kind: str, config, *, stream: str | None = None, window_start: datetime
) -> tuple[bool, tuple[str, ...] | None, str | None]:
    """CREATE-ONLY ownership record at the TESTS' own create sites (M3).

    The FIXTURE main apply path does NOT call this helper: its ownership rule is
    the construction chain (this context CONSTRUCTED the server, the preflight
    proved the account EMPTY, one exclusive publish principal) - stated above.
    A test seeding its own resources has no construction chain behind the seed,
    so IT records only what its own site proved created: the immediately-
    preceding ``stream_info``/``consumer_info`` re-read raised ``NotFoundError``
    (the target was absent, so the door's create is a real create and not an
    upsert), the ``add_*`` call succeeded, and the broker's own ``created`` stamp
    is inside this context's window. An upsert on a pre-existing resource records
    NOTHING and says so credential-free. Returns ``(ok, entry, reason)``.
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
    lane_handle: LaneBrokerHandle,
):
    """Open one lane scope on THIS context's provisioned lane server (P1).

    There are NO caller-supplied server knobs: the ONLY accepted server
    description is the opaque handle ISSUED BY ``provision_lane_broker()`` in
    this fixture - the call that GENERATED this conf+credentials+store, ATTESTED
    the conf, then launched THAT container. A bare url/auth/conf/nonce
    description, a handle another context issued, one whose generation never
    ran provision, or one this context already tore down is refused as the named
    selected failure "no server bound to this context" BEFORE any connect. The
    handle's provenance makes the lane-exclusive boundary bound BY CONSTRUCTION
    to the connected server; the read-only preflight below then proves the
    account EMPTY before the apply, closing the ownership implication chain
    (construction AND EMPTY-before-apply AND credential exclusivity).
    """
    if (
        not isinstance(lane_handle, LaneBrokerHandle)
        or not lane_handle.provisioned()
        or not lane_handle.launched()
        or lane_handle.torn_down()
        or lane_handle.installation_id() != installation_id
    ):
        raise BrokerServerNotIsolated(
            "no server is bound to this context: open_broker_scope accepts ONLY the "
            "opaque lane handle issued by provision_lane_broker() in this fixture - "
            "an external server description can never bind the lane-exclusive "
            "boundary, and this context owns no cleanup on one"
        )
    handle = lane_handle

    path = handle.auth_path()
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
    for role in (*_LANE_SERVICE_ROLES, "lane"):
        entry = auth.get(role)
        if not isinstance(entry, dict) or not {"user", "password"} <= set(entry):
            raise BrokerAuthFileUnusable(
                f"lane auth file {path.name!r} lacks the {role!r} role map"
            )

    # SERVER isolation: the handle's own generated endpoint, re-checked bare
    # local BEFORE connecting (a tampered handle can't smuggle user:pass/paths).
    server_url = handle.url()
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

    # NONCE ATTESTATION + LANE-EXCLUSIVE BOUNDARY: the conf is re-read from the
    # handle's OWN path here (a conf swapped in after provisioning is caught),
    # and EVERY comparison raises a FIXED credential-free message inside
    # ``_lane_assert_conf_attested`` - no nonce token, password or conf body is
    # ever an operand, a message operand or a log value. Credential-free:
    # principal names and counts only.
    _lane_assert_conf_attested(handle, installation_id)

    refusals: list[str] = []
    handle.claim_scope()  # Q3: this handle now serves EXACTLY this scope
    client = await _lane_client(handle, "lane", error_cb=await _lane_refusal_callback(refusals))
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
        if not applied.ready:
            not_ready = [
                item.name
                for item in applied.streams
                if item.status != "ready"
            ]
            not_ready += [
                f"{item.stream}.{item.name}"
                for item in applied.consumers
                if item.status != "ready"
            ]
            raise BrokerAccountNotIsolated(
                f"the applied report is not ready: entries {not_ready!r} came "
                "back drift or missing from the apply - drift/missing topology "
                "stays an EXPLICIT failure, the scope never yields a half-ready "
                "account (credential-free: names only)"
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
            # OWNERSHIP = the construction chain (this context CONSTRUCTED the
            # server, the preflight proved the account EMPTY before the apply,
            # and only this context's single publish principal can create at all)
            # - the in-window stamp and the EMPTY state below are CONSISTENCY
            # checks plus the teardown-window SELECTOR, never an identity guess:
            # a disagreement stays an EXPLICIT failure below, never a record.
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
            lane_handle=handle,
            refusals=refusals,
        )
        try:
            yield scope
        finally:
            await scope.close()
    except BaseException:
        # A failure AFTER the apply mutated the account runs cleanup on a best-effort
        # basis, RECORDED-CREATE-ONLY (Q1): the ownership set is exactly what this
        # context RECORDED as its own create (``scope.created`` - the create proofs
        # its apply gathered); a contract-named in-window resource NOT in that set
        # - supplied by any non-recorded path - is NEVER deleted: it stays IN PLACE
        # and is REPORTED credential-free (``<name>:unowned-left-in-place``), and
        # the stream above an unrecorded in-window consumer has its delete REFUSED
        # (``cascade-refused:<stream>`` + every unowned resident REPORTED, never
        # silently swept). Consumers first with the cascade refusal; every per-name
        # READ failure is REPORTED credential-free (``cleanup-read-failed:<name>``,
        # Q4) - NEVER a bare continue, NEVER a silent empty report, never a claim
        # that nothing is stranded. A refused preflight mutated NOTHING: it deletes
        # nothing and leaves any foreign account exactly as found. cleanup_done
        # guards the ONE cleanup pass
        # (M4/P1.4): a body exception raised after scope.close() already ran
        # never re-triggers the cleanup pass, and the handle's own torn_down
        # guard makes the container teardown EXACTLY ONCE across every caller
        # (provision failure path, a test's finally, repeated calls). The
        # outer path itself never tears down: a refusal - preflight or post-apply
        # - hands the SAME server back to its caller, which may still inspect
        # the account it is proving things about (the foreign account stays
        # exactly as found); the caller's finally performs the one teardown.
        if apply_started is not None and not (scope is not None and scope.cleanup_done):
            try:
                report = await _cleanup_after_mutated_apply(
                    js,
                    installation_id,
                    apply_started,
                    "apply",
                    tuple(scope.created if scope is not None else created),
                )
            except (NatsJSError, NatsError):
                report = ((), ("cleanup-read-failed", *sorted(set(_lane_stream_names(installation_id)))))
            if scope is not None:
                scope.cleanup_report = report
            else:
                handle.set_leak_report(report)
        handle.release_scope()  # Q3: a refused/failed scope releases the claim
        try:
            await client.close()
        except NatsError:
            pass
        raise


#: Public steps the test modules use: ``provision_lane_broker`` is the ONLY
#: lane issuer (generate -> attest -> launch -> readiness, with a teardown of
#: exactly what generation produced on any failure before it yields), and teardown
#: is GUARDED so the container is torn down EXACTLY ONCE across ``BrokerScope.close()``
#: and a test's own finally (a second call is a NO-OP). A refused scope - preflight
#: or post-apply - never tears down on its own: it hands the same server back to
#: its caller. Credential-free; a dev broker is never touched.
teardown_lane_broker = LaneBrokerHandle.teardown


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
