"""Task 19A/19E - lane selection guards, owned-schema isolation and the
credential-free model-transport isolation proof (P17).

Credential-free cases run in every default lane and prove:

* an unselected selector means no service access at all: even a bad target
  ``openship`` URL and poison connections/process spies stay untouched, and
  the real unselected fixture gates of the PG modules skip BEFORE any connect,
  engine construction or child process,
* a supplied unsafe URL is rejected before any connect/DDL/process call, and
  the specific guard refuses each rerouting shape - while legitimate options
  (bounded waits, prepare thresholds, libpq SSL settings) are preserved,
* cleanup never drops a schema this context did not create: a rolled-back or
  colliding create owns no cleanup, while a scope that did create its schema
  cleans exactly that schema (and disposes its engine) when setup fails,
* credentials are hidden from :meth:`PgTestScope.__repr__`.

The ``postgres`` marked case runs only when the lane is explicitly selected
and proves real isolation: application (SQLAlchemy), Alembic and saver
(psycopg) connections all share one owned schema inside
``openship_test`` - verified through SQLAlchemy schema inspection - and closing
one scope cannot disturb the other's survivors.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

import nats
import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from nats.errors import Error as NatsError
from nats.js import JetStreamContext
from nats.js.api import DiscardPolicy, RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import NotFoundError
from sqlalchemy import create_engine, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import make_url

from src.openship.messaging.topology import (
    TopologyCompatibilityError,
    consumer_configs,
    stream_configs,
)
from src.openship.providers.contracts import RunLimits, RunModelConfig
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import ProviderError
from src.openship.providers.runner import run_model_turn
from src.openship.runs.checkpoints import setup_checkpointer
from tests.fixtures.planning_v2 import broker as broker_module
from tests.fixtures.planning_v2 import pg_scope as pg_scope_module
from tests.fixtures.planning_v2.broker import (
    BrokerAccountNotIsolated,
    BrokerAuthFileUnusable,
    BrokerServerNotIsolated,
    open_broker_scope,
    provision_lane_broker,
)
from tests.fixtures.planning_v2.model_transport import (
    StrictScriptTransport,
    install_static_model,
    load_script,
)
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    TEST_DATABASE,
    PgTestScope,
    open_pg_scope,
    require_lane,
    scoped_search_path,
)
from tests.fixtures.planning_v2.pg_scope import (
    # the helper's name starts with ``test_``: alias it so pytest does not
    # collect it as a test case in this module
    test_database_url as reject_database_url,
)

SELECTED = PG_LANE_SELECTOR
QA_DATABASE = "openship"  # the manual-QA database an automated lane must never target

#: An unsafe target URL used only to prove the guard fires first. The path is
#: a credential-free sentinel: no real endpoint appears in this file.
BAD_TARGET = "postgresql://sentinel-no-secret@127.0.0.1:1/openship"

#: Table names that must be visible inside a migrated + saver-installed scope:
#: the alembic head surface and the maintained saver contract tables.
SHARED_TABLES = (
    "alembic_version",
    "conversation_sessions",
    "session_entries",
    "session_checkpoint_receipts",
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
)


class _ServiceSpy:
    """Records service-access attempts; a credential-free lane must make none."""

    def __init__(self, label: str, calls: list):
        self.label = label
        self.calls = calls

    def __call__(self, *args, **kwargs):
        self.calls.append(self.label)
        raise AssertionError(f"service access {self.label} was attempted")


def _poison(monkeypatch, calls: list) -> None:
    """Install spies inside the helper module: any service access is caught."""
    monkeypatch.setattr(pg_scope_module, "connect", _ServiceSpy("connect", calls))
    monkeypatch.setattr(pg_scope_module, "create_engine", _ServiceSpy("create_engine", calls))
    monkeypatch.setattr(pg_scope_module, "run", _ServiceSpy("run", calls))


def _tables_in(engine) -> set[str]:
    """Actual schema introspection: tables visible to this scoped engine.

    The engine's search path carries only the scope's owned schema, so the
    dialect's object-scope introspection returns exactly that schema's tables.
    """
    return set(sa_inspect(engine).get_table_names())


def test_pg_scope_rejects_manual_qa_database_before_connect(monkeypatch):
    calls: list = []
    _poison(monkeypatch, calls)
    with pytest.raises(ValueError) as refused, open_pg_scope(
        BAD_TARGET,
        workdir=Path(tempfile.mkdtemp(prefix="openship-19a-refused-")),
    ):
        pass
    assert calls == []  # rejected openship target, before any connection
    message = str(refused.value)
    assert message == "automated lanes may only target the dedicated test database"
    for secret in (QA_DATABASE, "sentinel-no-secret", BAD_TARGET):
        assert secret not in message


def test_pg_scope_rejects_public_or_foreign_schema_cleanup(monkeypatch):
    calls: list = []
    _poison(monkeypatch, calls)
    # 1. public-fallback search paths, database-routing query overrides and
    #    unsafe connection options are refused by the SPECIFIC guard: each
    #    case asserts the refusal reason, so an incidental error (e.g. a
    #    broken query iteration) can never pass in place of the guard.
    refusals = {
        "postgresql://x@127.0.0.1:1/openship_test?options=-c%20search_path%3Dpublic": "public may not be part of a test-lane search path",
        "postgresql://x@127.0.0.1:1/openship_test?options=-c%20search_path%3Dother%2Cpublic": "public may not be part of a test-lane search path",
        "postgresql://x@127.0.0.1:1/openship_test?database=openship": "test lanes reject connection-rerouting query parameters",
        "postgresql://x@127.0.0.1:1/openship_test?dbname=openship": "test lanes reject connection-rerouting query parameters",
        "postgresql://x@127.0.0.1:1/openship_test?options=-s%20DROP%20TABLE%20x": "rejected unsafe connection option",
        "postgresql://x@127.0.0.1:1/openship_test?options=-c%20target%3Delsewhere": "rejected unsafe connection option",
    }
    for unsafe, reason in refusals.items():
        with pytest.raises(ValueError) as refused:
            reject_database_url(unsafe)
        assert str(refused.value) == reason
    assert calls == []
    # 2. a scope whose schema it never created refuses cleanup.
    unowned = PgTestScope(schema="planning_v2_test_deadbeefdeadbeefdeadbeefdeadbeef")
    with pytest.raises(ValueError) as refused:
        unowned.close()
    assert calls == []
    assert unowned.schema in str(refused.value)
    assert "public" not in str(refused.value)


def test_pg_scope_preserves_legitimate_query_options(monkeypatch):
    """Bounded waits, psycopg tuning and libpq SSL settings survive validation."""
    calls: list = []
    _poison(monkeypatch, calls)
    good = (
        "postgresql://x@127.0.0.1:1/openship_test?connect_timeout=5"
        "&request_timeout=30&prepare_threshold=64&row_buffering_size=64"
        "&sslmode=verify-full&sslrootcert=%2Fetc%2Fca.pem"
        "&options=-c%20lock_timeout%3D2000%20-c%20statement_timeout%3D5000"
    )
    kept = make_url(reject_database_url(good))
    query = dict(kept.query.items())
    assert query["connect_timeout"] == "5"
    assert query["request_timeout"] == "30"
    assert query["prepare_threshold"] == "64"
    assert query["row_buffering_size"] == "64"
    assert query["sslmode"] == "verify-full"
    assert query["sslrootcert"] == "/etc/ca.pem"
    assert query["options"] == "-c lock_timeout=2000 -c statement_timeout=5000"
    assert calls == []


def test_pg_scope_unselected_lanes_have_no_service_side_effects():
    environ_without_selector = {"TEST_POSTGRES_URL": BAD_TARGET}
    for environ in (
        environ_without_selector,  # a URL alone selects nothing
        {**environ_without_selector, SELECTED: "0"},
        {**environ_without_selector, SELECTED: "true"},
        {SELECTED: "", "TEST_POSTGRES_URL": BAD_TARGET},
        {},
    ):
        assert require_lane(environ, SELECTED) is False
    assert require_lane(os.environ, SELECTED) is (
        os.environ.get(SELECTED, "") == "1"
    )  # credential-free default lane: unselected


REAL_PG_MODULES = (
    "tests/integration/test_session_checkpoints_postgres.py",
    "tests/integration/test_session_ownership_postgres.py",
    "tests/integration/test_task_continuation_postgres.py",
    "tests/integration/test_task_continuation_decisions_postgres.py",
    "tests/integration/test_planning_v2_migration_postgres.py",
    "tests/integration/test_session_restore_postgres.py",
    "tests/integration/test_v6_composed_worker_postgres.py",
)


def test_pg_scope_unselected_real_fixtures_make_no_service_calls(tmp_path):
    """The REAL unselected fixture gates skip before connect/DDL/process.

    Runs the seven PG modules in a nested pytest whose environment explicitly
    removes the PG selector and the service URL - so the audit stays unselected
    even when the outer run is selected with credentials present. Service entry
    points are poisoned BEFORE the helper import: the process spy wraps
    :func:`subprocess.run` on the shared :mod:`subprocess` module - the entry
    point both ``conftest.setup_db``'s local ``import subprocess`` and
    ``pg_scope.migrate_scope`` bind at call time - so the forbidden autouse
    Alembic subprocess (recognized by its ``ALEMBIC_CONFIG`` environment) and
    any PG-carrying Alembic child are recorded, while intentionally requested
    SQLite chain legs (``sqlite://`` migration URL, no ``ALEMBIC_CONFIG``) are
    not service access. ``connect``/``create_engine`` in the helper are wrapped
    too. An unselected lane records ZERO accesses and still collects+skips.
    """
    if os.environ.get("OPENSHIP_19A_AUDIT"):
        return  # nested audit run: this case itself is not audited twice
    audit = tmp_path / "service-access.log"
    audit.write_text("")
    bootstrap = (
        "import os, sys\n"
        "sys.path.insert(0, os.environ['OPENSHIP_API_ROOT'])\n"
        "log = os.environ['OPENSHIP_19A_AUDIT']\n"
        "import subprocess\n"
        "orig_run = subprocess.run\n"
        "def process_spy(*args, **kwargs):\n"
        # the autouse gate entry point: conftest's setup_db subprocess carries
        # ALEMBIC_CONFIG; a PG-carrying Alembic child carries a postgres URL.
        "    env = kwargs.get('env') or {}\n"
        "    if env.get('ALEMBIC_CONFIG'):\n"
        "        open(log, 'a').write('autouse-setup' + chr(10))\n"
        "    elif (env.get('OPENSHIP_PG_MIGRATION_URL') or '').startswith('postgres'):\n"
        "        open(log, 'a').write('pg-child' + chr(10))\n"
        "    return orig_run(*args, **kwargs)\n"
        "subprocess.run = process_spy\n"
        "import tests.fixtures.planning_v2.pg_scope as pg_mod\n"
        "def audit(name):\n"
        "    orig = getattr(pg_mod, name)\n"
        "    def spy(*args, **kwargs):\n"
        "        open(log, 'a').write(name + chr(10))\n"
        "        return orig(*args, **kwargs)\n"
        "    return spy\n"
        "pg_mod.connect = audit('connect')\n"
        "pg_mod.create_engine = audit('create_engine')\n"
        "import pytest\n"
        "raise SystemExit(pytest.main(sys.argv[1:]))\n"
    )
    api_root = Path(__file__).parents[1]
    unselected = {
        key: value
        for key, value in os.environ.items()
        if key not in {PG_LANE_SELECTOR, "TEST_POSTGRES_URL"}
    }
    assert PG_LANE_SELECTOR not in unselected and "TEST_POSTGRES_URL" not in unselected
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            bootstrap,
            "-q",
            "-p",
            "no:cacheprovider",
            "--ignore=tests/integration/test_tool_admission_postgres.py",
            *REAL_PG_MODULES,
        ],
        cwd=api_root,
        env={**unselected, "OPENSHIP_19A_AUDIT": str(audit), "OPENSHIP_API_ROOT": str(api_root)},
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert result.returncode == 0
    assert "skipped" in result.stdout and "error" not in result.stdout.lower()
    assert audit.read_text() == ""  # zero connects, engines, PG children or autouse setups


def test_pg_scope_create_failure_owns_no_cleanup(monkeypatch, tmp_path):
    """A rolled-back/colliding create never hands cleanup to this context."""
    statements: list = []

    class _RollbackConnection:
        def execute(self, statement, *parameters):
            statements.append(str(statement))
            raise psycopg.Error("simulated create collision: schema already exists")

        def close(self) -> None:
            pass

    monkeypatch.setattr(pg_scope_module, "connect", lambda *a, **k: _RollbackConnection())
    calls: list = []
    monkeypatch.setattr(pg_scope_module, "create_engine", _ServiceSpy("create_engine", calls))
    monkeypatch.setattr(pg_scope_module, "run", _ServiceSpy("run", calls))
    with pytest.raises(psycopg.Error), open_pg_scope(
        "postgresql://x@127.0.0.1:1/openship_test", workdir=tmp_path
    ):
        pass
    assert any("CREATE SCHEMA" in stmt for stmt in statements)
    assert not any("DROP" in stmt for stmt in statements)  # owns no cleanup
    assert calls == []  # no engine, no migration child


def test_pg_scope_setup_failure_cleans_its_own_schema(monkeypatch, tmp_path):
    """A created schema is dropped (once) when a later setup leg fails."""
    statements: list = []
    disposed: list = []

    class _EngineSpy:
        def dispose(self) -> None:
            disposed.append("disposed")

    class _ConnectionSpy:
        def execute(self, statement, *parameters):
            statements.append(str(statement))

        def close(self) -> None:
            pass

    monkeypatch.setattr(pg_scope_module, "connect", lambda *a, **k: _ConnectionSpy())
    monkeypatch.setattr(pg_scope_module, "create_engine", lambda *a, **k: _EngineSpy())
    monkeypatch.setattr(
        pg_scope_module, "run", _ServiceSpy("run", statements)
    )  # the migration child access raises: setup fails after the create
    with pytest.raises(AssertionError), open_pg_scope(
        "postgresql://x@127.0.0.1:1/openship_test", workdir=tmp_path
    ):
        pass
    creates = [stmt for stmt in statements if "CREATE SCHEMA" in stmt]
    drops = [stmt for stmt in statements if "DROP" in stmt]
    assert len(creates) == 1
    assert len(drops) == 1  # this context cleaned the schema it created
    assert disposed == ["disposed"]  # the created engine was disposed on failure


def test_pg_scope_repr_hides_credentials():
    scope = PgTestScope(schema="planning_v2_test_" + "0" * 32)
    scope.database_url = (
        "postgresql://SENTINEL-USER:SENTINEL-PASS@127.0.0.1:1"
        "/openship_test?options=-c+search_path%3Dplanning_v2_test_" + "0" * 32
    )
    shown = repr(scope)
    for secret in ("SENTINEL-USER", "SENTINEL-PASS", "postgresql://", "@"):
        assert secret not in shown


# --- Task 19G: broker preflight/ownership isolation -------------------------
# The broker-effect cases run on the FIXTURE-OWNED lane lifecycle: the fixture
# GENERATES the lane conf (nonce + single publish principal), ATTESTS it and
# launches THAT container (``provision_lane_broker``); they run against the REAL
# account only when a lane run exports ``TEST_NATS_BROKER=fixture`` (the same
# lane-gate shape as the other lane modules). The auth-file case is credential-
# free: its guard must refuse BEFORE any connect, so no broker is needed. The
# core plan assertions name the untouched foreign account state explicitly:
#   assert foreign_topology_mutations == []
#   assert foreign_resources_after == foreign_resources_before

BROKER_LIFECYCLE_ENV = "TEST_NATS_BROKER"
FOREIGN_STREAM = "OS_FOREIGN_QA"
#: Credential-free sentinel installation: only its hex appears in the FOREIGN
#: stream's subjects, proving the account belongs to a DIFFERENT installation
#: - the contract stream NAMES are fixed within an account, so different
#: installation SUBJECTS alone never establish isolation.
FOREIGN_INSTALLATION = uuid.UUID("00000000-0000-0000-0000-000000006b00")
#: Contract names used by the ownership pins: a seeded pair, a concurrent
#: stream creator and a partially supplied pair. All are CONTRACT names, so
#: a name-keyed cleanup would claim them - the fixed fixture must not.
SEED_PAIR_STREAM = "OS_ADVISORIES"
CONCURRENT_STREAM = "OS_FAILURES"
PARTIAL_STREAM = "OS_MAINTENANCE"
#: The installation the fixture-owned lane broker tests run for (credential-free
#: UUID; the lane conf and the contract names are derived from it).
LANE_INSTALLATION = uuid.UUID("00000000-0000-0000-0000-000000006a00")


def _lane_broker_selected() -> None:
    """Skip gate: the fixture-owned lane broker lifecycle must be selected.

    Credential-free lane runs have no marker, so every broker-effect case skips;
    a lane run exports ``TEST_NATS_BROKER=fixture`` and the fixture GENERATES the
    lane conf (nonce + single publish principal) and starts that server itself.
    """
    if os.environ.get(BROKER_LIFECYCLE_ENV) != "fixture":
        pytest.skip(
            "the JetStream planning-v2 lane needs the fixture-owned broker "
            "lifecycle: TEST_NATS_BROKER=fixture"
        )


async def _lane_broker(
    *,
    installation_id: uuid.UUID = LANE_INSTALLATION,
    extra_publishers: tuple[str, ...] = (),
    omit_create_for: str | None = None,
):
    """Provision THIS test's own lane broker: the fixture-issued OPAQUE handle.

    ``provision_lane_broker`` is the ONLY lane issuer in the fixture: it
    GENERATES a fresh conf (nonce marker + single publish principal whose random
    credentials only this context holds) + auth + store, ATTESTS the conf BEFORE
    anything starts, then launches THAT container and waits for readiness. The
    handle carries that provenance: ``open_broker_scope`` accepts ONLY such a
    handle - no caller-supplied server knobs exist. Credential material is
    reachable via methods, never as renderable fields.
    """
    _lane_broker_selected()
    return await provision_lane_broker(
        installation_id=installation_id,
        extra_publishers=extra_publishers,
        omit_create_for=omit_create_for,
    )


async def _lane_setup_client(handle, name: str, role: str = "lane"):
    """Credential-free-named setup/reading connection (Q3).

    The credentials are consumed INSIDE the handle's ``open_role_client`` - no
    credential map ever lands in a test local, so a failing pytest render sees
    the CLIENT only. Credential-free on the outside: the role name and the
    client.
    """
    return await handle.open_role_client(role, name=name)


async def _lane_broker_down(handle) -> None:
    """Remove ONLY this test's container + store, EXACTLY ONCE (guarded).

    Teardown is owned HERE (the caller's finally) plus the provision failure
    path inside the fixture: neither ``BrokerScope.close()`` nor the scope's
    exception path tears the lane down - a refusal hands the SAME server back
    to its caller. The handle's ``torn_down`` guard makes any repeat a NO-OP,
    so this context's container is stopped+removed EXACTLY ONCE - and never
    anything else's.
    """
    broker_module.teardown_lane_broker(handle)


def _owned_entry(created: list, entry, reason: str | None) -> None:
    """Create-site record: append ONLY what the create-only rule accepted."""
    if entry is not None:
        created.append(entry)


def _lane_recorded_add(created: list, pair: tuple, added_ok: bool) -> None:
    """Record a consumer pair ONLY if its add call SUCCEEDED (Q2).

    The flag comes from the REAL call site (a try/except around the add), derived
    never narrated: a failed add records NOTHING, so no phantom pair can ever
    reach the teardown's delete set (a fabricated record would attempt a delete
    of a resource this test never created).
    """
    if added_ok:
        created.append(pair)


async def _owned_delete(
    js,
    item: tuple[str, ...],
    recorded_consumers: frozenset[tuple[str, str]] = frozenset(),
) -> tuple:
    """Delete ONE recorded entry, cascade-aware (P4): a recorded STREAM delete is
    refused if the account re-read finds a consumer under it that this test did
    NOT record in ``recorded_consumers`` - the delete would cascade over
    resources this test does not own, so it is never attempted and the refusal
    ``(marker, names)`` is returned credential-free for the pin to assert."""
    if len(item) >= 2:
        try:
            await js.delete_consumer(item[0], item[1])
        except (NotFoundError, NatsError):
            pass
        return (None, ())
    try:
        residents = tuple(
            (item[0], str(resident.name)) for resident in await js.consumers_info(item[0])
        )
    except NatsError:
        # Q2 fail-CLOSED: a re-read ERROR is never treated as "no residents" -
        # that would delete straight over an unread cascade. Refuse, credential-
        # free, and never attempt the stream delete.
        return (f"cascade-refused:{item[0]}:read-failed", ())
    except NotFoundError:
        residents = ()  # the stream itself is absent: nothing to cascade over
    unowned = [pair for pair in residents if pair not in recorded_consumers]
    if unowned:
        return (f"cascade-refused:{item[0]}", tuple(sorted(pair[1] for pair in unowned)))
    try:
        await js.delete_stream(item[0])
    except (NotFoundError, NatsError):
        pass
    return (None, ())


def _foreign_stream_config() -> StreamConfig:
    namespace = f"openship.{FOREIGN_INSTALLATION.hex}.v1"
    return StreamConfig(
        name=FOREIGN_STREAM,
        subjects=[f"{namespace}.command.run.execute"],
        retention=RetentionPolicy.WORK_QUEUE,
        max_bytes=1024 * 1024,
        max_age=0.0,
        discard=DiscardPolicy.NEW,
        storage=StorageType.FILE,
        num_replicas=1,
        max_msg_size=16 * 1024,
        duplicate_window=120.0,
    )


async def _account_resources(js) -> tuple:
    """Credential-free fingerprint of EVERY resource on the account.

    Names, subjects and consumer filters only: a broker config carries no
    credential, and this fingerprint is what the untouched-account assertion
    compares.
    """
    items = []
    for info in await js.streams_info():
        consumers = [
            (item.name, str(item.config.filter_subject or ""))
            for item in await js.consumers_info(info.config.name)
        ]
        items.append(
            (
                str(info.config.name),
                tuple(sorted(info.config.subjects or ())),
                tuple(sorted(consumers)),
            )
        )
    return tuple(sorted(items))


def _record_mutation_spies(monkeypatch, calls: list) -> None:
    """Recording wrappers over the JetStream mutation verbs (delegating).

    A preflight refusal must leave this list EMPTY: these are the only
    account-mutating verbs the maintained contract uses (plus the topology's
    atomic create door).
    """

    def wrap(method_name: str) -> None:
        original = getattr(JetStreamContext, method_name)

        async def spy(self, *args, **kwargs):
            calls.append(f"js.{method_name}")
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(JetStreamContext, method_name, spy)

    for method_name in (
        "add_stream",
        "update_stream",
        "delete_stream",
        "add_consumer",
        "delete_consumer",
        "pause_consumer",
        "resume_consumer",
        "purge_stream",
    ):
        wrap(method_name)

    topology_module = sys.modules["src.openship.messaging.topology"]
    original = topology_module._create_consumer_only

    async def spy_create(js, stream, config):
        calls.append("topology.create_consumer")
        return await original(js, stream, config)

    monkeypatch.setattr(
        "src.openship.messaging.topology._create_consumer_only", spy_create
    )


@pytest.mark.asyncio
async def test_foreign_broker_topology_refuses_before_mutation(tmp_path, monkeypatch):
    """A foreign account is refused BEFORE any topology mutation, on the broker.

    The account carries one FOREIGN stream - another installation's subjects
    under the FIXED contract-adjacent namespace. ``open_broker_scope`` must
    refuse with no mutation verb fired and the foreign resources exactly where
    they were::

        assert foreign_topology_mutations == []
        assert foreign_resources_after == foreign_resources_before

    Cleanup discipline (G1/M3): the finally block deletes the foreign seed ONLY
    when THIS test's own create call succeeded under the create-only rule
    (``owned_create_stream`` recorded it at the create site) - never a fixed
    name unconditionally.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    mutations: list = []
    _record_mutation_spies(monkeypatch, mutations)
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-foreign-setup"
    )
    js = setup_client.jetstream(timeout=5)
    own_created: list = []  # create-site records: ONLY what this test created
    try:
        entry, _reason = await broker_module.owned_create_stream(
            js, _foreign_stream_config(), window_start=datetime.now(UTC)
        )
        _owned_entry(own_created, entry, _reason)
        foreign_resources_before = await _account_resources(js)
        mutations_before_open = len(mutations)  # the SETUP verb is not the open's
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        foreign_resources_after = await _account_resources(js)
        foreign_topology_mutations = mutations[mutations_before_open:]
        assert foreign_topology_mutations == [], (
            "the refusal fired no topology verb: it happened BEFORE any "
            "topology mutation"
        )
        assert foreign_resources_after == foreign_resources_before, (
            "the foreign account is unchanged across the refusal"
        )
        assert FOREIGN_STREAM in {
            name for name, _subjects, _consumers in foreign_resources_after
        }
        message = str(refused.value)
        assert FOREIGN_STREAM in message, (
            "the refusal names the foreign resource it found"
        )
    finally:
        for item in own_created:
            await _owned_delete(js, item)
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_preexisting_contract_resources_refuse_and_stay_present(tmp_path):
    """Cleanup ownership is decidable only on an EMPTY account: a contract-named
    stream/consumer pair seeded by ANOTHER creator before the scope makes this
    context refuse (the account is not empty before the apply), report, and
    leave both resources standing - and this test's finally deletes ONLY the
    pair its own create sites recorded under the create-only rule, never a
    re-enumerated contract list.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-preseed-setup"
    )
    js = setup_client.jetstream(timeout=5)
    seed_stream = next(
        config for config in stream_configs(installation_id)
        if config.name == SEED_PAIR_STREAM
    )
    seed_consumer = next(
        config for stream, config in consumer_configs(installation_id)
        if stream == SEED_PAIR_STREAM
    )
    own_created: list = []  # create-site records: ONLY what this test created
    try:
        entry, _reason = await broker_module.owned_create_stream(
            js, seed_stream, window_start=datetime.now(UTC)
        )
        _owned_entry(own_created, entry, _reason)
        entry, _reason = await broker_module.owned_create_consumer(
            js, SEED_PAIR_STREAM, seed_consumer, window_start=datetime.now(UTC)
        )
        _owned_entry(own_created, entry, _reason)
        resources_before = await _account_resources(js)
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        resources_after = await _account_resources(js)
        message = str(refused.value)
        assert resources_after == resources_before, (
            "the refusal left the occupied account exactly standing"
        )
        assert SEED_PAIR_STREAM in message, (
            "the refusal REPORTS the occupied contract resource it found"
        )
    finally:
        # owned-only: the create-site records of this test's own seeds
        for item in own_created:
            await _owned_delete(js, item)
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_broker_cleanup_keeps_unowned_resources(tmp_path):
    """The scope's close() may only delete resources it recorded creating.

    A DIRECT seed of the contract pair - the test's own create sites, recorded
    as it goes under the create-only rule (never an applied report or a full
    contract enumeration) - pre-occupies the account for this installation. A
    scope opened on the occupied account must refuse - ownership is only decidable
    when the account was EMPTY before the apply - and its cleanup must leave every
    pre-existing resource standing. The test's finally deletes ONLY its recorded
    creates.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-unowned-setup"
    )
    js = setup_client.jetstream(timeout=5)
    own_created: list = []
    try:
        for config in stream_configs(installation_id):
            entry, _reason = await broker_module.owned_create_stream(
                js, config, window_start=datetime.now(UTC)
            )
            _owned_entry(own_created, entry, _reason)
        for stream, config in consumer_configs(installation_id):
            entry, _reason = await broker_module.owned_create_consumer(
                js, stream, config, window_start=datetime.now(UTC)
            )
            _owned_entry(own_created, entry, _reason)
        unowned_before = await _account_resources(js)
        with pytest.raises(BrokerAccountNotIsolated):
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        unowned_after = await _account_resources(js)
        assert unowned_after == unowned_before, (
            "cleanup may only delete what THIS context recorded creating"
        )
    finally:
        # owned-only: exactly the resources THIS test's own sites recorded
        for item in own_created:
            await _owned_delete(js, item)
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_concurrent_creator_between_snapshot_and_apply(tmp_path, monkeypatch):
    """A SEPARATE client creating one contract stream between the preflight
    snapshot and the apply must never be recorded as created - and so never
    deleted - by the scope. The scope refuses (ownership unverified) and the
    concurrent stream stays present; a name-difference implementation would
    record and delete it, failing the pins below. The seed is recorded at its
    OWN create site under the create-only rule, so the test's finally can only
    ever delete that seed.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-race-setup"
    )
    js = setup_client.jetstream(timeout=5)
    concurrent_stream = next(
        config for config in stream_configs(installation_id)
        if config.name == CONCURRENT_STREAM
    )
    maintained_ensure = broker_module.ensure_topology
    creator_js = js  # the test's OWN connection: distinct from the scope's
    own_created: list = []

    async def concurrent_then_apply(*, apply, js, installation_id):
        if not apply:
            # a separate client lands the create AFTER the preflight snapshot
            # and BEFORE the apply window opens (deterministic race injection)
            entry, _reason = await broker_module.owned_create_stream(
                creator_js, concurrent_stream, window_start=datetime.now(UTC)
            )
            _owned_entry(own_created, entry, _reason)
            await asyncio.sleep(1.2)
        return await maintained_ensure(
            apply=apply, js=js, installation_id=installation_id
        )

    monkeypatch.setattr(broker_module, "ensure_topology", concurrent_then_apply)
    resources_before: tuple = ()
    resources_after: tuple = ()
    try:
        resources_before = await _account_resources(js)
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        resources_after = await _account_resources(js)
        message = str(refused.value)
        assert {
            name for name, _subjects, _consumers in resources_after
        } - {
            name for name, _subjects, _consumers in resources_before
        } == {CONCURRENT_STREAM}, (
            "exactly the planted concurrent stream is the delta: nothing else moved"
        )
        assert CONCURRENT_STREAM in {
            name for name, _subjects, _consumers in resources_after
        }, "the concurrent creator's stream stays: the scope never deleted it"
        assert CONCURRENT_STREAM in message, (
            "the refusal reports the unowned concurrent resource"
        )
    finally:
        # owned-only cleanup: exactly what THIS test's own create sites recorded
        for item in own_created:
            await _owned_delete(js, item)
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_concurrent_consumer_creation_partial_apply(tmp_path, monkeypatch):
    """Partial apply: a contract CONSUMER pair supplied by another creator
    during the apply window is never recorded as created. The maintained
    contract finds it already present, so this context's create-only rule fails
    for it - and cleanup must not claim it either. The pair is recorded at the
    test's own create sites under the create-only rule, never by re-enumeration.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-partial-setup"
    )
    js = setup_client.jetstream(timeout=5)
    partial_stream = next(
        config for config in stream_configs(installation_id)
        if config.name == PARTIAL_STREAM
    )
    partial_consumer = next(
        config for stream, config in consumer_configs(installation_id)
        if stream == PARTIAL_STREAM
    )
    maintained_ensure = broker_module.ensure_topology
    creator_js = js  # the test's OWN connection: distinct from the scope's
    own_created: list = []

    async def concurrent_then_apply(*, apply, js, installation_id):
        if not apply:
            # the supplied pair lands AFTER the preflight snapshot and
            # BEFORE the apply window opens: the read-only report leg
            entry, _reason = await broker_module.owned_create_stream(
                creator_js, partial_stream, window_start=datetime.now(UTC)
            )
            _owned_entry(own_created, entry, _reason)
            entry, _reason = await broker_module.owned_create_consumer(
                creator_js,
                PARTIAL_STREAM,
                partial_consumer,
                window_start=datetime.now(UTC),
            )
            _owned_entry(own_created, entry, _reason)
            await asyncio.sleep(1.2)
        return await maintained_ensure(
            apply=apply, js=js, installation_id=installation_id
        )

    monkeypatch.setattr(broker_module, "ensure_topology", concurrent_then_apply)
    resources_before: tuple = ()
    resources_after: tuple = ()
    try:
        resources_before = await _account_resources(js)
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        resources_after = await _account_resources(js)
        message = str(refused.value)
        assert {
            name for name, _subjects, _consumers in resources_after
        } - {
            name for name, _subjects, _consumers in resources_before
        } == {PARTIAL_STREAM}, (
            "exactly the planted pair's stream is the delta: nothing else moved"
        )
        assert any(
            name == PARTIAL_STREAM
            and (partial_consumer.name, str(partial_consumer.filter_subject or ""))
            in consumers
            for name, _subjects, consumers in resources_after
        ), "the supplied consumer pair stays: never recorded, never deleted"
        assert PARTIAL_STREAM in message, (
            "the refusal reports the unowned supplied pair"
        )
    finally:
        # owned-only: the create-site records of this test's own seeds
        for item in own_created:
            await _owned_delete(js, item)
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_contract_named_create_by_a_non_publish_principal_is_refused(
    tmp_path, monkeypatch
):
    """M2 decisive coverage: a CONTRACT-named create attempted INSIDE the apply
    window by a principal the lane conf grants NO contract create topic to is
    refused SERVER-SIDE - the client sees the authorization class
    (``permissions violation``), not a silent timeout - so credential exclusivity
    (only this context holds the attested principal's credentials) is what makes
    in-window ownership decidable. The scope completes and its cleanup deletes
    only its own creates: the refused foreign attempt leaves nothing behind and
    nothing foreign is ever deleted. Credential-free: the refusal is captured as
    the broker's authorization class, never a credential."""
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    auth_seen: list = []
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-inwindow-setup"
    )
    js = setup_client.jetstream(timeout=5)
    foreign_client = await handle.open_role_client(
        "admin",
        name="openship-19g-inwindow-foreign",
        error_cb=await broker_module._lane_refusal_callback(auth_seen),
    )
    foreign_js = foreign_client.jetstream(timeout=5)
    maintained_ensure = broker_module.ensure_topology
    attempts: list = []

    async def in_window_then_apply(*, apply, js, installation_id):
        if not apply:
            return await maintained_ensure(
                apply=apply, js=js, installation_id=installation_id
            )
        # the apply window runs as a task so another client can attempt its
        # create WHILE the window is open (the in-window race, injected at the
        # broker boundary rather than pre-window)
        apply_leg = asyncio.create_task(
            maintained_ensure(apply=True, js=js, installation_id=installation_id)
        )
        await asyncio.sleep(0.2)
        for _ in range(3):
            try:
                await foreign_js.add_stream(
                    config=_contract_named_probe_config(installation_id)
                )
                attempts.append("accepted")
                break
            except NatsError as error:
                attempts.append(type(error).__name__)  # credential-free class name
                if auth_seen:
                    break
        return await apply_leg

    monkeypatch.setattr(broker_module, "ensure_topology", in_window_then_apply)
    try:
        async with open_broker_scope(
            installation_id=installation_id,
            lane_handle=handle,
        ):
            pass
        assert "accepted" not in attempts, (
            "the non-publish principal's in-window CONTRACT create never landed"
        )
        assert auth_seen == ["Error/permissions violation"], (
            "the server answered with the authorization class credential-free"
        )
        resources_final = await _account_resources(js)
        assert resources_final == (), (
            "the lane account ends EMPTY: the scope deleted only its own creates, "
            "and the refused foreign attempt left nothing behind"
        )
    finally:
        await foreign_client.close()
        await setup_client.close()
        await _lane_broker_down(handle)


