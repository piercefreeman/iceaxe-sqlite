from __future__ import annotations

import re
from typing import cast

from iceaxe_sqlite.schemas.actions import (
    CheckConstraint,
    ColumnType,
    ConstraintType,
    ForeignKeyConstraint,
)
from iceaxe_sqlite.schemas.db_stubs import (
    DBColumn,
    DBColumnPointer,
    DBConstraint,
    DBTable,
)
from iceaxe_sqlite.session import DBConnection
from iceaxe_sqlite.sqlite import ForeignKeyModifications


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _column_type_from_sqlite(raw_type: str | None) -> ColumnType:
    value = (raw_type or "text").strip().lower()
    if value.endswith("[]"):
        value = "json"
    if value == "varchar" or value.startswith("varchar("):
        return ColumnType.VARCHAR
    if value == "char" or value.startswith("char("):
        return ColumnType.CHAR
    if value in {"timestamptz", "timestamp with timezone"}:
        return ColumnType.TIMESTAMP_WITH_TIME_ZONE

    try:
        return ColumnType(value)
    except ValueError:
        pass

    if "int" in value:
        return ColumnType.INTEGER
    if any(
        token in value for token in ("char", "clob", "text", "uuid", "date", "time")
    ):
        return ColumnType.TEXT
    if any(token in value for token in ("real", "floa", "doub")):
        return ColumnType.DOUBLE_PRECISION
    if "blob" in value:
        return ColumnType.BYTEA
    if any(token in value for token in ("json",)):
        return ColumnType.JSON
    if any(token in value for token in ("numeric", "decimal", "bool")):
        return ColumnType.NUMERIC
    return ColumnType.TEXT


