"""In-memory SQLite stand-in for the async Postgres session.

Lets a test run the gateway's real SQLAlchemy statements (aggregates,
filters, joins) against real rows without a live Postgres. Only tables whose
columns are portable (no ARRAY/JSONB) can be created here.
"""

from contextlib import asynccontextmanager
from typing import Iterable

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session


class AsyncSessionAdapter:
    """Exposes the awaitable subset of AsyncSession on top of a sync Session."""

    def __init__(self, session: Session):
        self._session = session

    async def execute(self, statement, *args, **kwargs):
        return self._session.execute(statement, *args, **kwargs)

    async def commit(self):
        self._session.commit()

    async def flush(self):
        self._session.flush()

    async def rollback(self):
        self._session.rollback()

    def add(self, obj):
        self._session.add(obj)

    def add_all(self, objs):
        self._session.add_all(objs)


def open_sqlite_session(tables: Iterable, ddl: Iterable[str] = ()) -> AsyncSessionAdapter:
    """Create the given tables in a fresh in-memory database and open a session.

    ``ddl`` holds raw CREATE statements for stand-ins of tables whose real
    definition uses Postgres-only column types.
    """
    engine = create_engine("sqlite://")
    for table in tables:
        table.create(engine)
    with engine.begin() as connection:
        for statement in ddl:
            connection.execute(text(statement))
    return AsyncSessionAdapter(Session(engine))


def session_maker_for(adapter: AsyncSessionAdapter):
    """Drop-in for ``async_session_maker``: ``async with maker() as session``."""

    @asynccontextmanager
    async def _maker():
        yield adapter

    return _maker
