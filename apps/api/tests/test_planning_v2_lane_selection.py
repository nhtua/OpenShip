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
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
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
    open_broker_scope,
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
# The two broker-effect cases skip unless a lane-owned authenticated broker is
# supplied through ``TEST_NATS_URL``/``TEST_NATS_AUTH_FILE`` (the same lane-gate
# shape as ``test_messaging_relay.py``): they run against the REAL account. The
# auth-file case is credential-free: its guard must refuse BEFORE any connect,
# so no broker is needed. The core plan assertions name the untouched foreign
# account state explicitly:
#   assert foreign_topology_mutations == []
#   assert foreign_resources_after == foreign_resources_before

BROKER_URL_ENV = "TEST_NATS_URL"
BROKER_AUTH_FILE_ENV = "TEST_NATS_AUTH_FILE"
BROKER_INSTALLATION_ENV = "TEST_NATS_INSTALLATION_ID"
BROKER_SERVER_CONFIG_ENV = "TEST_NATS_SERVER_CONFIG"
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


def _broker_lane_env() -> tuple[str, Path]:
    url = os.environ.get(BROKER_URL_ENV)
    auth_file = os.environ.get(BROKER_AUTH_FILE_ENV)
    if not url or not auth_file:
        pytest.skip(
            "the JetStream planning-v2 lane requires TEST_NATS_URL and "
            "TEST_NATS_AUTH_FILE for its broker-effect cases"
        )
    return url, Path(auth_file)


def _lane_installation_id() -> uuid.UUID:
    configured = os.environ.get(BROKER_INSTALLATION_ENV)
    if not configured:
        pytest.skip("TEST_NATS_INSTALLATION_ID names the lane's installation")
    return uuid.UUID(configured)


