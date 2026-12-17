from app.core.config import (
    DATABASE_URL,
    DB_MAX_OVERFLOW,
    DB_POOL_RECYCLE_SECONDS,
    DB_POOL_SIZE,
    DB_POOL_TIMEOUT_SECONDS,
)
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker


def build_engine(database_url: str):
    """Create a SQLAlchemy engine with pre-ping and environment-appropriate pooling."""
    url = make_url(database_url)
    kwargs = {"pool_pre_ping": True}
    if url.get_backend_name() != "sqlite":
        kwargs.update(
            {
                "pool_size": DB_POOL_SIZE,
                "max_overflow": DB_MAX_OVERFLOW,
                "pool_recycle": DB_POOL_RECYCLE_SECONDS,
                "pool_timeout": DB_POOL_TIMEOUT_SECONDS,
            }
        )
    return create_engine(database_url, **kwargs)


engine = build_engine(DATABASE_URL)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
