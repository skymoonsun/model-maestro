"""In-memory SQLite stand-in for the async Postgres session.

Lets a test run the gateway's real SQLAlchemy statements (aggregates,
filters, joins) against real rows without a live Postgres. Postgres-only
column types are stood in for: JSONB is created as SQLite JSON and ARRAY as a
JSON-encoded list, so tables such as ``nodes``, ``node_models`` and
``model_mappings`` can be created and used directly. ARRAY columns round-trip
lists but support no array operators; a table that needs those still takes a
stand-in through ``ddl=``.
"""

import json
import sqlite3
from contextlib import asynccontextmanager
from typing import Iterable

from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite_json(element, compiler, **kw):
    return "JSON"


# ARRAY gets its own declared type so that a converter can turn the stored
# JSON text back into a list before SQLAlchemy's ARRAY processor sees it.
_ARRAY_DECLTYPE = "PGARRAY"


@compiles(ARRAY, "sqlite")
def _array_as_json_list(element, compiler, **kw):
    return _ARRAY_DECLTYPE


sqlite3.register_adapter(list, json.dumps)
sqlite3.register_converter(_ARRAY_DECLTYPE, json.loads)
# detect_types also switches on sqlite3's own date/timestamp converters, which
# would hand SQLAlchemy objects where it expects text. Keep those as text.
sqlite3.register_converter("date", bytes.decode)
sqlite3.register_converter("timestamp", bytes.decode)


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

    async def refresh(self, obj):
        self._session.refresh(obj)

    async def delete(self, obj):
        self._session.delete(obj)

    def add(self, obj):
        self._session.add(obj)

    def add_all(self, objs):
        self._session.add_all(objs)


def open_sqlite_session(tables: Iterable, ddl: Iterable[str] = ()) -> AsyncSessionAdapter:
    """Create the given tables in a fresh in-memory database and open a session.

    ``ddl`` holds raw CREATE statements for stand-ins of tables whose real
    definition uses Postgres-only column types.
    """
    engine = create_engine("sqlite://", connect_args={"detect_types": sqlite3.PARSE_DECLTYPES})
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
