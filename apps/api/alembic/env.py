import os
import sys
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context

# Ensure the src directory is on the Python path, so Alembic can load the
# package as `openship`. The application loads the same package as `src.openship`
# (the API and worker entry points run with apps/api on the path), and modules
# inside the package name both roots, so Alembic needs that root too.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(1, os.path.join(os.path.dirname(__file__), ".."))
from openship.config import settings

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# The default configuration follows the application environment. Explicit
# Alembic configurations carry their own URL (for example, isolated test
# databases) and must not be replaced by the application's settings.
default_config = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
if config.config_file_name and os.path.realpath(config.config_file_name) == default_config:
    config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
from openship.database.models import Base
from openship.runs.inbox import models as _inbox_models  # noqa: F401
from openship.runs.sessions import models as _session_models  # noqa: F401
from openship.runs.tasks import models as _task_models  # noqa: F401

target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
