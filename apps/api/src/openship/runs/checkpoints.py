"""PostgreSQL checkpoint backend for LangGraph.

Uses the maintained PostgresSaver with strict msgpack serialization.
Checkpoint setup is an install/migration step, never on a request.
"""

import contextlib
import inspect
import os
from collections.abc import Generator
from importlib.metadata import PackageNotFoundError, version

# Enable strict msgpack serialization (no pickle fallback)
os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")


def assert_locked_saver_contract() -> None:
    """Fail closed unless the adapter's locked upstream API matches."""
    from langgraph.checkpoint.postgres import PostgresSaver

    try:
        postgres_version = version("langgraph-checkpoint-postgres")
        psycopg_version = version("psycopg")
    except PackageNotFoundError as exc:
        raise RuntimeError("required PostgreSQL checkpoint distributions are missing") from exc
    if postgres_version != "3.1.2" or not psycopg_version.startswith("3."):
        raise RuntimeError(
            "unsupported saver dependencies: expected "
            "langgraph-checkpoint-postgres==3.1.2 and psycopg 3.x"
        )
    expected = {
        "put": ("self", "config", "checkpoint", "metadata", "new_versions"),
        "put_writes": ("self", "config", "writes", "task_id", "task_path"),
        "get_tuple": ("self", "config"),
    }
    for method, names in expected.items():
        actual = tuple(inspect.signature(getattr(PostgresSaver, method)).parameters)
        if actual != names:
            raise RuntimeError(
                f"unsupported PostgresSaver.{method} signature: expected {names}, got {actual}"
            )


def _assert_required_tables(saver) -> None:
    required = (
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
        "conversation_sessions",
        "session_checkpoint_receipts",
        "projects",
        "conversations",
        "runs",
        "run_jobs",
    )
    with saver.conn.cursor() as cur:
        cur.execute(
            "SELECT name, to_regclass(name) AS relation FROM unnest(%s::text[]) name",
            (list(required),),
        )
        missing = [row["name"] for row in cur.fetchall() if row["relation"] is None]
    if missing:
        raise RuntimeError(f"required tables are unavailable: {', '.join(missing)}")


@contextlib.contextmanager
def get_checkpointer(
    database_url: str, *, require_tables: bool = True
) -> Generator:
    """Create a PostgreSQL checkpointer from a database URL.

    Args:
        database_url: PostgreSQL connection string.

    Yields:
        A configured PostgresSaver instance.
    """
    from langgraph.checkpoint.postgres import PostgresSaver

    assert_locked_saver_contract()
    with PostgresSaver.from_conn_string(database_url) as saver:
        if require_tables:
            _assert_required_tables(saver)
        yield saver


def setup_checkpointer(database_url: str):
    """Run checkpoint table setup as an install/migration step.

    This should be called during application startup or migration,
    never during request handling.
    """
    from langgraph.checkpoint.postgres import PostgresSaver

    assert_locked_saver_contract()
    with PostgresSaver.from_conn_string(database_url) as saver:
        saver.setup()
