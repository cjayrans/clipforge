"""Alembic environment. Uses the URL set by clipforge.db.migrate (or alembic.ini for the CLI)."""

from __future__ import annotations

from alembic import context
from sqlalchemy import Connection, pool

from clipforge.db.models import Base
from clipforge.db.session import make_engine

config = context.config
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _sqlite_foreign_keys(connection: Connection, on: bool) -> None:
    """Switch SQLite foreign-key enforcement on this connection. It must happen outside a transaction (SQLite ignores
    the pragma inside one), so it goes straight to the driver connection before Alembic begins."""
    raw = connection.connection.driver_connection
    assert raw is not None
    raw.execute(f"PRAGMA foreign_keys={'ON' if on else 'OFF'}")


def run_migrations_online() -> None:
    url = config.get_main_option("sqlalchemy.url")
    assert url, "sqlalchemy.url is not set"
    engine = make_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        sqlite = connection.dialect.name == "sqlite"
        # Batch mode rebuilds a table to change a constraint (copy, DROP, rename). With enforcement on, dropping a
        # table other tables point at fails ("FOREIGN KEY constraint failed"; 0006 rebuilds `campaigns` to allow the
        # `paused` status). The SQLite ALTER TABLE procedure: enforcement off for the rebuild, then
        # `foreign_key_check` must come back empty before the migration counts as done.
        if sqlite:
            _sqlite_foreign_keys(connection, on=False)
        context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()
            if sqlite:
                broken = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if broken:
                    raise RuntimeError(f"migration left rows pointing at missing parents: {broken[:5]}")
        if sqlite:
            _sqlite_foreign_keys(connection, on=True)
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
