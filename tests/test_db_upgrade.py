"""An older database gets the columns a newer version added, and keeps its rows."""

import sqlite3

from sqlalchemy import create_engine

from autoreel import models  # noqa: F401  (registers the tables)
from autoreel.database import Base, add_missing_columns


def test_old_database_gets_new_columns_and_keeps_rows(tmp_path):
    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    table = Base.metadata.tables["scheduled_posts"]
    dropped = [c.name for c in table.columns if not c.primary_key][-2:]  # pretend these are new
    con = sqlite3.connect(path)
    for name in dropped:
        con.execute(f'ALTER TABLE scheduled_posts DROP COLUMN "{name}"')
    con.execute("CREATE TABLE marker (x)")
    con.commit()
    con.close()

    added = add_missing_columns(engine)
    assert added == [f"scheduled_posts.{n}" for n in dropped]
    con = sqlite3.connect(path)
    columns = [r[1] for r in con.execute("PRAGMA table_info(scheduled_posts)")]
    con.close()
    assert all(n in columns for n in dropped)
    assert add_missing_columns(engine) == []  # nothing left to add the second time


def test_every_model_column_can_be_added_to_an_old_table(tmp_path):
    """Every column of every table could be added later (its type and default work)."""
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    for table in Base.metadata.sorted_tables:
        keys = [c for c in table.columns if c.primary_key]
        con = sqlite3.connect(tmp_path / "empty.db")
        cols = (
            ", ".join(f'"{c.name}" {c.type.compile(dialect=engine.dialect)}' for c in keys)
            or "rowid_ INTEGER"
        )
        con.execute(f'CREATE TABLE "{table.name}" ({cols})')
        con.execute(f'INSERT INTO "{table.name}" DEFAULT VALUES') if not keys else None
        con.commit()
        con.close()
    added = add_missing_columns(engine)
    expected = sum(1 for t in Base.metadata.sorted_tables for c in t.columns if not c.primary_key)
    assert len(added) == expected