def _lane_role_credentials(auth: dict) -> dict:
    """Role map for the test's OWN seeding/reading connection.

    Under the lane-exclusive broker boundary ONLY the lane principal may
    PUBLISH the contract create topics, so the test seeds and fingerprints
    through that role when the lane conf names one; a legacy lane that put
    every verb on admin still resolves. Credential-free: the role NAME only.
    """
    return auth["lane"] if "lane" in auth else auth["admin"]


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

    from src.openship.messaging.topology import _create_consumer_only

    original = _create_consumer_only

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

    Cleanup discipline (G1): the finally block deletes the foreign seed ONLY
    when THIS test's own create call succeeded (``foreign_seed_created`` set
    at the create site) - never a fixed name unconditionally.
    """
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    mutations: list = []
    _record_mutation_spies(monkeypatch, mutations)
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-foreign-setup",
        connect_timeout=2,
    )
    js = setup_client.jetstream(timeout=5)
    foreign_seed_created = False
    try:
        await js.add_stream(config=_foreign_stream_config())
        foreign_seed_created = True  # OWN create site flag
        foreign_resources_before = await _account_resources(js)
        mutations_before_open = len(mutations)  # the SETUP verb is not the open's
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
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
        if foreign_seed_created:
            # only what THIS test created, by its own create-site flag
            try:
                await js.delete_stream(FOREIGN_STREAM)
            except (NotFoundError, NatsError):
                pass
        await setup_client.close()


@pytest.mark.asyncio
async def test_preexisting_contract_resources_refuse_and_stay_present(tmp_path):
    """Cleanup ownership is decidable only on an EMPTY account: a contract-named
    stream/consumer pair seeded by ANOTHER creator before the scope makes this
    context refuse (the account is not empty before the apply), report, and
    leave both resources standing - and this test's finally deletes ONLY the
    pair its own create sites recorded, never a re-enumerated contract list.
    """
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-preseed-setup",
        connect_timeout=2,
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
        await js.add_stream(config=seed_stream)
        own_created.append((SEED_PAIR_STREAM,))
        await js.add_consumer(SEED_PAIR_STREAM, config=seed_consumer)
        own_created.append((SEED_PAIR_STREAM, seed_consumer.name))
        resources_before = await _account_resources(js)
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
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
        # owned-only: the pair this test's own create sites recorded
        for item in own_created:
            try:
                if len(item) == 2:
                    await js.delete_consumer(*item)
                else:
                    await js.delete_stream(item[0])
            except (NotFoundError, NatsError):
                pass
        await setup_client.close()


@pytest.mark.asyncio
async def test_broker_cleanup_keeps_unowned_resources(tmp_path):
    """The scope's close() may only delete resources it recorded creating.

    A DIRECT seed of the contract pair - the test's own create sites, recorded
    as it goes (never an applied report or a full contract enumeration) -
    pre-occupies the account for this installation. A scope opened on the
    occupied account must refuse - ownership is only decidable when the account
    was EMPTY before the apply - and its cleanup must leave every pre-existing
    resource standing. The test's finally deletes ONLY its recorded creates.
    """
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-unowned-setup",
        connect_timeout=2,
    )
    js = setup_client.jetstream(timeout=5)
    own_created: list = []
    try:
        for config in stream_configs(installation_id):
            await js.add_stream(config=config)
            own_created.append((config.name,))
        for stream, config in consumer_configs(installation_id):
            await js.add_consumer(stream, config=config)
            own_created.append((stream, config.name))
        unowned_before = await _account_resources(js)
        with pytest.raises(BrokerAccountNotIsolated):
            async with open_broker_scope(
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
            ):
                pass
        unowned_after = await _account_resources(js)
        assert unowned_after == unowned_before, (
            "cleanup may only delete what THIS context recorded creating"
        )
    finally:
        # owned-only: exactly the resources THIS test's own sites recorded
        for item in own_created:
            try:
                if len(item) == 2:
                    await js.delete_consumer(*item)
                else:
                    await js.delete_stream(item[0])
            except (NotFoundError, NatsError):
                pass
        await setup_client.close()


@pytest.mark.asyncio
async def test_concurrent_creator_between_snapshot_and_apply(tmp_path, monkeypatch):
    """A SEPARATE client creating one contract stream between the preflight
    snapshot and the apply must never be recorded as created - and so never
    deleted - by the scope. The scope refuses (ownership unverified) and the
    concurrent stream stays present; a name-difference implementation would
    record and delete it, failing the pins below. The seed is recorded at its
    OWN create site, so the test's finally can only ever delete that seed.
    """
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-race-setup",
        connect_timeout=2,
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
            await creator_js.add_stream(config=concurrent_stream)
            own_created.append((CONCURRENT_STREAM,))  # create-site record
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
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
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
            try:
                if len(item) == 2:
                    await js.delete_consumer(*item)
                else:
                    await js.delete_stream(item[0])
            except (NotFoundError, NatsError):
                pass
        await setup_client.close()


@pytest.mark.asyncio
async def test_concurrent_consumer_creation_partial_apply(tmp_path, monkeypatch):
    """Partial apply: a contract CONSUMER pair supplied by another creator
    during the apply window is never recorded as created. The maintained
    contract finds it already present, so this context's durable create
    proof fails for it - and cleanup must not claim it either. The pair is
    recorded at the test's own create sites, never by re-enumeration.
    """
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-partial-setup",
        connect_timeout=2,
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
            await creator_js.add_stream(config=partial_stream)
            own_created.append((PARTIAL_STREAM,))
            await creator_js.add_consumer(PARTIAL_STREAM, config=partial_consumer)
            own_created.append((PARTIAL_STREAM, partial_consumer.name))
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
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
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
        # owned-only cleanup: the create-site records of this test's own seeds
        for item in own_created:
            try:
                if len(item) == 2:
                    await js.delete_consumer(*item)
                else:
                    await js.delete_stream(item[0])
            except (NotFoundError, NatsError):
                pass
        await setup_client.close()


@pytest.mark.asyncio
async def test_in_window_create_by_another_principal_is_refused(
    tmp_path, monkeypatch
):
    """L1 decisive coverage: a create attempted INSIDE the apply window by a
    principal the lane conf grants NO contract create topic to is refused
    SERVER-SIDE (the PUBLISH gets no responder), so the lane-exclusive boundary
    is what makes in-window ownership decidable. The scope completes and its
    cleanup deletes only its own creates: the foreign attempt leaves nothing
    behind and nothing foreign is ever deleted. Credential-free: the refusal is
    captured as the broker's exception CLASS NAME, never a credential."""
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-inwindow-setup",
        connect_timeout=2,
    )
    js = setup_client.jetstream(timeout=5)
    foreign_client = await nats.connect(
        url,
        user=auth["admin"]["user"],
        password=auth["admin"]["password"],  # rayloc:ignore
        name="openship-19g-inwindow-foreign",
        connect_timeout=2,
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
        try:
            await foreign_js.add_stream(config=_foreign_stream_config())
            attempts.append("accepted")
        except NatsError as error:
            attempts.append(type(error).__name__)  # credential-free class name
        return await apply_leg

    monkeypatch.setattr(broker_module, "ensure_topology", in_window_then_apply)
    try:
        async with open_broker_scope(
            server_url=url,
            auth_file=auth_file,
            installation_id=installation_id,
        ):
            pass
        assert attempts == ["TimeoutError"], (
            "the non-publish principal's in-window create was refused server-side"
        )
        resources_final = await _account_resources(js)
        assert resources_final == (), (
            "the lane account ends EMPTY: the scope deleted only its own creates, "
            "and the refused foreign attempt left nothing behind"
        )
    finally:
        await foreign_client.close()
        await setup_client.close()


@pytest.mark.asyncio
async def test_second_publish_principal_refuses_before_mutation(
    tmp_path, monkeypatch
):
    """The lane-exclusive boundary is enforced, not assumed: a lane conf that
    grants the contract create/publish topics to a SECOND principal makes
    ``open_broker_scope`` refuse BEFORE any connect or mutation - it records
    NOTHING and deletes NOTHING. Credential-free: principal names from the
    conf only (passwords never), and the untouched account fingerprint."""
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    mutations: list = []
    _record_mutation_spies(monkeypatch, mutations)
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    conf_path = Path(os.environ[BROKER_SERVER_CONFIG_ENV])
    usurper = f"usurper_{uuid.uuid4().hex[:8]}"
    # a SECOND principal carrying the same contract create grants as the lane:
    # the boundary is what the fixture must reject, credential-free
    usurper_entry = (
        f'    {{\n      user: "{usurper}"\n'
        f'      password: "{uuid.uuid4().hex}"\n'
        f'      permissions: {{ publish: ["$JS.API.STREAM.CREATE.>", '
        f'"$JS.API.CONSUMER.CREATE.>"], subscribe: [">"] }}\n    }}\n'
    )
    bad_conf = tmp_path / "nats-two-principals.conf"
    bad_auth = tmp_path / "auth-two-principals.json"
    conf_text = conf_path.read_text(encoding="utf-8")
    head, bracket, tail = conf_text.partition("  ]\n}")
    bad_conf.write_text(f"{head}{usurper_entry}{bracket}{tail}")
    bad_conf.chmod(0o600)
    bad_auth.write_text(
        json.dumps({**auth, "usurper": {"user": usurper, "password": "x"}})
    )
    bad_auth.chmod(0o600)
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-boundary-setup",
        connect_timeout=2,
    )
    js = setup_client.jetstream(timeout=5)
    try:
        resources_before = await _account_resources(js)
        with pytest.raises(BrokerAccountNotIsolated) as refused:
            async with open_broker_scope(
                server_url=url,
                auth_file=bad_auth,
                installation_id=installation_id,
                conf_file=bad_conf,
            ):
                pass
        assert mutations == [], (
            "the boundary refusal fired no topology verb: it happened "
            "BEFORE any mutation"
        )
        resources_after = await _account_resources(js)
        assert resources_after == resources_before, (
            "the refusal recorded nothing and deleted nothing"
        )
        assert usurper in str(refused.value), (
            "the refusal names the SECOND contract-publish principal it found "
            "(credential-free: conf principal names only)"
        )
    finally:
        await setup_client.close()