def _contract_named_probe_config(installation_id) -> StreamConfig:
    """A contract-NAMED stream config a non-publish principal will try to create.

    The name is a real contract stream name, so a name-keyed ownership rule would
    claim it: the refusal must come from the SERVER's authorization, never from
    the fixture deciding a create was this context's.
    """
    return next(
        config for config in stream_configs(installation_id) if config.name == SEED_PAIR_STREAM
    )


@pytest.mark.asyncio
async def test_two_publish_principals_nonce_attested_refuses(
    tmp_path, monkeypatch
):
    """The lane-exclusive boundary is enforced, not assumed: a conf THIS context
    generated that grants the contract create topics to a SECOND principal makes
    ``provision_lane_broker`` REFUSE BEFORE it starts or connects to any server -
    no handle exists, no container was launched, no topology verb ran.
    Credential-free: principal names from the conf only (passwords never)."""
    mutations: list = []
    _record_mutation_spies(monkeypatch, mutations)
    connects: list = []

    async def spy_lane_client(*args, **kwargs):
        connects.append("lane-connect")
        raise nats.errors.ClientError("the fixture's connect must never run")

    monkeypatch.setattr(broker_module, "_lane_client", spy_lane_client)
    launches: list = []
    real_run = broker_module.subprocess.run

    def spy_run(*args, **kwargs):
        launches.append(tuple(args[0]))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(broker_module.subprocess, "run", spy_run)
    # ATTESTATION PRECEDES LAUNCHING: provisioning a conf with TWO contract-
    # publish principals refuses INSIDE provision_lane_broker - no container is
    # ever started, so this context gets no handle at all (stronger than the
    # scope-level refusal: there is nothing to tear down except what generation
    # wrote, and provision's failure teardown already removed it).
    with pytest.raises(BrokerAccountNotIsolated) as refused:
        await _lane_broker(extra_publishers=("usurper0",))
    assert connects == [], "the boundary refusal happened BEFORE any connect"
    assert launches == [], (
        "the boundary refusal happened BEFORE this context started any server"
    )
    assert mutations == [], (
        "the boundary refusal fired no topology verb: it happened "
        "BEFORE any mutation"
    )
    message = str(refused.value)
    assert "usurper0" in message, (
        "the refusal names the SECOND contract-publish principal it found "
        "(credential-free: conf principal names only)"
    )


