from __future__ import annotations

import asyncio
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from json import JSONDecodeError, dumps as json_dumps, loads as json_loads
from pathlib import Path
from typing import Any, Iterable, Literal, Sequence
from uuid import UUID

from pydantic import BaseModel

ForeignKeyModifications = Literal[
    "RESTRICT", "NO ACTION", "CASCADE", "SET DEFAULT", "SET NULL"
]


class SQLiteFieldBase(BaseModel):
    """
    Base class for SQLite-specific field configuration.
    """

    pass


class SQLiteDateTime(SQLiteFieldBase):
    """
    SQLite stores datetimes as values with TEXT/REAL/INTEGER affinity. This flag is
    retained as model metadata for callers that want to distinguish timezone-aware
    datetimes while still using SQLite storage.
    """

    timezone: bool = False


class SQLiteTime(SQLiteFieldBase):
    """
    SQLite stores times as TEXT/REAL/INTEGER affinity values. This flag is retained
    as model metadata for callers that want to distinguish timezone-aware times.
    """

    timezone: bool = False


class SQLiteForeignKey(SQLiteFieldBase):
    """
    SQLite foreign-key action configuration.
    """

    on_delete: ForeignKeyModifications = "NO ACTION"
    on_update: ForeignKeyModifications = "NO ACTION"


_PARAM_RE = re.compile(r"\$(\d+)(?:::([A-Za-z_][A-Za-z0-9_]*(?:\[\])?))?")


def _decode_json(value: bytes) -> Any:
    text = value.decode()
    try:
        return json_loads(text)
    except JSONDecodeError:
        return text


def _decode_uuid(value: bytes) -> UUID | str:
    text = value.decode()
    try:
        return UUID(text)
    except ValueError:
        return text


def _decode_date(value: bytes) -> date | str:
    text = value.decode()
    try:
        return date.fromisoformat(text)
    except ValueError:
        return text


def _decode_time(value: bytes) -> time | str:
    text = value.decode()
    try:
        return time.fromisoformat(text)
    except ValueError:
        return text


def _decode_timestamp(value: bytes) -> datetime | str:
    text = value.decode()
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return text


sqlite3.register_converter("json", _decode_json)
sqlite3.register_converter("uuid", _decode_uuid)
sqlite3.register_converter("date", _decode_date)
sqlite3.register_converter("time", _decode_time)
sqlite3.register_converter("timestamp", _decode_timestamp)