class DatabaseSerializer:
    """
    Convert the current SQLite database state to intermediary DBObject
    representations used for migration diffing.
    """

    def __init__(self, ignore_tables: list[str] | None = None):
        self.ignore_tables = ["migration_info"] + (ignore_tables or [])

    async def get_objects(self, connection: DBConnection):
        tables = []
        async for table, dependencies in self.get_tables(connection):
            tables.append(table)
            yield table, dependencies

        for table in tables:
            async for column, dependencies in self.get_columns(
                connection, table.table_name
            ):
                yield column, dependencies + [table]

            async for constraint, dependencies in self.get_constraints(
                connection, table.table_name
            ):
                yield constraint, dependencies + [table]

            async for constraint, dependencies in self.get_indexes(
                connection, table.table_name
            ):
                yield constraint, dependencies + [table]

    async def get_tables(self, session: DBConnection):
        result = await session.conn.fetch(
            """
            SELECT name AS table_name
            FROM sqlite_master
            WHERE type = 'table'
                AND name NOT LIKE 'sqlite_%'
            ORDER BY name
            """
        )

        for row in result:
            if row["table_name"] in self.ignore_tables:
                continue
            yield DBTable(table_name=row["table_name"]), []

    async def get_columns(self, session: DBConnection, table_name: str):
        result = await session.conn.fetch(
            f"PRAGMA table_info({_quote_identifier(table_name)})"
        )

        for row in result:
            if row["name"] == "__iceaxe_placeholder":
                continue

            raw_type = row["type"] or "text"
            column_type = _column_type_from_sqlite(raw_type)
            yield (
                DBColumn(
                    table_name=table_name,
                    column_name=row["name"],
                    column_type=column_type,
                    column_is_list=column_type == ColumnType.JSON
                    and raw_type.strip().lower().endswith("[]"),
                    nullable=(not bool(row["notnull"]) and not bool(row["pk"])),
                    autoincrement=bool(row["pk"]) and column_type == ColumnType.INTEGER,
                ),
                [],
            )

    async def get_constraints(self, session: DBConnection, table_name: str):
        table_info = await session.conn.fetch(
            f"PRAGMA table_info({_quote_identifier(table_name)})"
        )
        primary_columns = [
            row["name"]
            for row in sorted(table_info, key=lambda item: item["pk"])
            if row["pk"] and row["name"] != "__iceaxe_placeholder"
        ]
        if primary_columns:
            yield (
                DBConstraint(
                    table_name=table_name,
                    constraint_name=DBConstraint.new_constraint_name(
                        table_name, primary_columns, ConstraintType.PRIMARY_KEY
                    ),
                    columns=frozenset(primary_columns),
                    constraint_type=ConstraintType.PRIMARY_KEY,
                ),
                [
                    DBColumnPointer(table_name=table_name, column_name=column)
                    for column in primary_columns
                ],
            )

        async for constraint, dependencies in self._get_foreign_keys(
            session, table_name
        ):
            yield constraint, dependencies

        async for constraint, dependencies in self._get_unique_constraints(
            session, table_name
        ):
            yield constraint, dependencies

        async for constraint, dependencies in self._get_check_constraints(
            session, table_name
        ):
            yield constraint, dependencies

    async def _get_foreign_keys(self, session: DBConnection, table_name: str):
        rows = await session.conn.fetch(
            f"PRAGMA foreign_key_list({_quote_identifier(table_name)})"
        )
        grouped: dict[int, list] = {}
        for row in rows:
            grouped.setdefault(row["id"], []).append(row)

        for group in grouped.values():
            ordered = sorted(group, key=lambda row: row["seq"])
            columns = [row["from"] for row in ordered]
            first = ordered[0]
            on_update = cast(
                ForeignKeyModifications,
                first["on_update"] or "NO ACTION",
            )
            on_delete = cast(
                ForeignKeyModifications,
                first["on_delete"] or "NO ACTION",
            )
            yield (
                DBConstraint(
                    table_name=table_name,
                    constraint_name=DBConstraint.new_constraint_name(
                        table_name, columns, ConstraintType.FOREIGN_KEY
                    ),
                    columns=frozenset(columns),
                    constraint_type=ConstraintType.FOREIGN_KEY,
                    foreign_key_constraint=ForeignKeyConstraint(
                        target_table=first["table"],
                        target_columns=frozenset(row["to"] for row in ordered),
                        on_delete=on_delete,
                        on_update=on_update,
                    ),
                ),
                [
                    DBColumnPointer(table_name=table_name, column_name=column)
                    for column in columns
                ],
            )

    async def _get_unique_constraints(self, session: DBConnection, table_name: str):
        rows = await session.conn.fetch(
            f"PRAGMA index_list({_quote_identifier(table_name)})"
        )
        for row in rows:
            if not row["unique"] or row["origin"] == "pk":
                continue

            index_columns = await self._index_columns(session, row["name"])
            yield (
                DBConstraint(
                    table_name=table_name,
                    columns=frozenset(index_columns),
                    constraint_name=DBConstraint.new_constraint_name(
                        table_name, index_columns, ConstraintType.UNIQUE
                    ),
                    constraint_type=ConstraintType.UNIQUE,
                ),
                [
                    DBColumnPointer(table_name=table_name, column_name=column)
                    for column in index_columns
                ],
            )

    async def _get_check_constraints(self, session: DBConnection, table_name: str):
        rows = await session.conn.fetch(
            """
            SELECT sql
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            table_name,
        )
        if not rows or not rows[0]["sql"]:
            return

        create_sql = rows[0]["sql"]
        pattern = re.compile(
            r'(?:CONSTRAINT\s+"?(?P<name>[A-Za-z_][A-Za-z0-9_]*)"?\s+)?CHECK\s*\((?P<expr>[^()]*(?:\([^()]*\)[^()]*)*)\)',
            re.IGNORECASE,
        )
        for index, match in enumerate(pattern.finditer(create_sql)):
            expression = match.group("expr")
            name = match.group("name") or f"{table_name}_check_{index}"
            referenced_columns = self._guess_columns_from_check(create_sql, expression)
            yield (
                DBConstraint(
                    table_name=table_name,
                    columns=frozenset(referenced_columns),
                    constraint_name=name,
                    constraint_type=ConstraintType.CHECK,
                    check_constraint=CheckConstraint(check_condition=expression),
                ),
                [
                    DBColumnPointer(table_name=table_name, column_name=column)
                    for column in referenced_columns
                ],
            )

    async def get_indexes(self, session: DBConnection, table_name: str):
        rows = await session.conn.fetch(
            f"PRAGMA index_list({_quote_identifier(table_name)})"
        )
        for row in rows:
            if row["unique"] or row["origin"] == "pk":
                continue

            index_columns = await self._index_columns(session, row["name"])
            yield (
                DBConstraint(
                    table_name=table_name,
                    columns=frozenset(index_columns),
                    constraint_name=row["name"],
                    constraint_type=ConstraintType.INDEX,
                ),
                [
                    DBColumnPointer(table_name=table_name, column_name=column)
                    for column in index_columns
                ],
            )

    async def _index_columns(self, session: DBConnection, index_name: str) -> list[str]:
        rows = await session.conn.fetch(
            f"PRAGMA index_info({_quote_identifier(index_name)})"
        )
        return [row["name"] for row in rows]

    async def fetch_constraint_columns(self, session: DBConnection, conkey, table_name):
        del session, conkey, table_name
        return []

    async def fetch_custom_type(self, session: DBConnection, type_name: str):
        del session
        raise ValueError(f"SQLite does not define standalone type {type_name!r}")

    def _guess_columns_from_check(
        self,
        create_sql: str,
        expression: str,
    ) -> list[str]:
        column_names = re.findall(r'"([^"]+)"', create_sql)
        return [
            column
            for column in column_names
            if column != "__iceaxe_placeholder"
            and re.search(rf'\b{re.escape(column)}\b|"{re.escape(column)}"', expression)
        ]