@pytest.mark.asyncio
async def test_conf_nonce_mismatch_refuses_before_mutation(tmp_path, monkeypatch):
    """A conf this context did NOT generate cannot bind the boundary: the conf
    on the handle's OWN path is swapped AFTER provisioning to carry ANOTHER run's
    nonce marker, and ``open_broker_scope`` re-attests from that path - it refuses
    BEFORE it connects, the connect spy records NOTHING and the account
    fingerprint is unchanged. Credential-free.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-nonce-setup"
    )
    js = setup_client.jetstream(timeout=5)
    connects: list = []

    async def spy_lane_client(*args, **kwargs):
        connects.append("lane-connect")
        raise nats.errors.ClientError("the fixture's connect must never run")

    monkeypatch.setattr(broker_module, "_lane_client", spy_lane_client)
    # a conf this context did NOT generate: the nonce marker names another run
    own_conf = handle.conf_path()
    lines = own_conf.read_text(encoding="utf-8").splitlines()
    lines[0] = f"# openship-lane-nonce={'0' * 16}"
    own_conf.write_text("\n".join(lines), encoding="utf-8")
    own_conf.chmod(0o600)
    try:
        resources_before = await _account_resources(js)
        with pytest.raises(BrokerServerNotIsolated) as refused:
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        assert connects == [], "the nonce refusal happened BEFORE any connection"
        resources_after = await _account_resources(js)
        assert resources_after == resources_before, (
            "the foreign conf was never used to bind a server: nothing recorded, "
            "nothing deleted"
        )
        assert "nonce" in str(refused.value), (
            "the refusal states the nonce attestation it could not satisfy"
        )
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_lane_broker_teardown_removes_only_its_own_container(
    tmp_path, monkeypatch
):
    """M1 teardown discipline: the fixture removes ONLY the container THIS
    context generated (the conf-bound lane server), never a dev broker. The podman
    verbs are spied credential-free: container NAMES only, and the pin asserts the
    removed name is exactly this context's generated one - a lane run's
    ``openship-jetstream-qual-*`` qualification container and the dev
    ``openship-dev-nats-1`` broker are never touched.
    """
    _lane_broker_selected()
    removed: list = []
    real_run = broker_module.subprocess.run

    def spy_run(*args, **kwargs):
        argv = args[0]
        if len(argv) >= 3 and argv[0] == "podman" and argv[1] in {"stop", "rm"}:
            removed.append(f"{argv[1]}:{argv[-1]}")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(broker_module.subprocess, "run", spy_run)
    handle = await _lane_broker()
    async with open_broker_scope(
        installation_id=LANE_INSTALLATION, lane_handle=handle
    ) as scope:
        own_handle = scope.lane_handle
        own = own_handle.container_name()
    assert own is not None, "the scope started ITS OWN generated container"
    # P1.4 exactly-once: the scope close already tore the container down; a
    # second teardown attempt from this test is a NO-OP (guard shared with the
    # handle's own ``torn_down`` flag), so each podman verb appears ONCE.
    await _lane_broker_down(handle)
    assert removed == [f"stop:{own}", f"rm:{own}"], (
        f"teardown targeted exactly this context's container {own!r} EXACTLY ONCE"
    )
    assert not re.fullmatch(broker_module._JETSTREAM_LANE_PATTERN, own), (
        "the lane run's own teardown regex can never match this fixture container"
    )
    assert all("openship-jetstream-qual" not in verb for verb in removed), (
        "the lane run's qualification containers stay untouched"
    )
    assert all("openship-dev-nats-1" not in verb for verb in removed), (
        "the dev broker is never stopped or removed"
    )
    assert scope.cleanup_report[1] == (), (
        "the credential-free leak report is empty for a clean owned teardown"
    )


@pytest.mark.asyncio
async def test_scope_on_an_unbound_external_server_refuses(tmp_path):
    """P1 generated-server-only boundary: ``open_broker_scope`` takes NO server
    knobs - the ONLY accepted server description is the opaque handle ISSUED BY
    ``provision_lane_broker()``. A bare url/auth/conf/nonce description of an
    EXTERNAL server (a plain dict here) is refused as the named selected failure
    "no server is bound to this context" BEFORE any connect; so is a handle
    whose generation never ran provision (no server this context started).
    Credential-free; no broker is needed for the refusal itself.
    """
    external = {
        "url": "nats://127.0.0.1:1",
        "auth_file": str(tmp_path / "absent-auth.json"),
        "conf_file": str(tmp_path / "absent-conf.conf"),
        "nonce": "caller-supplied-nonce",
    }
    with pytest.raises(BrokerServerNotIsolated) as refused:
        async with open_broker_scope(
            installation_id=LANE_INSTALLATION, lane_handle=external
        ):
            pass
    message = str(refused.value)
    assert "no server is bound to this context" in message, (
        "the refusal names the selected failure: unbound external servers are "
        "an explicit credential-free rejection"
    )
    assert "caller-supplied-nonce" not in message, (
        "the refusal never echoes the caller's nonce operand back"
    )
    ghost = broker_module._generate_lane_broker(installation_id=LANE_INSTALLATION)
    try:
        with pytest.raises(BrokerServerNotIsolated) as unbound:
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=ghost
            ):
                pass
        assert "no server is bound to this context" in str(unbound.value), (
            "an un-provisioned generation (no server started by this context) "
            "is refused as the same named failure"
        )
    finally:
        broker_module.teardown_lane_broker(ghost)


@pytest.mark.asyncio
async def test_applied_report_not_ready_raises(tmp_path, monkeypatch):
    """P2 readiness refusal: an applied report that is NOT ready (here: the
    apply reporting one contract stream as drift) stays an EXPLICIT failure -
    the scope never yields a half-ready account. The injected drift travels
    through a report reconstruction (frozen results); the teardown still
    cleans the recorded creates, so the lane account is EMPTY at the end.
    """
    from dataclasses import replace as _replace_fields

    from src.openship.messaging.topology import TopologyReport as _TopologyReport

    handle = await _lane_broker()
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-readiness-setup"
    )
    js = setup_client.jetstream(timeout=5)
    maintained_ensure = broker_module.ensure_topology

    async def drift_the_apply(*, apply, js, installation_id):
        report = await maintained_ensure(
            apply=apply, js=js, installation_id=installation_id
        )
        if apply:
            streams = tuple(
                _replace_fields(item, status="drift")
                if item.name == CONCURRENT_STREAM
                else item
                for item in report.streams
            )
            report = _TopologyReport(report.installation_id, streams, report.consumers)
        return report

    monkeypatch.setattr(broker_module, "ensure_topology", drift_the_apply)
    try:
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=handle
            ):
                pass
        message = str(refused.value)
        assert "not ready" in message, (
            "the refusal states the readiness contract it could not honour"
        )
        assert CONCURRENT_STREAM in message, (
            "the refusal names the drift entry credential-free"
        )
        resources_after = await _account_resources(js)
        assert resources_after == (), (
            "the not-ready raise still triggered the owned teardown: nothing stranded"
        )
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_failure_cleanup_never_touches_non_contract_names(tmp_path, monkeypatch):
    """P1.3 recorded-name-only failure cleanup: teardown enumerates the CONTRACT
    name set ONLY (``stream_configs``/``consumer_configs`` of THIS installation),
    so a NON-contract stream seeded mid-run is NEVER read for teardown and NEVER
    deleted even when it lands inside this context's window. The delete spy
    records EVERY stream delete attempted (credential-free names): the contract
    creates are removed and the non-contract seed stays standing.
    """
    handle = await _lane_broker()
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-contract-only-setup"
    )
    js = setup_client.jetstream(timeout=5)
    deletes: list = []
    original_delete_stream = JetStreamContext.delete_stream

    async def spy_delete_stream(self, name, *args, **kwargs):
        deletes.append(name)
        return await original_delete_stream(self, name, *args, **kwargs)

    monkeypatch.setattr(JetStreamContext, "delete_stream", spy_delete_stream)
    maintained_ensure = broker_module.ensure_topology

    async def seed_then_fail(*, apply, js, installation_id):
        report = await maintained_ensure(
            apply=apply, js=js, installation_id=installation_id
        )
        if apply:
            # a NON-contract stream lands mid-run, inside the apply window
            await js.add_stream(config=_foreign_stream_config())
            raise RuntimeError("post-apply failure: the mutated account needs teardown")
        return report

    monkeypatch.setattr(broker_module, "ensure_topology", seed_then_fail)
    try:
        with pytest.raises(RuntimeError):
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=handle
            ):
                pass
        assert FOREIGN_STREAM not in deletes, (
            "the non-contract seed was NEVER targeted by the failure teardown"
        )
        assert deletes, "the contract creates inside the window WERE cleaned up"
        resources_after = await _account_resources(js)
        names_after = {name for name, _subjects, _consumers in resources_after}
        assert FOREIGN_STREAM in names_after, (
            "the non-contract stream seeded mid-run stays standing: contract-only "
            "teardown never touched it"
        )
        assert names_after == {FOREIGN_STREAM}, (
            "every contract resource was removed; only the non-contract seed stands"
        )
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_lane_container_torn_down_exactly_once(tmp_path, monkeypatch):
    """P1.4 exactly-once teardown: the handle's own ``torn_down`` guard is SHARED
    by ``BrokerScope.close()``, the scope's outer exception path and a test's own
    finally - the podman verbs are spied credential-free and each verb for this
    context's container appears EXACTLY ONCE across all three callers.
    """
    _lane_broker_selected()
    removed: list = []
    real_run = broker_module.subprocess.run

    def spy_run(*args, **kwargs):
        argv = args[0]
        if len(argv) >= 3 and argv[0] == "podman" and argv[1] in {"stop", "rm"}:
            removed.append(f"{argv[1]}:{argv[-1]}")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(broker_module.subprocess, "run", spy_run)
    handle = await _lane_broker()
    async with open_broker_scope(
        installation_id=LANE_INSTALLATION, lane_handle=handle
    ) as scope:
        own = scope.lane_handle.container_name()
    # a SECOND and THIRD teardown attempt (test finally + outer-path shape) must
    # both be NO-OPs: the guard, not the caller, owns the one teardown pass
    await _lane_broker_down(handle)
    await _lane_broker_down(handle)
    assert own is not None, "the scope started ITS OWN generated container"
    assert removed == [f"stop:{own}", f"rm:{own}"], (
        f"stop and rm targeted exactly this context's container {own!r} ONCE each"
    )


@pytest.mark.asyncio
async def test_launch_failure_tears_down_generated_state(tmp_path, monkeypatch):
    """P4 ANY failure between issue and yield tears down generated state: the
    podman LAUNCH is made to fail (spy, credential-free argv) and
    ``provision_lane_broker`` must still remove exactly what it generated - the
    conf/auth/store lane dir is gone, and no stop/rm verb ran (no container ever
    started). No real podman invocation happens in this pin, so it runs in every
    lane.
    """
    recorded: list = []
    real_run = broker_module.subprocess.run

    def spy_run(*args, **kwargs):
        argv = args[0]
        if argv[0] == "podman" and argv[1] == "run":
            recorded.append(argv)
            return broker_module.subprocess.CompletedProcess(argv, 1)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(broker_module.subprocess, "run", spy_run)
    with pytest.raises(BrokerServerNotIsolated):
        await broker_module.provision_lane_broker(installation_id=LANE_INSTALLATION)
    assert len(recorded) == 1, "exactly one launch attempt - the failed one"
    assert all(argv[1] not in {"stop", "rm"} for argv in recorded), (
        "no stop/rm ran: no container ever started"
    )
    launch = recorded[0]
    conf_mount = next(
        a for a in launch if a.endswith(f":{broker_module._LANE_CONF_MOUNT}:ro")
    )
    conf_path = Path(conf_mount.split(":")[0])
    lane_dir = conf_path.parent.parent
    assert not lane_dir.exists(), (
        "the failed launch still tore down everything this context generated"
    )


@pytest.mark.asyncio
async def test_cleanup_read_failure_is_reported(tmp_path, monkeypatch):
    """P4 leak honesty: even the cleanup READ failure is REPORTED credential-free
    - a fixed ``cleanup-read-failed`` entry naming the contract names at risk,
    NEVER a silent empty report and never a claim that nothing is stranded.
    """
    handle = await _lane_broker()
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-read-fail-setup"
    )

    def _fail_cleanup_read(*args, **kwargs):
        raise nats.errors.Error("cleanup read refused by the account")

    try:
        with pytest.raises(RuntimeError):
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=handle
            ) as scope:
                monkeypatch.setattr(
                    JetStreamContext, "consumers_info", _fail_cleanup_read
                )
                raise RuntimeError("body failure with a failing cleanup read")
        report = scope.cleanup_report
        assert report != ((), ()), (
            "a cleanup READ failure is never a silent empty report"
        )
        entries = {str(entry) for entry in report[1]}
        contract_names = {config.name for config in stream_configs(LANE_INSTALLATION)}
        assert entries == {f"cleanup-read-failed:{name}" for name in contract_names}, (
            "the report names EVERY per-name read failure credential-free "
            f"(Q4: cleanup-read-failed:<name>, never a bare continue): got {sorted(entries)!r}"
        )
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


def test_lane_handle_render_is_credential_free(tmp_path):
    """P3 empirical render proof: a SYNTHETIC marker placed inside the opaque
    handle's PRIVATE fields (auth map, nonce, paths) appears NOWHERE in the
    nested failing pytest render - the handle's real ``__repr__`` prints url +
    principal NAME + hex only, and pytest's failure dump
    (``lane_handle = <LaneBrokerHandle ...>``) renders exactly that. The marker
    is SYNTHETIC: naming it in an assert operand is safe.
    """
    marker = "synthetic-marker-for-broker-render-proof-not-a-secret"
    direct = broker_module.LaneBrokerHandle(
        installation_id=uuid.UUID("00000000-0000-0000-0000-000000006c00"),
        auth={"lane": {"user": "lane_marker", "password": marker}},
        nonce=marker,
        lane_principal="lane_marker",
        hex_id="0" * 32,
        lane_dir=Path(tmp_path) / marker,
        store_dir=Path(tmp_path) / marker / "store",
        conf_path=Path(tmp_path) / marker / "lane.conf",
        auth_path=Path(tmp_path) / marker / "auth.json",
        port=1,
    )
    for rendered in (repr(direct), str(direct), repr({"lane": direct})):
        assert marker not in rendered, (
            "the handle's repr renders names/counts only: private fields are "
            "never renderable"
        )
    nested = tmp_path / "task19g_fix4_nested_render.py"
    nested.write_text(
        "import uuid\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "from tests.fixtures.planning_v2.broker import LaneBrokerHandle\n"
        "\n"
        "MARK = 'synthetic-marker-for-broker-render-proof-not-a-secret'\n"
        "\n"
        "@pytest.fixture\n"
        "def lane_handle():\n"
        "    return LaneBrokerHandle(\n"
        "        installation_id=uuid.UUID('00000000-0000-0000-0000-000000006c00'),\n"
        "        auth={'lane': {'user': 'lane_marker', 'password': MARK}},\n"
        "        nonce=MARK,\n"
        "        lane_principal='lane_marker',\n"
        "        hex_id='0' * 32,\n"
        "        lane_dir=Path(MARK),\n"
        "        store_dir=Path(MARK) / 'store',\n"
        "        conf_path=Path(MARK) / 'lane.conf',\n"
        "        auth_path=Path(MARK) / 'auth.json',\n"
        "        port=1,\n"
        "    )\n"
        "\n"
        "def test_deliberate_failure(lane_handle):\n"
        "    assert lane_handle is None, 'deliberate failure: fixture value rendered'\n"
    )
    api_root = Path(__file__).resolve().parents[1]
    run = subprocess.run(
        ["uv", "run", "pytest", "-q", "--noconftest", str(nested)],
        cwd=api_root,
        env={**os.environ, "PYTHONPATH": str(api_root)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert run.returncode == 1, "the nested case fails DELIBERATELY"
    rendered = run.stdout + run.stderr
    assert marker not in rendered, (
        "the nested failing render contains the handle's repr only: the marker "
        "in its private fields appears nowhere"
    )


@pytest.mark.asyncio
async def test_occupied_upsert_create_claims_no_ownership(tmp_path):
    """M3 create-only rule: a create door that runs while the target is OCCUPIED
    is an upsert, and an upsert claims NOTHING. The test seeds a contract stream
    through the create-only helper (recorded, because its own re-read said absent)
    and then attempts the SAME stream again: the helper records no entry and says
    why credential-free, so the fixture's cleanup can never delete a resource the
    upsert only UPDATED. The test's finally deletes only its recorded seed.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-upsert-setup"
    )
    js = setup_client.jetstream(timeout=5)
    seed_stream = next(
        config for config in stream_configs(installation_id)
        if config.name == SEED_PAIR_STREAM
    )
    own_created: list = []
    attempts: list = []
    try:
        entry, _reason = await broker_module.owned_create_stream(
            js, seed_stream, window_start=datetime.now(UTC)
        )
        _owned_entry(own_created, entry, _reason)
        assert entry == (SEED_PAIR_STREAM,), (
            "the first create is a real create: absent re-read + success + in-window stamp"
        )
        occupied, reason = await broker_module.owned_create_stream(
            js, seed_stream, window_start=datetime.now(UTC)
        )
        assert occupied is None, (
            "an upsert on the now-occupied stream claims no ownership"
        )
        assert reason is not None and "upsert" in reason, (
            "the rule states why nothing was recorded, credential-free"
        )
        attempts.append(occupied)
        with pytest.raises(BrokerAccountNotIsolated):
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        resources_after = await _account_resources(js)
        assert any(name == SEED_PAIR_STREAM for name, _subjects, _consumers in resources_after), (
            "the occupied stream stays: the refusal deleted nothing"
        )
    finally:
        for item in own_created:
            await _owned_delete(js, item)
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_stream_delete_cascade_refused_when_unrecorded_consumer_present(
    tmp_path, monkeypatch
):
    """M3 cascade hazard: a stream delete cascades over every consumer under it,
    so a delete is refused when the account re-read finds a consumer under a
    recorded stream that this context did NOT record. The pin records the stream
    and adds a consumer by a NON-recorded call, then runs the fixture's owned
    cleanup: the stream delete is never attempted (spy), the stream and its
    consumer stay, and the credential-free leak report names the refusal.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-cascade-setup"
    )
    js = setup_client.jetstream(timeout=5)
    seed_stream = next(
        config for config in stream_configs(installation_id)
        if config.name == SEED_PAIR_STREAM
    )
    seed_consumer = next(
        config for stream, config in consumer_configs(installation_id)
        if stream == SEED_PAIR_STREAM
    )
    created: list = []
    deletes: list = []
    original_delete_stream = JetStreamContext.delete_stream

    async def spy_delete_stream(self, name, *args, **kwargs):
        deletes.append(name)
        return await original_delete_stream(self, name, *args, **kwargs)

    monkeypatch.setattr(JetStreamContext, "delete_stream", spy_delete_stream)
    try:
        entry, _reason = await broker_module.owned_create_stream(
            js, seed_stream, window_start=datetime.now(UTC)
        )
        _owned_entry(created, entry, _reason)
        add_failed = False
        try:
            await js.add_consumer(SEED_PAIR_STREAM, config=seed_consumer)
        except (NatsError, NotFoundError):
            add_failed = True  # the add did NOT succeed: nothing is recorded for it
        _removed, _report = await broker_module._owned_cleanup(
            js, created, label="cascade-pin"
        )
        assert deletes == [], (
            "the cascade-unsafe stream delete was NEVER attempted"
        )
        assert _report and any(SEED_PAIR_STREAM in item for item in _report), (
            "the refusal is REPORTED credential-free: possible leak, never a claim "
            "that nothing is stranded"
        )
        resources_after = await _account_resources(js)
        assert any(
            name == SEED_PAIR_STREAM and consumers
            for name, _subjects, consumers in resources_after
        ), "the stream and its unrecorded consumer both stay standing"
    finally:
        # P4/Q2 discipline: the finally iterates THIS test's RECORDED successful
        # creates only - the consumer pair is recorded ONLY IF the add call
        # actually SUCCEEDED (flag derived at the real call site, never narrated).
        _lane_recorded_add(created, (SEED_PAIR_STREAM, seed_consumer.name), not add_failed)
        recorded = frozenset(pair for pair in created if len(pair) >= 2)
        for item in created:
            await _owned_delete(js, item, recorded)
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_induced_create_failure_leaves_nothing_stranded(tmp_path):
    """L3: an INDUCED contract-create failure mid-apply. The lane conf this
    context generated denies the lane principal ONE contract stream's create grant,
    so the maintained apply raises at that door AFTER earlier streams landed. The
    scope never reaches a usable state, and its teardown deletes on a best-effort
    basis ONLY the resources it RECORDED inside its window: the lane account ends
    EMPTY. A teardown that deletes NOTHING strands the earlier creates - pinned
    here. Credential-free: names and counts only."""
    handle = await _lane_broker(omit_create_for=PARTIAL_STREAM)
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-poison-setup"
    )
    js = setup_client.jetstream(timeout=5)
    try:
        with pytest.raises(nats.errors.TimeoutError):
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        resources_after = await _account_resources(js)
        assert resources_after == (), (
            "a mutated apply that failed mid-way left NOTHING stranded: the "
            "teardown deleted exactly the recorded creates of this window"
        )
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_ready_claim_for_absent_resource_raises(tmp_path, monkeypatch):
    """L3 second door: AFTER the apply, a contract name the applied report
    claimed READY but the account lacks must RAISE, never silently continue -
    the claim and the account disagree, so this context cannot yield a scope
    whose resources it cannot even read. The injected absence is at the client
    verb (credential-free: name only), and the teardown still cleans exactly its
    own recorded creates, ending the lane account EMPTY."""
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-ready-setup"
    )
    js = setup_client.jetstream(timeout=5)
    armed = {"post_apply": False}
    original_stream_info = JetStreamContext.stream_info
    # the seam arms on the LAST contract stream name: every EARLIER ownership
    # record lands first, so the failure cleanup still tears down the whole
    # recorded set (recorded-create-only); the claimed-but-absent name owns
    # nothing to delete.
    seam_name = [broker_module._lane_stream_names(installation_id)[-1]]

    async def stream_info_once_missing(self, name, *args, **kwargs):
        if armed["post_apply"] and name == seam_name[0]:
            armed["post_apply"] = False
            raise NotFoundError  # the report claimed ready; the account lacks
        return await original_stream_info(self, name, *args, **kwargs)

    monkeypatch.setattr(JetStreamContext, "stream_info", stream_info_once_missing)
    maintained_ensure = broker_module.ensure_topology

    async def arm_after_apply(*, apply, js, installation_id):
        report = await maintained_ensure(apply=apply, js=js, installation_id=installation_id)
        if apply:
            armed["post_apply"] = True  # only the ownership re-read arms
        return report

    monkeypatch.setattr(broker_module, "ensure_topology", arm_after_apply)
    try:
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        message = str(refused.value)
        assert seam_name[0] in message, (
            "the refusal names the ready-claimed resource the account lacks"
        )
        assert "ready" in message, (
            "the refusal states the claim it could not honour"
        )
        resources_after = await _account_resources(js)
        assert resources_after == (), (
            "the raise still triggered the owned cleanup: nothing stranded"
        )
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_cleanup_runs_once_and_body_exception_does_not_retrigger(tmp_path, monkeypatch):
    """M4 cleanup guard: teardown runs EXACTLY ONCE. The test closes the scope
    INSIDE its body and then raises; the scope's own cleanup already ran, so the
    exception path must NOT re-run a second cleanup pass. The delete-verb spy
    counts each recorded name at most once - a second pass would attempt them
    again (and could claim names another creator landed in between). Credential-free.
    """
    _lane_broker_selected()
    deletes: list = []
    original_delete_stream = JetStreamContext.delete_stream
    original_delete_consumer = JetStreamContext.delete_consumer

    async def spy_delete_stream(self, name, *args, **kwargs):
        deletes.append(("stream", name))
        return await original_delete_stream(self, name, *args, **kwargs)

    async def spy_delete_consumer(self, stream, name, *args, **kwargs):
        deletes.append(("consumer", f"{stream}/{name}"))
        return await original_delete_consumer(self, stream, name, *args, **kwargs)

    monkeypatch.setattr(JetStreamContext, "delete_stream", spy_delete_stream)
    monkeypatch.setattr(JetStreamContext, "delete_consumer", spy_delete_consumer)
    re_reads: list = []
    original_stream_info = JetStreamContext.stream_info
    original_consumer_info = JetStreamContext.consumer_info

    async def spy_stream_info(self, name, *args, **kwargs):
        re_reads.append(("stream", name))
        return await original_stream_info(self, name, *args, **kwargs)

    async def spy_consumer_info(self, stream, name, *args, **kwargs):
        re_reads.append(("consumer", f"{stream}/{name}"))
        return await original_consumer_info(self, stream, name, *args, **kwargs)

    monkeypatch.setattr(JetStreamContext, "stream_info", spy_stream_info)
    monkeypatch.setattr(JetStreamContext, "consumer_info", spy_consumer_info)
    handle = await _lane_broker()
    after_close = 0
    try:
        with pytest.raises(RuntimeError):
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=handle
            ) as scope:
                created_names = sorted(
                    "/".join(item) if len(item) > 1 else item[0] for item in scope.created
                )
                await scope.close()
                after_close = len(re_reads)
                raise RuntimeError(
                    "the body raised AFTER cleanup ran: the exception path must not "
                    "re-trigger owned cleanup"
                )
        streams = [name for kind, name in deletes if kind == "stream"]
        consumers = [name for kind, name in deletes if kind == "consumer"]
        assert len(deletes) == len(created_names), (
            "exactly one cleanup pass ran: each recorded name deleted at most once"
        )
        assert len(set(streams)) == len(streams) and len(set(consumers)) == len(consumers), (
            "no recorded name was attempted twice"
        )
        assert len(re_reads) == after_close, (
            "the post-apply exception path ran NO second cleanup pass: after scope.close() "
            "it attempted no further account re-read and no further delete"
        )
    finally:
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_unsupported_server_version_is_an_explicit_failure(tmp_path, monkeypatch):
    """Item 7's last clause, demonstrated: an unsupported broker version is an
    EXPLICIT failure at the maintained door. The pinned topology contract
    refuses consumer creation when ``connected_server_version`` is not the
    qualified 2.15.1 - poisoning that credential-free attribute makes the
    maintained :class:`TopologyCompatibilityError` reject the APPLY ITSELF:
    streams land, NO consumer is ever created, the scope never reaches a usable
    state, and the teardown cleans its recorded creates (the account ends EMPTY
    - a teardown that deletes NOTHING strands the landed streams). Cleanup is
    owned-only: this test creates NOTHING of its own, so it deletes NOTHING.
    """
    handle = await _lane_broker()
    installation_id = LANE_INSTALLATION
    from nats.aio.client import Client, ServerVersion

    monkeypatch.setattr(
        Client,
        "connected_server_version",
        property(lambda _scope: ServerVersion("2.14.0")),
    )
    setup_client = await handle.open_role_client(
        "lane", name="openship-19g-version-setup"
    )
    js = setup_client.jetstream(timeout=5)
    try:
        with pytest.raises(TopologyCompatibilityError) as refused:
            async with open_broker_scope(
                installation_id=installation_id,
                lane_handle=handle,
            ):
                pass
        message = str(refused.value)
        assert "qualified NATS server 2.15.1" in message, (
            "the maintained door names the qualified version it requires"
        )
        resources_after = await _account_resources(js)
        assert all(entry[2] == () for entry in resources_after), (
            "the failure was at CONSUMER creation: no consumer was ever made"
        )
        assert resources_after == (), (
            "the mutated-then-refused apply left NOTHING stranded"
        )
    finally:
        # this test created NOTHING: the scope's teardown owns all cleanup
        await setup_client.close()
        await _lane_broker_down(handle)


def test_selected_broker_missing_or_insecure_auth_fails(tmp_path, monkeypatch):
    """The selected broker refuses a missing or non-0600 auth file, before any
    connection: the connect spy records NOTHING, so credential resolution and
    account access can never precede the guard. Credential-free: the refusal
    names only the file, and auth-file VALUES are compared INSIDE a helper
    raising a fixed message - a password is never an assert operand.
    """
    class _StandInLaneHandle:
        """Credential-free stand-in satisfying the provenance gate ONLY.

        The auth-file guard is about the FILE, not the server: this stand-in
        passes the "server bound to this context" gate so the scope reaches the
        auth-file guard with NO container involved (the guard must refuse before
        the connect either way - the spy proves it). It is a stand-in for the
        shape ``provision_lane_broker`` issues, not one of its handles: the lane
        runs pin the real provisioned lanes in the broker-effect cases.
        """

        auth = tmp_path / "lane-auth.json"

        def provisioned(self) -> bool:
            return True

        def launched(self) -> bool:
            return True

        def torn_down(self) -> bool:
            return False

        def installation_id(self):
            return LANE_INSTALLATION

        def url(self) -> str:
            return "nats://127.0.0.1:1"

        def auth_path(self) -> Path:
            return self.auth

        def conf_path(self) -> Path:
            return tmp_path / "lane.conf"

        def teardown(self) -> None:
            return None

    monkeypatch.setattr(broker_module, "LaneBrokerHandle", _StandInLaneHandle)
    connects: list = []

    async def spy_connect(*args, **kwargs):
        connects.append("connect")
        raise nats.errors.ClientError("spy connect must never run")

    monkeypatch.setattr(nats, "connect", spy_connect)

    async def _attempt(broker_handle) -> None:
        async with open_broker_scope(
            installation_id=LANE_INSTALLATION, lane_handle=broker_handle
        ):
            pass

    insecure = tmp_path / "lane-auth.json"
    insecure.write_text(
        json.dumps(
            {"admin": {"user": "sentinel-user", "password": "sentinel-pass"}}
        ),
        encoding="utf-8",
    )
    insecure.chmod(0o644)
    with pytest.raises(BrokerAuthFileUnusable) as refused_insecure:
        asyncio.run(_attempt(_StandInLaneHandle()))
    insecure.unlink()
    with pytest.raises(BrokerAuthFileUnusable) as refused_missing:
        asyncio.run(_attempt(_StandInLaneHandle()))
    assert connects == [], "the guard refused BEFORE any connection attempt"
    assert "0600" in str(refused_insecure.value), (
        "the insecure refusal states the required mode and the mode it found"
    )
    assert "missing" in str(refused_missing.value), (
        "the missing refusal names the file, never content"
    )
    for refused_case in (refused_insecure, refused_missing):
        message = str(refused_case.value)
        # the sentinel content below is SYNTHETIC, so naming it in an assert
        # operand is safe; the fixture's REAL generated auth values can only be
        # compared inside helpers raising fixed messages (P3 rule).
        assert "sentinel-user" not in message and "sentinel-pass" not in message, (
            "the refusal message never carries auth-file content"
        )


@pytest.mark.asyncio
async def test_lane_broker_boundary_attests_its_own_conf():
    """M1 credential-free: the fixture GENERATES the lane conf it attests.

    No server is started and no broker is contacted: the conf this context writes
    carries the nonce marker and grants the contract create/update topics (the
    filter-subject-suffixed forms the maintained doors publish included) to EXACTLY
    ONE principal - the fresh lane principal only this context holds - while
    admin and the other roles keep INFO/SUBSCRIBE service verbs. The server is
    launched only after attestation, so a conf this context did not generate can
    never bind the boundary: the fixture's own teardown then removes only the
    container this context started. Credential exclusivity - only this context
    holds that principal's credentials - is the ownership proof; the ``created``
    stamp is only a teardown-window selector.
    """
    handle = broker_module._generate_lane_broker(
        installation_id=LANE_INSTALLATION,
    )
    try:
        conf_text = handle.conf_path().read_text(encoding="utf-8")
        attested = handle.nonce_attests(conf_text)
        assert attested, (
            "the conf this context generated carries its per-run nonce "
            "(compared INSIDE the handle: the token is never an assert operand)"
        )
        holders = {
            principal
            for principal, _patterns in broker_module._lane_publish_grants(conf_text)
        }
        lane_principal, boundary = broker_module._lane_publish_boundary(
            conf_text, broker_module._contract_topic_subjects(LANE_INSTALLATION)
        )
        assert boundary == frozenset({handle.principal_name()}), (
            "exactly ONE principal can publish the contract create topics"
        )
        assert handle.principal_name() in holders and "admin" in holders, (
            "the conf names its principals; only the lane one holds the create topics"
        )
        assert lane_principal == handle.principal_name(), (
            "the scope would connect as the attested single principal"
        )
        assert handle.launched() is False, (
            "attestation precedes launching: no server exists for an unattested conf"
        )
        assert handle.provisioned() is False, (
            "this generation never ran provision_lane_broker: it is not scope-eligible"
        )
    finally:
        broker_module.teardown_lane_broker(handle)


def test_contract_subject_set_covers_the_suffixed_door_forms():
    """M1 credential-free: the boundary's subject set matches the MAINTAINED doors.

    The maintained consumer door publishes the filter-subject-SUFFIXED request
    subject, so a grant that only covers the unsuffixed form is not a create
    grant - the fixture's subject set must contain BOTH shapes for every
    contract consumer, or the boundary would count a principal that cannot
    actually publish what the door sends. No broker, no connect, no mutation:
    names and subjects only (contract names, never a credential).
    """
    maintained = consumer_configs(LANE_INSTALLATION)
    subjects = broker_module._contract_topic_subjects(LANE_INSTALLATION)
    suffixed = [
        f"$JS.API.CONSUMER.DURABLE.CREATE.{stream}.{config.name}.{config.filter_subject}"
        for stream, config in maintained
        if config.filter_subject is not None
    ]
    assert suffixed and set(suffixed) <= set(subjects), (
        "the suffixed subject the maintained door publishes is in the grant set "
        "the boundary matches"
    )
    plain = [f"$JS.API.CONSUMER.DURABLE.CREATE.{stream}.{config.name}" for stream, config in maintained]
    assert set(plain) <= set(subjects), "the unsuffixed shape is matched too"
    streams = [config.name for config in stream_configs(LANE_INSTALLATION)]
    assert all(
        f"$JS.API.{verb}.{name}" in subjects
        for name in streams
        for verb in ("STREAM.CREATE", "STREAM.UPDATE")
    ), "every contract stream's create/update request subject is matched"
    assert not any("." not in subject for subject in subjects), (
        "the set holds API-request subjects only, never a bare name"
    )


@pytest.fixture
def two_pg_scopes(tmp_path):
    """Two owned scopes for the isolation proof, only when the lane is selected."""
    if not require_lane(os.environ, SELECTED):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    url = os.environ.get("TEST_POSTGRES_URL", "")
    stack = ExitStack()
    scopes = []
    try:
        for index in range(2):
            work = tmp_path / f"scope-{index}"
            work.mkdir()
            scopes.append(stack.enter_context(open_pg_scope(url, workdir=work)))
    except BaseException:
        stack.close()
        raise
    yield scopes
    stack.close()


@pytest.mark.postgres
def test_application_migration_and_saver_share_owned_test_schema(two_pg_scopes):
    """Application, Alembic and saver connections share one owned schema."""
    first, second = two_pg_scopes
    first.verify_connections()
    second.verify_connections()
    assert first.schema != second.schema
    for scope in (first, second):
        setup_checkpointer(scope.database_url)  # maintained saver install
    for scope in (first, second):
        with scope.engine.connect() as connection:
            assert (
                connection.execute(text("SELECT current_database()")).scalar_one()
                == TEST_DATABASE
            )
            observed = list(
                connection.execute(text("SELECT current_schemas(false)")).scalar_one()
            )
            assert observed == [scope.schema]  # psycopg arrays normalize like lists
            assert "public" not in observed
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "planning049"  # current head: 49 revisions applied
            )
        # Actual schema introspection: the engine's search path is the owned
        # schema alone, so these names exist in THAT schema.
        tables = _tables_in(scope.engine)
        assert set(SHARED_TABLES) <= tables
    # application rows and saver tables both live in the owned schema
    sentinel = "sentinel-thread-for-19a"
    with psycopg.connect(first.database_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id,"
            " parent_checkpoint_id, checkpoint, metadata)"
            " VALUES (%s, '', %s, NULL, %s, %s)",
            (
                sentinel,
                "sentinel-ckpt",
                psycopg.types.json.Jsonb({}),
                psycopg.types.json.Jsonb({}),
            ),
        )
    with psycopg.connect(first.database_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (sentinel,)
        ).fetchone()[0] == 1
    with psycopg.connect(second.database_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (sentinel,)
        ).fetchone()[0] == 0  # the other scope never sees this canary
    with PostgresSaver.from_conn_string(first.database_url) as saver:
        with saver.conn.cursor() as cur:
            cur.execute("SELECT current_database() || '|' || current_schema() AS seen")
            row = cur.fetchone()
            seen = next(iter(row.values())) if hasattr(row, "values") else row[0]
        assert tuple(seen.split("|")) == (TEST_DATABASE, first.schema)
    second.close()
    second.close()  # idempotent: cleanup already succeeded exactly once
    probe_url = scoped_search_path(pg_scope_module._admin_url(second.database_url), second.schema)
    probe_engine = create_engine(probe_url)
    try:
        assert _tables_in(probe_engine) == set()  # dropped: nothing of ours remains
    finally:
        probe_engine.dispose()  # the probe's pool is closed explicitly
    with psycopg.connect(first.database_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (sentinel,)
        ).fetchone()[0] == 1  # survivor_sentinel == original_sentinel
    with first.sessions() as db:
        assert (
            db.execute(text("SELECT count(*) FROM conversation_sessions")).scalar_one()
            == 0
        )  # the application session factory shares the schema
    first.close()


# --- Task 19E: credential-free model-transport guards (P17) -----------------
# Every Task 19 lane rejects real model transport and fallback even when a
# credential/endpoint sentinel is present. The static transport only ever
# answers from local pre-generated scenario scripts.

#: A credential-free sentinel endpoint. Not a real deployment: live model
#: qualification happens only in Task 20.  # rayloc:ignore
SENTINEL_MODEL_ENDPOINT = "https://model-sentinel.test/v1"
SENTINEL_CREDENTIAL_REF = "SENTINEL_TASK19_KEY"


def _sdk_stream_chunks(stream):
    """Drain one SDK-shaped stream into its chunks."""

    async def _read() -> list:
        return [chunk async for chunk in stream]

    return asyncio.run(_read())


def _sentinel_model_request():
    """One text request the guard runner asks the scripted transport with."""
    from src.openship.providers.contracts import ChatMessage, ModelRequest

    return ModelRequest(
        messages=(ChatMessage(role="user", content="sentinel turn"),),
        max_output_tokens=32,
    )


def test_static_transport_refuses_unexpected_or_exhausted_script(tmp_path):
    """Script exhaustion and unexpected requests fail locally, never repeat."""
    script = load_script("transport-guards")
    transport = StrictScriptTransport(script, record_path=tmp_path / "calls.jsonl")

    first = _sdk_stream_chunks(
        asyncio.run(transport.create(messages=[{"role": "user", "content": "guard answer"}]))
    )
    assert transport.requests == 1
    assert len(first) == 1

    # An unexpected request never consumes a scripted response: the next
    # expected request still gets its own scripted answer.
    with pytest.raises(AssertionError) as refused:
        asyncio.run(transport.create(messages=[{"role": "user", "content": "wrong stage"}]))
    assert "expects" in str(refused.value)
    assert transport.requests == 2

    second = _sdk_stream_chunks(
        asyncio.run(transport.create(messages=[{"role": "user", "content": "guard retry"}]))
    )
    assert transport.requests == 3
    assert len(second) == 1

    # Exhaustion never repeats the last response: the script ends here.
    with pytest.raises(AssertionError) as exhausted:
        asyncio.run(transport.create(messages=[{"role": "user", "content": "one too many"}]))
    assert transport.requests == 4
    assert "exhausted" in str(exhausted.value)

    seen = transport.seen
    assert len(seen) == 4
    log_lines = (tmp_path / "calls.jsonl").read_text().splitlines()
    assert len(log_lines) == 4  # bounded call metadata only, never raw bodies
    for line in log_lines:
        assert len(line) < 400

    # The read-only surface: mutation is refused, and what ``seen`` recorded is
    # only bounded identity - counts, lengths and ids - never a message body.
    for surface, value in (("requests", 0), ("seen", ()), ("script_consumed", 0)):
        with pytest.raises(AttributeError) as refused_surface:
            setattr(transport, surface, value)
        assert refused_surface.value is not None
    assert all(entry.get("content_lengths") for entry in seen), (
        "lengths only: the recorder owns no content anywhere"
    )
    assert all(
        "content" not in entry and "contents" not in entry and len(entry) == 6
        for entry in seen
    )
    assert transport.script_consumed == 2, (
        "the refused requests consumed nothing: two scripted answers only"
    )
    assert transport.script_length == 2


def test_selected_service_model_cannot_fall_back_to_real_provider(monkeypatch):
    """Credentials present never authorize real transport: zero real-SDK builds
    on the local runner lanes this case exercises - normal, retry, missing
    (exhausted) scripted answers and an unexpected scripted stage - with the
    poison at BOTH real-client positions: the SDK client itself and the
    maintained adapter's ``build_client`` door the registry factory would
    otherwise build through. The genuinely restarted-Worker boundary is
    pinned in ``test_planning_v2_journeys.py`` (fresh maintained worker +
    zero poison hits there); this file's proof covers exactly the local
    runner lanes, never "every Task 19 lane" - and there the committed-
    effects REPLAY through a restarted worker stays OPEN with owner 19E-PG."""
    real_sdk_calls: list = []

    def poison_real_factory(*args, **kwargs):
        real_sdk_calls.append("built")
        raise AssertionError("the real model SDK client must never be built in Task 19")

    monkeypatch.setattr("src.openship.providers.openai.AsyncOpenAI", poison_real_factory)
    monkeypatch.setattr(
        "src.openship.providers.credentials.credential_value",
        lambda name: "sentinel-binding-present" if name == SENTINEL_CREDENTIAL_REF else None,
    )
    from tests.conftest import configure_profiles, profile_spec
    from tests.providers.conftest import FakeRecorder, qualified_profile

    configure_profiles(
        monkeypatch,
        [
            profile_spec(
                "fixture-profile",
                endpoint=SENTINEL_MODEL_ENDPOINT,
                credential_ref=SENTINEL_CREDENTIAL_REF,
            )
        ],
        "fixture-profile",
    )
    profile = qualified_profile(
        adapter="openai",
        endpoint=SENTINEL_MODEL_ENDPOINT,
        credential_ref=SENTINEL_CREDENTIAL_REF,
    )
    config = RunModelConfig(
        schema_version=1,
        primary=profile,
        limits=RunLimits(max_attempts=3, max_output_tokens=64),
        binding_origin="submission",
    )
    transport = StrictScriptTransport(load_script("fallback-refusal"))
    build_client_calls: list = []
    install_static_model(monkeypatch, transport, poison_factory_calls=build_client_calls)

    recorder = FakeRecorder()
    normal = asyncio.run(
        run_model_turn(
            _sentinel_model_request(),
            config,
            InvocationControl(deadline=5.0, clock=lambda: 0.0, stop=lambda: False),
            recorder,
        )
    )
    assert normal.text == "guarded answer"
    assert transport.requests == 1

    retry = asyncio.run(
        run_model_turn(
            _sentinel_model_request(),
            config,
            InvocationControl(deadline=30.0, clock=lambda: 0.0, stop=lambda: False),
            recorder,
            sleeper=lambda _delay: asyncio.sleep(0),
        )
    )
    assert retry.text == "recovered after the transient failure"
    assert transport.requests == 3  # the transient failure retried through the script
    assert recorder.finished[1:3] == [
        {"outcome": "failed", "error_code": "rate_limited", "usage": None},
        {"outcome": "succeeded", "error_code": None, "usage": None},
    ]

    # A missing scripted response surfaces as the maintained runner's own
    # refusal, whose cause is the transport's bounded assertion - never a
    # real SDK client and no fallback retry on this hard edge.
    with pytest.raises(ProviderError) as missing:
        asyncio.run(
            run_model_turn(
                _sentinel_model_request(),
                config,
                InvocationControl(deadline=5.0, clock=lambda: 0.0, stop=lambda: False),
                recorder,
            )
        )
    assert missing.value.code == "invalid_response"
    assert "exhausted" in str(missing.value.cause), (
        "the transport's own bounded exhaustion refusal is the cause"
    )

    # A SECOND exhausted runner call: the exhausted script refuses again - this
    # is another local runner leg, not a restarted worker - and the poison
    # factory never ran on any path.
    with pytest.raises(ProviderError) as exhausted_again:
        asyncio.run(
            run_model_turn(
                _sentinel_model_request(),
                config,
                InvocationControl(deadline=5.0, clock=lambda: 0.0, stop=lambda: False),
                recorder,
            )
        )
    assert "exhausted" in str(exhausted_again.value.cause)
    assert real_sdk_calls == []  # zero real-SDK factory calls, every local path

    # the same guard with the maintained adapter's OWN client-factory door
    # poisoned: the normal, the retry and the exhausted scripted answers above
    # all ran without ever asking for a real SDK client - the build door is
    # the position the maintained adapter would use, and it recorded nothing.
    assert build_client_calls == [], (
        "zero real client-factory builds on the normal, retry and exhausted "
        "runner legs"
    )

    # an UNEXPECTED scripted stage also travels through the poisoned runner:
    # the stage check refuses before any answer, and the runner reports its
    # own invalid_response with that refusal as the cause.
    guarded = StrictScriptTransport(load_script("transport-guards"))
    install_static_model(monkeypatch, guarded, poison_factory_calls=build_client_calls)
    with pytest.raises(ProviderError) as unexpected:
        asyncio.run(
            run_model_turn(
                _sentinel_model_request(),
                config,
                InvocationControl(deadline=5.0, clock=lambda: 0.0, stop=lambda: False),
                recorder,
            )
        )
    assert unexpected.value.code == "invalid_response"
    assert "expects" in str(unexpected.value.cause), (
        "the transport's own stage refusal is the cause the runner reports"
    )
    assert guarded.script_consumed == 0, "a refused stage consumes no scripted answer"
    assert build_client_calls == [], (
        "the unexpected leg never reached the client-factory door either: "
        "normal, retry, exhausted and unexpected-through-runner are the "
        "boundaries this file proves, while the genuinely restarted-Worker "
        "boundary is another file's (the journeys lane, where the committed-"
        "effects REPLAY stays OPEN with owner 19E-PG)"
    )




SEED_RECORD_STREAM = "OS_RUNS"
#: the round-5 named refusal; resolved via the fixture module so the SAME pin
#: text runs against pre-fix code (which lacks the class) and fails honestly.
_SCOPE_CLAIM_REFUSAL = getattr(broker_module, "BrokerHandleAlreadyInScope", BrokerAccountNotIsolated)


async def _poison_apply_with_unrecorded_seed(handle, setup_js, monkeypatch_module):
    """Shared fixture for the Q1 pins: the maintained apply is poisoned at ONE
    contract stream's create door, and an OFF-contract consumer pair is seeded
    INSIDE the apply window by a NON-recorded path (the caller's own lane
    connection, never the apply). Returns the spy lists; the pins assert."""
    seed_config = next(
        config
        for stream, config in consumer_configs(LANE_INSTALLATION)
        if stream != SEED_RECORD_STREAM
    )
    consumer_deletes: list = []
    stream_deletes: list = []
    original_delete_consumer = JetStreamContext.delete_consumer
    original_delete_stream = JetStreamContext.delete_stream

    async def spy_delete_consumer(self, stream, consumer, *args, **kwargs):
        consumer_deletes.append((str(stream), str(getattr(consumer, "name", consumer))))
        return await original_delete_consumer(self, stream, consumer, *args, **kwargs)

    async def spy_delete_stream(self, name, *args, **kwargs):
        stream_deletes.append(str(name))
        return await original_delete_stream(self, name, *args, **kwargs)

    monkeypatch_module.setattr(JetStreamContext, "delete_consumer", spy_delete_consumer)
    monkeypatch_module.setattr(JetStreamContext, "delete_stream", spy_delete_stream)
    maintained_ensure = broker_module.ensure_topology

    async def seed_inside_apply_window(*, apply, js, installation_id):
        if not apply:
            return await maintained_ensure(
                apply=apply, js=js, installation_id=installation_id
            )
        apply_leg = asyncio.create_task(
            maintained_ensure(
                apply=True, js=setup_js, installation_id=installation_id
            )
        )
        # deterministic: wait until the FIRST contract stream landed, then seed
        # a NON-contract consumer pair under it by this test's own connection
        seeded = False
        for _ in range(40):
            try:
                await setup_js.stream_info(SEED_RECORD_STREAM)
            except (NotFoundError, NatsError):
                await asyncio.sleep(0.05)
                continue
            try:
                await setup_js.add_consumer(SEED_RECORD_STREAM, config=seed_config)
                seeded = True
            except (NotFoundError, NatsError, nats.errors.TimeoutError):
                pass
            break
        assert seeded, "the non-recorded seed landed inside the apply window"
        return await apply_leg

    monkeypatch_module.setattr(broker_module, "ensure_topology", seed_inside_apply_window)
    return seed_config, consumer_deletes, stream_deletes


@pytest.mark.asyncio
async def test_failure_cleanup_deletes_only_recorded_creates(
    tmp_path, monkeypatch
):
    """Q1 (Critical): the post-apply failure cleanup is RECORDED-ATTEMPT-ONLY for
    CONSUMERS too. The seeded OFF-contract consumer is NOT a create this context
    recorded: it SURVIVES the teardown and is REPORTED credential-free
    (``cascade-refused:<stream>`` above it + ``<stream>/<name>:unowned-left-
    in-place``), and its delete is NEVER attempted (spy). Credential-free."""
    handle = await _lane_broker(omit_create_for=PARTIAL_STREAM)
    setup_client = await _lane_setup_client(handle, "openship-19g-recorded-only-setup")
    js = setup_client.jetstream(timeout=5)
    seed_config, consumer_deletes, _stream_deletes = await _poison_apply_with_unrecorded_seed(
        handle, js, monkeypatch
    )
    try:
        with pytest.raises(nats.errors.TimeoutError):
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=handle
            ):
                pass
        report = handle.leak_report()
        leaked = report[1] if len(report) > 1 else ()
        entries = {str(entry) for entry in leaked}
        assert (
            f"cascade-refused:{SEED_RECORD_STREAM}" in entries
            and f"{SEED_RECORD_STREAM}/{seed_config.name}:unowned-left-in-place"
            in entries
        ), (
            "the unrecorded resident and the stream above it are REPORTED "
            "credential-free, never silently swept"
        )
        assert (SEED_RECORD_STREAM, seed_config.name) not in consumer_deletes, (
            "the unrecorded consumer's delete was NEVER attempted"
        )
        seed_subjects = tuple(
            sorted(
                next(
                    config.subjects
                    for config in stream_configs(LANE_INSTALLATION)
                    if config.name == SEED_RECORD_STREAM
                )
            )
        )
        resources_after = await _account_resources(js)
        assert resources_after == (
            (
                SEED_RECORD_STREAM,
                seed_subjects,
                ((seed_config.name, str(seed_config.filter_subject or "")),),
            ),
        ), "the unrecorded in-window consumer SURVIVES with its stream"
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_recorded_creates_still_torn_down(tmp_path, monkeypatch):
    """Q1 (Critical), the other half: recorded creates DO go. The apply runs
    with FULL grants and aborts at ONE contract consumer's create door (the
    second pair), so the FIRST contract pair landed as this context's create
    while an OFF-contract consumer is seeded under the same stream mid-window
    by this test's own connection. The failure cleanup tears the RECORDED pair
    down (spy) even though the stream above the foreign resident is cascade-
    REFUSED - it never stops at the first foreign resident - never attempts the
    seed's delete, leaves it IN PLACE and REPORTS both credential-free.
    Credential-free."""
    handle = await _lane_broker()
    setup_client = await _lane_setup_client(handle, "openship-19g-recorded-torn-setup")
    js = setup_client.jetstream(timeout=5)
    seed_config = next(
        config
        for stream, config in consumer_configs(LANE_INSTALLATION)
        if stream == SEED_PAIR_STREAM
    )
    recorded_pair = next(
        (stream, config.name)
        for stream, config in consumer_configs(LANE_INSTALLATION)
        if stream == SEED_RECORD_STREAM
    )
    consumer_deletes: list = []
    stream_deletes: list = []
    original_delete_consumer = JetStreamContext.delete_consumer
    original_delete_stream = JetStreamContext.delete_stream

    async def spy_delete_consumer(self, stream, consumer, *args, **kwargs):
        consumer_deletes.append((str(stream), str(getattr(consumer, "name", consumer))))
        return await original_delete_consumer(self, stream, consumer, *args, **kwargs)

    async def spy_delete_stream(self, name, *args, **kwargs):
        stream_deletes.append(str(name))
        return await original_delete_stream(self, name, *args, **kwargs)

    monkeypatch.setattr(JetStreamContext, "delete_consumer", spy_delete_consumer)
    monkeypatch.setattr(JetStreamContext, "delete_stream", spy_delete_stream)
    maintained_ensure = broker_module.ensure_topology
    armed = {"consumer_door": False}

    async def poison_consumer_door(*, apply, js, installation_id):
        if not apply:
            return await maintained_ensure(
                apply=apply, js=js, installation_id=installation_id
            )
        original_consumer_info = JetStreamContext.consumer_info

        async def guarded_consumer_info(self, stream, *args, **kwargs):
            # the door is poisoned ONLY during the mutating apply: the read-only
            # preflight before it ran untouched, so the abort is pinned mid-apply
            if armed["consumer_door"] and str(stream) == PARTIAL_STREAM:
                raise nats.errors.TimeoutError("poisoned consumer create door")
            return await original_consumer_info(self, stream, *args, **kwargs)

        monkeypatch.setattr(JetStreamContext, "consumer_info", guarded_consumer_info)
        armed["consumer_door"] = True
        apply_leg = asyncio.create_task(
            maintained_ensure(apply=True, js=js, installation_id=installation_id)
        )
        seeded = False
        for _ in range(40):
            try:
                await js.stream_info(SEED_RECORD_STREAM)
            except (NotFoundError, NatsError):
                await asyncio.sleep(0.05)
                continue
            try:
                await js.add_consumer(SEED_RECORD_STREAM, config=seed_config)
                seeded = True
            except (NotFoundError, NatsError):
                pass
            break
        assert seeded, "the off-contract seed landed inside the apply window"
        return await apply_leg

    monkeypatch.setattr(broker_module, "ensure_topology", poison_consumer_door)
    try:
        with pytest.raises(nats.errors.TimeoutError):
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=handle
            ):
                pass
        report = handle.leak_report()
        entries = {str(entry) for entry in (report[1] if len(report) > 1 else ())}
        assert recorded_pair in consumer_deletes, (
            "the RECORDED contract pair is torn down even with a foreign resident "
            "standing beside it"
        )
        assert (SEED_RECORD_STREAM, seed_config.name) not in consumer_deletes, (
            "the unrecorded seed pair's delete was NEVER attempted"
        )
        assert SEED_RECORD_STREAM not in stream_deletes, (
            "the stream above the unrecorded resident is cascade-REFUSED, not deleted"
        )
        assert f"cascade-refused:{SEED_RECORD_STREAM}" in entries, (
            "the refusal is REPORTED credential-free"
        )
        assert f"{SEED_RECORD_STREAM}/{seed_config.name}:unowned-left-in-place" in entries, (
            "the unowned resident is REPORTED credential-free"
        )
        resources_after = await _account_resources(js)
        assert any(
            name == SEED_RECORD_STREAM
            and any(pair_name == seed_config.name for pair_name, _filter in pairs)
            for name, _subjects, pairs in resources_after
        ), "the seed survives exactly where the cascade refusal left it"
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_cascade_guard_fails_closed_on_read_error(tmp_path, monkeypatch):
    """Q2 (Important): a cascade re-read ERROR is FAIL-CLOSED. The test-side
    ``_owned_delete`` must NOT read a failed re-read as "no residents" and delete
    straight over an unread cascade - it returns a ``cascade-refused:<stream>:
    read-failed`` outcome and the stream delete is NEVER attempted (spy). The
    read error is induced at the lane seam (a refused consumers_info read)."""
    handle = await _lane_broker()
    setup_client = await _lane_setup_client(handle, "openship-19g-read-closed-setup")
    js = setup_client.jetstream(timeout=5)
    entry, _reason = await broker_module.owned_create_stream(
        js,
        next(
            config
            for config in stream_configs(LANE_INSTALLATION)
            if config.name == SEED_PAIR_STREAM
        ),
        window_start=datetime.now(UTC),
    )
    assert entry is not None, "the recorded stream create landed for this test"
    stream_deletes: list = []
    original_delete_stream = JetStreamContext.delete_stream

    async def spy_delete_stream(self, name, *args, **kwargs):
        stream_deletes.append(name)
        return await original_delete_stream(self, name, *args, **kwargs)

    def _fail_cleanup_read(*args, **kwargs):
        raise nats.errors.Error("re-read refused at the lane seam")

    monkeypatch.setattr(JetStreamContext, "delete_stream", spy_delete_stream)
    monkeypatch.setattr(JetStreamContext, "consumers_info", _fail_cleanup_read)
    try:
        outcome = await _owned_delete(js, (SEED_PAIR_STREAM,), frozenset())
        assert outcome == (f"cascade-refused:{SEED_PAIR_STREAM}:read-failed", ()), (
            "a re-read error refuses the cascade credential-free, fail-CLOSED"
        )
        assert stream_deletes == [], "the stream delete was NEVER attempted over an unread cascade"
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_failed_add_records_nothing_and_teardown_reports(tmp_path, monkeypatch):
    """Q2 (Important): a FAILED create call records NOTHING. The record is
    derived from the real call site (try/except around the add), never narrated:
    when the add is refused server-side, no phantom consumer pair lands in the
    recorded set, so the teardown never attempts its delete (spy). Credential-
    free."""
    handle = await _lane_broker(omit_create_for=SEED_PAIR_STREAM)
    setup_client = await _lane_setup_client(handle, "openship-19g-failed-add-setup")
    js = setup_client.jetstream(timeout=5)
    created: list = []
    entry, _reason = await broker_module.owned_create_stream(
        js,
        next(
            config
            for config in stream_configs(LANE_INSTALLATION)
            if config.name == CONCURRENT_STREAM
        ),
        window_start=datetime.now(UTC),
    )
    _owned_entry(created, entry, _reason)
    phantom = next(
        config
        for stream, config in consumer_configs(LANE_INSTALLATION)
        if stream == SEED_PAIR_STREAM
    )
    add_ok = False
    try:
        await js.add_consumer(SEED_PAIR_STREAM, config=phantom)
        add_ok = True  # the door accepted: only NOW may the pair be recorded
    except (nats.errors.TimeoutError, NatsError):
        pass  # the add FAILED: record NOTHING for it
    assert not add_ok, (
        "the poisoned conf refuses the pair's create: this pin exercises the failed path"
    )
    consumer_deletes: list = []
    original_delete_consumer = JetStreamContext.delete_consumer

    async def spy_delete_consumer(self, stream, consumer, *args, **kwargs):
        consumer_deletes.append((str(stream), str(getattr(consumer, "name", consumer))))
        return await original_delete_consumer(self, stream, consumer, *args, **kwargs)

    monkeypatch.setattr(JetStreamContext, "delete_consumer", spy_delete_consumer)

    # the record is appended ONLY on success - derived at the call site
    _lane_recorded_add(created, (SEED_PAIR_STREAM, phantom.name), add_ok)
    recorded = frozenset(pair for pair in created if len(pair) >= 2)
    for item in created:
        await _owned_delete(js, item, recorded)
    assert (SEED_PAIR_STREAM, phantom.name) not in consumer_deletes, (
        "a failed add records nothing: its phantom delete is NEVER attempted"
    )
    resources_after = await _account_resources(js)
    assert resources_after == (), "the recorded stream alone is torn down; the account ends EMPTY"
    await setup_client.close()
    await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_handle_scope_single_use_refuses_second_scope(tmp_path):
    """Q3 (Important): one handle serves ONE scope at a time. A SECOND
    ``open_broker_scope`` on the SAME provisioned handle, while the first is
    active, is refused as the NAMED ``BrokerHandleAlreadyInScope`` BEFORE any
    connect or mutation - no second apply runs, so the account still carries
    exactly the FIRST scope's recorded creates. Durable: two real async-with
    scopes on one handle. Credential-free."""
    handle = await _lane_broker()
    reading_client = await _lane_setup_client(handle, "openship-19g-scope-claim-read")
    reading_js = reading_client.jetstream(timeout=5)
    try:
        async with open_broker_scope(
            installation_id=LANE_INSTALLATION, lane_handle=handle
        ):
            with pytest.raises(_SCOPE_CLAIM_REFUSAL) as refused:
                async with open_broker_scope(
                    installation_id=LANE_INSTALLATION, lane_handle=handle
                ):
                    pass
            assert "context at a time" in str(refused.value).lower(), (
                "the refusal states the single-use binding credential-free"
            )
            resources_mid = await _account_resources(reading_js)
            contract_names = {config.name for config in stream_configs(LANE_INSTALLATION)}
            assert {name for name, _subjects, _consumers in resources_mid} == contract_names, (
                "the refused second scope mutated NOTHING: the account still carries "
                "exactly the outer scope's contract resources"
            )
        await _lane_broker_down(handle)
    finally:
        await reading_client.close()


@pytest.mark.asyncio
async def test_cleanup_read_failures_are_reported(tmp_path, monkeypatch):
    """Q4 (Important): per-name cleanup READ failures are REPORTED as
    ``cleanup-read-failed:<name>`` credential-free - never a bare ``continue``.
    The read error is induced at the lane seam (a refused stream_info during the
    post-apply failure cleanup) and lands in the handle's leak report."""
    handle = await _lane_broker(omit_create_for=PARTIAL_STREAM)
    setup_client = await _lane_setup_client(handle, "openship-19g-read-reported-setup")
    setup_js = setup_client.jetstream(timeout=5)  # noqa: F841 - kept open for the pin
    armed = {"cleanup": False}
    original_stream_info = JetStreamContext.stream_info

    async def stream_info_once_unreadable(self, name, *args, **kwargs):
        if armed["cleanup"] and name == CONCURRENT_STREAM:
            raise nats.errors.Error("cleanup re-read refused at the lane seam")
        return await original_stream_info(self, name, *args, **kwargs)

    maintained_ensure = broker_module.ensure_topology

    async def ensure_arm_before_apply(*, apply, js, installation_id):
        if apply:
            armed["cleanup"] = True  # arm only the post-apply cleanup reads
        return await maintained_ensure(
            apply=apply, js=js, installation_id=installation_id
        )

    monkeypatch.setattr(JetStreamContext, "stream_info", stream_info_once_unreadable)
    monkeypatch.setattr(broker_module, "ensure_topology", ensure_arm_before_apply)
    try:
        with pytest.raises(nats.errors.TimeoutError):
            async with open_broker_scope(
                installation_id=LANE_INSTALLATION, lane_handle=handle
            ):
                pass
        report = handle.leak_report()
        entries = {str(entry) for entry in (report[1] if len(report) > 1 else ())}
        assert f"cleanup-read-failed:{CONCURRENT_STREAM}" in entries, (
            "the per-name read failure is REPORTED credential-free"
        )
    finally:
        await setup_client.close()
        await _lane_broker_down(handle)