def _normalize_arg(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return json_dumps(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    return value


def _split_sql_statements(query: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    in_single_quote = False
    index = 0

    while index < len(query):
        char = query[index]
        current.append(char)

        if char == "'":
            if in_single_quote and index + 1 < len(query) and query[index + 1] == "'":
                current.append(query[index + 1])
                index += 2
                continue
            in_single_quote = not in_single_quote
        elif char == ";" and not in_single_quote:
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []

        index += 1

    statement = "".join(current).strip()
    if statement:
        statements.append(statement)

    return statements


def _prepare_sql_and_args(
    query: str, args: Sequence[Any]
) -> tuple[str, tuple[Any, ...]]:
    """
    Normalize numbered placeholders from older call sites to SQLite `?` syntax.
    Current Iceaxe-generated SQL emits `?`, but accepting numbered placeholders keeps
    raw user queries from older migrations working.
    """

    placeholder_indexes: list[int] = []

    def _replace_placeholder(match: re.Match[str]) -> str:
        placeholder_indexes.append(int(match.group(1)) - 1)
        return "?"

    query = _PARAM_RE.sub(_replace_placeholder, query)
    if placeholder_indexes:
        args = tuple(args[index] for index in placeholder_indexes)
    return query, tuple(_normalize_arg(arg) for arg in args)


class AsyncSQLiteTransaction:
    def __init__(self, connection: "AsyncSQLiteConnection"):
        self.connection = connection

    async def __aenter__(self):
        await self.connection._execute_raw("BEGIN")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            await self.connection._execute_raw("COMMIT")
        else:
            await self.connection._execute_raw("ROLLBACK")
        return False


class AsyncSQLiteConnection:
    """
    Minimal async wrapper around `sqlite3.Connection` that exposes the subset of
    the async connection API Iceaxe uses internally: `fetch`, `fetchrow`,
    `fetchval`, `fetchmany`, `execute`, `executemany`, `transaction`, and
    `close`.
    """

    def __init__(self, raw_connection: sqlite3.Connection, dsn: str):
        self.raw_connection = raw_connection
        self.dsn = dsn
        self._lock = asyncio.Lock()

    @classmethod
    async def connect(
        cls,
        database: str | Path = ":memory:",
        **kwargs: Any,
    ) -> "AsyncSQLiteConnection":
        path = str(database)

        def _connect():
            conn = sqlite3.connect(
                path,
                isolation_level=None,
                check_same_thread=False,
                detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
                **kwargs,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            return conn

        raw_connection = await asyncio.to_thread(_connect)
        return cls(raw_connection, f"sqlite:///{path}")

    async def fetch(self, query: str, *args: Any) -> list[sqlite3.Row]:
        query, args = _prepare_sql_and_args(query, args)

        def _fetch():
            cursor = self.raw_connection.execute(query, args)
            return cursor.fetchall()

        async with self._lock:
            return await asyncio.to_thread(_fetch)

    async def fetchrow(self, query: str, *args: Any) -> sqlite3.Row | None:
        rows = await self.fetch(query, *args)
        return rows[0] if rows else None

    async def fetchval(
        self,
        query: str,
        *args: Any,
        column: int = 0,
    ) -> Any | None:
        row = await self.fetchrow(query, *args)
        if row is None:
            return None
        return row[column]

    async def fetchmany(
        self,
        query: str,
        args_iter: Iterable[Sequence[Any]],
    ) -> list[sqlite3.Row]:
        rows: list[sqlite3.Row] = []
        for args in args_iter:
            rows.extend(await self.fetch(query, *args))
        return rows

    async def execute(
        self, query: str, *args: Any, timeout: float | None = None
    ) -> str:
        del timeout
        statements = [query] if args else _split_sql_statements(query)
        if not statements:
            return "SQL 0"

        def _execute():
            result = "SQL 0"
            for index, statement in enumerate(statements):
                statement_args = args if index == 0 else ()
                result = self._execute_statement(statement, statement_args)
            return result

        async with self._lock:
            return await asyncio.to_thread(_execute)

    def _execute_statement(self, query: str, args: Sequence[Any]) -> str:
        query, args = _prepare_sql_and_args(query, args)
        cursor = self.raw_connection.execute(query, args)
        verb = query.lstrip().split(None, 1)[0].upper() if query.strip() else "SQL"
        rowcount = cursor.rowcount if cursor.rowcount != -1 else 0
        return f"{verb} {rowcount}"

    async def executemany(
        self,
        query: str,
        args_iter: Iterable[Sequence[Any]],
    ) -> str:
        raw_query = query
        raw_args_list = list(args_iter)
        if raw_args_list:
            query, _ = _prepare_sql_and_args(raw_query, raw_args_list[0])
            args_list = [
                _prepare_sql_and_args(raw_query, args)[1] for args in raw_args_list
            ]
        else:
            query, _ = _prepare_sql_and_args(raw_query, ())
            args_list = []

        def _executemany():
            cursor = self.raw_connection.executemany(query, args_list)
            verb = query.lstrip().split(None, 1)[0].upper() if query.strip() else "SQL"
            rowcount = cursor.rowcount if cursor.rowcount != -1 else 0
            return f"{verb} {rowcount}"

        async with self._lock:
            return await asyncio.to_thread(_executemany)

    def transaction(self) -> AsyncSQLiteTransaction:
        return AsyncSQLiteTransaction(self)

    async def close(self):
        async with self._lock:
            await asyncio.to_thread(self.raw_connection.close)

    async def _execute_raw(self, query: str):
        def _execute():
            self.raw_connection.execute(query)

        async with self._lock:
            await asyncio.to_thread(_execute)


async def connect(
    database: str | Path = ":memory:",
    **kwargs: Any,
) -> AsyncSQLiteConnection:
    """
    Create an async SQLite connection compatible with `DBConnection`.
    """

    return await AsyncSQLiteConnection.connect(database, **kwargs)


@asynccontextmanager
async def connect_db(
    database: str | Path = ":memory:",
    **kwargs: Any,
):
    conn = await connect(database, **kwargs)
    try:
        yield conn
    finally:
        await conn.close()