@pytest.mark.asyncio
async def test_induced_create_failure_leaves_nothing_stranded(tmp_path):
    """L3: an INDUCED contract-create failure mid-apply. The lane conf denies
    the lane principal ONE contract stream's create grant, so the maintained
    apply raises at that door AFTER earlier streams landed. The scope never
    reaches a usable state, and its teardown deletes on a best-effort basis
    ONLY the resources the broker proves it created inside its window: the
    lane account ends EMPTY. A teardown that deletes NOTHING strands the
    earlier creates - pinned here. Credential-free: names and counts only."""
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-poison-setup",
        connect_timeout=2,
    )
    js = setup_client.jetstream(timeout=5)
    try:
        with pytest.raises(nats.errors.TimeoutError):
            async with open_broker_scope(
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
            ):
                pass
        resources_after = await _account_resources(js)
        assert resources_after == (), (
            "a mutated apply that failed mid-way left NOTHING stranded: the "
            "teardown deleted exactly the names proven created in this window"
        )
    finally:
        await setup_client.close()


@pytest.mark.asyncio
async def test_ready_claim_for_absent_resource_raises(tmp_path, monkeypatch):
    """L3 second door: AFTER the apply, a contract name the applied report
    claimed READY but the account lacks must RAISE, never silently continue -
    the claim and the account disagree, so this context cannot yield a scope
    whose resources it cannot even read. The injected absence is at the client
    verb (credential-free: name only), and the teardown still cleans exactly
    its own proven creates, ending the lane account EMPTY."""
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-ready-setup",
        connect_timeout=2,
    )
    js = setup_client.jetstream(timeout=5)
    armed = {"post_apply": False}
    original_stream_info = JetStreamContext.stream_info

    async def stream_info_once_missing(self, name, *args, **kwargs):
        if armed["post_apply"] and name == CONCURRENT_STREAM:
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
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
            ):
                pass
        message = str(refused.value)
        assert CONCURRENT_STREAM in message, (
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


@pytest.mark.asyncio
async def test_unsupported_server_version_is_an_explicit_failure(tmp_path, monkeypatch):
    """Item 7's last clause, demonstrated: an unsupported broker version is an
    EXPLICIT failure at the maintained door. The pinned topology contract
    refuses consumer creation when ``connected_server_version`` is not the
    qualified 2.15.1 - poisoning that credential-free attribute makes the
    maintained :class:`TopologyCompatibilityError` reject the APPLY ITSELF:
    streams land, NO consumer is ever created, the scope never reaches a usable
    state, and the teardown cleans its proven creates (the account ends EMPTY
    - a teardown that deletes NOTHING strands the landed streams). Cleanup is
    owned-only: this test creates NOTHING of its own, so it deletes NOTHING.
    """
    url, auth_file = _broker_lane_env()
    installation_id = _lane_installation_id()
    from nats.aio.client import Client, ServerVersion

    monkeypatch.setattr(
        Client,
        "connected_server_version",
        property(lambda _scope: ServerVersion("2.14.0")),
    )
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    setup_client = await nats.connect(
        url,
        user=_lane_role_credentials(auth)["user"],
        password=_lane_role_credentials(auth)["password"],  # rayloc:ignore
        name="openship-19g-version-setup",
        connect_timeout=2,
    )
    js = setup_client.jetstream(timeout=5)
    try:
        with pytest.raises(TopologyCompatibilityError) as refused:
            async with open_broker_scope(
                server_url=url,
                auth_file=auth_file,
                installation_id=installation_id,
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


def test_selected_broker_missing_or_insecure_auth_fails(tmp_path, monkeypatch):
    """The selected broker refuses a missing or non-0600 auth file, before any
    connection: the connect spy records NOTHING, so credential resolution and
    account access can never precede the guard. Credential-free."""
    connects: list = []

    async def spy_connect(*args, **kwargs):
        connects.append("connect")
        raise nats.errors.ClientError("spy connect must never run")

    monkeypatch.setattr(nats, "connect", spy_connect)
    sentinel_url = "nats://127.0.0.1:1"
    sentinel_installation = uuid.UUID("00000000-0000-0000-0000-000000006b01")

    async def _attempt(auth_file: Path) -> None:
        async with open_broker_scope(
            server_url=sentinel_url,
            auth_file=auth_file,
            installation_id=sentinel_installation,
        ):
            pass

    missing = tmp_path / "no-such-auth.json"
    with pytest.raises(BrokerAuthFileUnusable) as refused:
        asyncio.run(_attempt(missing))
    insecure = tmp_path / "insecure-auth.json"
    insecure.write_text(
        json.dumps(
            {"admin": {"user": "sentinel-user", "password": "sentinel-pass"}}
        ),
        encoding="utf-8",
    )
    insecure.chmod(0o644)
    with pytest.raises(BrokerAuthFileUnusable) as refused_insecure:
        asyncio.run(_attempt(insecure))
    assert connects == [], "the guard refused BEFORE any connection attempt"
    for refused_case in (refused, refused_insecure):
        message = str(refused_case.value)
        assert "sentinel-user" not in message and "sentinel-pass" not in message, (
            "the refusal message never carries auth-file content"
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
                == "planning047"  # current head: 47 revisions applied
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
