import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool

# Ensure the backend directory is on sys.path so `app.*` imports resolve
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import DATABASE_URL  # noqa: E402
from app.database.base import Base  # noqa: E402

# Import all existing models so they are registered on Base.metadata
import app.models.admin  # noqa: E402, F401
import app.models.attendance  # noqa: E402, F401
import app.models.audit_log  # noqa: E402, F401
import app.models.classroom  # noqa: E402, F401
import app.models.device  # noqa: E402, F401
import app.models.email_verification_token  # noqa: E402, F401
import app.models.embedding_sync_change  # noqa: E402, F401
import app.models.face_embedding  # noqa: E402, F401
import app.models.institute  # noqa: E402, F401
import app.models.institute_invitation  # noqa: E402, F401
import app.models.institute_membership  # noqa: E402, F401
import app.models.section  # noqa: E402, F401
import app.models.student  # noqa: E402, F401
import app.models.user  # noqa: E402, F401

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not configured. Set DATABASE_URL in backend/.env or the environment."
    )

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    context.configure(
        url=DATABASE_URL,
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
    connectable = create_engine(DATABASE_URL, poolclass=pool.NullPool)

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
