"""Database engine, sessions and table creation (SQLite by default)."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from autoreel.config import get_settings


class Base(DeclarativeBase):
    """Parent class for every database table."""


def make_engine(url: str) -> Engine:
    is_sqlite = url.startswith("sqlite")
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False} if is_sqlite else {},
    )

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")  # safer with a background worker
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    global _engine, _session_factory
    if _engine is None:
        settings = get_settings()
        settings.ensure_dirs()
        _engine = make_engine(settings.db_url)
        _session_factory = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    """Open a session, commit on success, roll back on error."""
    get_engine()
    assert _session_factory is not None
    session = _session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_engine() -> None:
    """Close the current engine so the next call uses fresh settings (used by tests)."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


log = logging.getLogger(__name__)


def init_db() -> None:
    """Create all tables that do not exist yet, and add columns that newer versions introduced."""
    from autoreel import models  # noqa: F401  (import registers the tables)

    engine = get_engine()
    Base.metadata.create_all(engine)
    add_missing_columns(engine)


def _column_default(col) -> str:
    """A DEFAULT for a new NOT NULL column, so rows already in the table get a value."""
    if col.server_default is not None:
        return f" DEFAULT {col.server_default.arg}"
    try:
        python_type = col.type.python_type
    except NotImplementedError:
        python_type = None
    if python_type is bool or python_type is int or python_type is float:
        return " DEFAULT 0"
    if python_type is str:
        return " DEFAULT ''"
    return ""


def add_missing_columns(engine: Engine) -> list[str]:
    """create_all never changes an existing table, so a column added in a newer version
    would be missing from an older database. Add those columns. Returns what was added."""
    insp = inspect(engine)
    added = []
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have or col.primary_key:
                continue
            default = _column_default(col)
            null = "" if col.nullable or not default else " NOT NULL"
            ddl_type = col.type.compile(dialect=engine.dialect)
            # names come from our own models, never from users
            ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl_type}{default}{null}'
            with engine.begin() as conn:
                conn.execute(text(ddl))
            added.append(f"{table.name}.{col.name}")
            log.info("database: added column %s.%s", table.name, col.name)
    return added