@pytest.mark.asyncio
async def test_generation_failure_tears_down_created_dirs(tmp_path, monkeypatch):
    """Q4 (Important): generation runs INSIDE the provisioning guard. A failure
    MID-generation (the conf user-block build raises at the lane seam) must still
    remove exactly the dirs/files generation already created - no lane store dir
    survives the refusal. Credential-free: directory NAMES only, never contents.
    """
    lane_root = Path(tempfile.gettempdir())
    before = {entry.name for entry in lane_root.glob("openship-19g-lane-*")}

    def _raise_mid_generation(*args, **kwargs):
        raise RuntimeError("generation stage failure (lane seam)")

    monkeypatch.setattr(
        broker_module, "_lane_user_blocks_with_extra_publishers", _raise_mid_generation
    )
    with pytest.raises(RuntimeError):
        await _lane_broker()
    after = {entry.name for entry in lane_root.glob("openship-19g-lane-*")}
    assert after == before, (
        "a mid-generation failure tears down exactly what generation created"
    )


@pytest.mark.asyncio
async def test_teardown_command_failure_is_reported(tmp_path, monkeypatch):
    """Q4 (Important): a FAILED teardown command is REPORTED, never silently
    ignored. An ATTEMPTED removal is not a PROOF of removal: when the podman
    stop/rm exits nonzero the container may still stand, so the handle's leak
    report carries ``teardown-failed:<container>`` credential-free. Lane seam:
    the verbs still run (broker discipline holds) but their exit is simulated
    nonzero."""
    handle = await _lane_broker()
    real_run = broker_module.subprocess.run

    def fake_run(*args, **kwargs):
        outcome = real_run(*args, **kwargs)
        argv = args[0]
        if argv[0] == "podman" and argv[1] in {"stop", "rm"}:
            return broker_module.subprocess.CompletedProcess(argv, 1)
        return outcome

    monkeypatch.setattr(broker_module.subprocess, "run", fake_run)
    try:
        await _lane_broker_down(handle)
        container = handle.container_name()
        assert container is not None, "this context did launch its own lane container"
        report = handle.leak_report()
        leaked = report[1] if len(report) > 1 else ()
        assert f"teardown-failed:{container}" in {str(entry) for entry in leaked}, (
            "a failing teardown command is REPORTED credential-free, never silently ignored"
        )
    finally:
        monkeypatch.setattr(broker_module.subprocess, "run", real_run)
